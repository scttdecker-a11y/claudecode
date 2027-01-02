"""Putting a due firm or person off until a date, and who gets an email link on the Today page.
All names, firms and addresses are fictional."""

import sqlite3
from datetime import timedelta

import pytest

from openclaw_crm import CRM, core, queries, timeutil
from openclaw_crm.db import SCHEMA_VERSION, Invalid

from .test_ui import TOKEN, api, request, seeded, server  # noqa: F401 (fixtures)




def day(n: int) -> str:
    return (timeutil.today() + timedelta(days=n)).isoformat()


def due_names(due: dict) -> set[str]:
    return {i["name"] for g in due["groups"] for i in [*g["orgs"], *g["people"]]}


def contact_record(crm) -> list:
    return [[tuple(r) for r in crm.conn.execute(f"SELECT * FROM {t} ORDER BY id")]
            for t in ("crm_touches", "crm_baselines")]


def test_put_off_hides_a_firm_until_the_date(crm, seeded):  # noqa: F811
    until = day(30)
    before = contact_record(crm)
    assert "Harbor Capital" in due_names(queries.due(crm.conn))
    with crm.write("owner", "test") as tx:
        core.set_relationship(tx, seeded["harbor"], put_off_until=until)

    due = queries.due(crm.conn)
    assert "Harbor Capital" not in due_names(due)
    assert [(p["name"], p["put_off_until"]) for p in due["put_off"]] == [("Harbor Capital", until)]
    assert [s["name"] for s in due["next_steps_due"]] == ["Harbor Capital"], "its next step still shows"
    # The day before it is still off the list; on the day itself it is back.
    assert "Harbor Capital" not in due_names(queries.due(crm.conn, as_of=day(29)))
    back = queries.due(crm.conn, as_of=until)
    assert "Harbor Capital" in due_names(back) and back["put_off"] == []
    assert contact_record(crm) == before, "the record of past contacts is untouched"


def test_every_due_count_agrees(crm, seeded):  # noqa: F811
    with crm.write("owner", "test") as tx:
        core.set_relationship(tx, person_id=seeded["dana"], type="ceo", cadence_days=1)
        core.set_relationship(tx, seeded["harbor"], put_off_until=day(30))
        core.set_relationship(tx, person_id=seeded["dana"], put_off_until=day(90))
    due = queries.due(crm.conn)
    assert [p["name"] for p in due["put_off"]] == ["Harbor Capital", "Dana Reyes"], "soonest back first"
    assert sum(r["due"] for r in queries.relationship_rows(crm.conn)) == due["total_due"]
    assert not {r["name"]: r["due"] for r in queries.org_rows(crm.conn)}["Harbor Capital"]
    assert not {r["name"]: r["due"] for r in queries.person_rows(crm.conn)}["Dana Reyes"]
    rel = queries.get_org(crm.conn, org_id=seeded["harbor"])["relationship"]
    assert rel["put_off"] and not rel["due"] and rel["put_off_until"] == day(30)


@pytest.mark.parametrize("bad", [0, -1])
def test_the_date_must_be_ahead(crm, seeded, bad):  # noqa: F811
    with pytest.raises(Invalid, match="after today"), crm.write("owner", "test") as tx:
        core.set_relationship(tx, seeded["harbor"], put_off_until=day(bad))


def test_put_off_bring_back_and_undo_through_the_app(server, crm, seeded):  # noqa: F811
    before = contact_record(crm)
    harbor = {"org_id": seeded["harbor"]}
    badge = api(server, "boot")["badges"]["due"]

    off = api(server, "crm_set_relationship", {**harbor, "put_off_until": day(30)})
    home = api(server, "home")["due"]
    assert "Harbor Capital" not in due_names(home) and [p["org_id"] for p in home["put_off"]] == [seeded["harbor"]]
    assert api(server, "boot")["badges"]["due"] == badge - 1 == home["total_due"]

    # Undo takes the put-off away; putting it off again and bringing it back early does too, and is undoable.
    api(server, "crm_undo", {"batch_id": off["batch_id"]})
    home = api(server, "home")["due"]
    assert "Harbor Capital" in due_names(home) and home["put_off"] == []
    api(server, "crm_set_relationship", {**harbor, "put_off_until": day(90)})
    back = api(server, "crm_set_relationship", {**harbor, "clear": ["put_off_until"]})
    assert "Harbor Capital" in due_names(api(server, "home")["due"])
    api(server, "crm_undo", {"batch_id": back["batch_id"]})
    assert [p["put_off_until"] for p in api(server, "home")["due"]["put_off"]] == [day(90)]
    assert contact_record(crm) == before

    res, body = request(server, "POST", "/api/crm_set_relationship", {**harbor, "put_off_until": day(0)})
    assert res.status == 400 and "after today" in body["message"]


def test_email_addresses_offered_on_the_due_list(server, crm, seeded):  # noqa: F811
    with crm.write("owner", "test") as tx:
        for name, email, kw in [("Ira Stone", "ira@harbor.example", {}),
                                ("Noor Blake", "noor@harbor.example", {"do_not_contact": True}),
                                ("Pat Lane", "pat.lane@webmail.example", {})]:
            pid = core.upsert_person(tx, full_name=name, emails=[email], org_id=seeded["harbor"], **kw)["person_id"]
            core.set_relationship(tx, person_id=pid, type="advisor", cadence_days=30)
    groups = api(server, "home")["due"]["groups"]
    firm = next(o for g in groups for o in g["orgs"] if o["name"] == "Harbor Capital")
    want = {"Ira Stone": "ira@harbor.example", "Pat Lane": None}  # a personal address is not offered
    assert {p["name"]: p["email"] for p in firm["people"]} == want
    assert {p["name"]: p["email"] for g in groups for p in g["people"]} == want


def test_a_version_3_database_gains_the_column(config):
    CRM(config).close()
    conn = sqlite3.connect(config.db_path)
    conn.execute("ALTER TABLE crm_relationships DROP COLUMN put_off_until")
    conn.execute("UPDATE crm_meta SET value = '3' WHERE key = 'schema_version'")
    conn.execute("INSERT INTO crm_orgs (id, name, created_at, updated_at) VALUES (1, 'Harbor', 'x', 'x')")
    conn.execute("INSERT INTO crm_relationships (org_id, type, cadence_days, next_step, created_at, updated_at) "
                 "VALUES (1, 'sponsor', 14, 'Send recap', 'x', 'x')")
    conn.commit()
    conn.close()
    crm = CRM(config)
    try:
        assert crm.conn.execute("SELECT value FROM crm_meta WHERE key = 'schema_version'").fetchone()[0] == SCHEMA_VERSION
        row = crm.conn.execute("SELECT * FROM crm_relationships").fetchone()
        assert (row["cadence_days"], row["next_step"], row["put_off_until"]) == (14, "Send recap", None)
        with crm.write("owner", "test") as tx:
            core.set_relationship(tx, 1, put_off_until=day(5))
        assert queries.due(crm.conn)["put_off"][0]["name"] == "Harbor"
    finally:
        crm.close()
