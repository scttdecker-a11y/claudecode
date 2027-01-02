"""Schema v3: network map categories, baselines and the wider set of org links. All names are fictional."""

import sqlite3
from pathlib import Path

import pytest

from openclaw_crm import CRM, core
from openclaw_crm.db import SCHEMA_VERSION, Invalid

DATA = Path(__file__).parent / "data"


def org(crm, name, domain, **kw):
    with crm.write("owner", "test") as tx:
        return core.upsert_org(tx, name=name, domains=[domain], **kw)["org_id"]


def test_a_version_2_database_is_migrated_in_place(config):
    conn = sqlite3.connect(config.db_path)
    conn.executescript((DATA / "schema_v2.sql").read_text())
    now = "2026-12-01T00:00:00Z"
    conn.execute("INSERT INTO crm_meta(key, value) VALUES ('schema_version', '2') "
                 "ON CONFLICT(key) DO UPDATE SET value = '2'")
    conn.execute("INSERT INTO crm_orgs (id, name, kind, created_at, updated_at) VALUES (1, 'Harbor', 'pe_firm', ?, ?)",
                 (now, now))
    conn.execute("INSERT INTO crm_orgs (id, name, kind, created_at, updated_at) VALUES (2, 'Keel', 'company', ?, ?)",
                 (now, now))
    conn.execute("INSERT INTO crm_org_links (from_org_id, to_org_id, kind, source, created_at, updated_at) "
                 "VALUES (1, 2, 'owns', 'manual', ?, ?)", (now, now))
    conn.commit()
    conn.close()

    crm = CRM(config)
    try:
        assert crm.conn.execute("SELECT value FROM crm_meta WHERE key = 'schema_version'").fetchone()[0] == SCHEMA_VERSION
        assert [r["kind"] for r in crm.conn.execute("SELECT kind FROM crm_org_links")] == ["owns"]
        with crm.write("owner", "test") as tx:
            core.upsert_org(tx, org_id=1, category=None)
            core.set_category(tx, "inv", "Investor network")
            core.upsert_org(tx, org_id=1, category="inv")
            core.add_org_link(tx, 1, 2, kind="diligence")
        assert crm.conn.execute("SELECT category FROM crm_orgs WHERE id = 1").fetchone()[0] == "inv"
        indexes = {r[0] for r in crm.conn.execute("SELECT name FROM sqlite_master WHERE tbl_name = 'crm_org_links' "
                                                   "AND type = 'index' AND name NOT LIKE 'sqlite_%'")}
        assert {"crm_org_links_pair", "crm_org_links_label", "crm_org_links_to"} <= indexes
        assert crm.conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        crm.close()


def test_categories_are_checked_and_clearable(crm):
    with crm.write("owner", "test") as tx:
        core.set_category(tx, "svc", "Advisors and bankers", sort=8)
        core.set_category(tx, "svc", "Advisors, bankers and search")
    labels = [tuple(r) for r in crm.conn.execute("SELECT key, label, sort FROM crm_categories")]
    assert labels == [("svc", "Advisors, bankers and search", 8)]

    oid = org(crm, "Quay Partners", "quay.example", category="svc")
    with crm.write("owner", "test") as tx, pytest.raises(Invalid):
        core.upsert_org(tx, org_id=oid, category="nope")
    with crm.write("owner", "test") as tx:
        core.upsert_org(tx, org_id=oid, clear=["category"])
    assert crm.conn.execute("SELECT category FROM crm_orgs WHERE id = ?", (oid,)).fetchone()[0] is None

    with crm.write("owner", "test") as tx:
        pid = core.upsert_person(tx, full_name="Ira Lowell", emails=["ira@lowell.example"],
                                 category="svc")["person_id"]
    assert crm.conn.execute("SELECT category FROM crm_people WHERE id = ?", (pid,)).fetchone()[0] == "svc"


def test_baselines_replace_on_rerun_and_add_up_on_merge(crm):
    with crm.write("owner", "test") as tx:
        core.set_category(tx, "co", "Company network")
    a = org(crm, "Tidewater", "tidewater.example", category="co")
    b = org(crm, "Tidewater Health", "tidewaterhealth.example")
    with crm.write("owner", "test") as tx:
        core.set_baseline(tx, "org", a, source="network_map", through="2026-12-16", meetings=4, emails=6,
                          first_at="2025-02-01", last_at="2026-10-01", recent=["Intro", "Budget"])
        core.set_baseline(tx, "org", a, source="network_map", through="2026-12-16", meetings=5, emails=6,
                          first_at="2025-02-01", last_at="2026-11-01", recent=["Intro", "Budget", "Plan"])
        core.set_baseline(tx, "org", b, source="network_map", through="2026-12-10", meetings=2, emails=3,
                          first_at="2024-06-01", last_at="2026-09-01", recent=["Kickoff"], note="Second office")
    assert crm.conn.execute("SELECT COUNT(*) FROM crm_baselines").fetchone()[0] == 2

    with crm.write("owner", "test") as tx:
        core.merge_orgs(tx, a, b, reason="same firm", by="owner")
    rows = crm.conn.execute("SELECT * FROM crm_baselines").fetchall()
    assert len(rows) == 1
    row = dict(rows[0])
    assert (row["record_id"], row["meetings"], row["emails"]) == (a, 7, 9)
    assert (row["first_at"], row["last_at"], row["through"]) == ("2024-06-01", "2026-11-01", "2026-12-16")
    assert row["note"] == "Second office"
    assert crm.conn.execute("SELECT category FROM crm_orgs WHERE id = ?", (a,)).fetchone()[0] == "co"


def test_new_link_kinds(crm):
    a = org(crm, "Harbor Capital", "harborcap.example")
    b = org(crm, "Keel Software", "keel.example")
    with crm.write("owner", "test") as tx:
        for kind in ("invests", "board", "customer", "partner", "service", "diligence", "deal_interest"):
            core.add_org_link(tx, a, b, kind=kind)
    assert crm.conn.execute("SELECT COUNT(*) FROM crm_org_links").fetchone()[0] == 7


# A small fictional map in the shape of the relationship map page's window.D.
MAP = {
    "cats": {"cpe": "Clients · PE & investors", "co": "Company network", "svc": "Advisors · bankers · search",
             "ind": "Individual contacts"},
    "orgs": [
        {"id": "harbor", "label": "Harbor Capital", "dom": "harborcap.example", "cat": "cpe",
         "cats": ["Clients · PE & investors"], "note": "Fund III", "n": 12, "e": 30, "first": "2025-01-10",
         "last": "2026-12-01", "recent": ["Fund III review", "Q4 plan"], "recency": "Active", "logo": "data:x",
         "mono": "HC", "person": False, "w": 22,
         "ppl": [{"name": "Rowan Hale", "n": 8, "r": "Partner"}, {"name": "Ira", "n": 2, "r": ""},
                 {"name": "sam.quill@harborcap.example", "n": 1, "r": ""}, {"name": "j…@harborcap.example",
                                                                            "n": 1, "r": ""}]},
        {"id": "keel", "label": "Keel Software", "dom": "keel.example", "cat": "co", "cats": ["Company network"],
         "note": "", "n": 3, "e": 0, "first": "2026-02-02", "last": "2026-06-30", "recent": [], "recency": "Recent",
         "logo": None, "mono": "KS", "person": False, "w": 3,
         "ppl": [{"name": "Dana Reyes", "n": 3, "r": "CEO"}, {"name": "Dana Reyes", "n": 2, "r": "Founder"}]},
        {"id": "quay", "label": "Quay Partners", "dom": "", "cat": "svc", "cats": ["Advisors · bankers · search"],
         "note": "", "n": 0, "e": 0, "first": "", "last": "", "recent": [], "recency": "No contact found",
         "logo": None, "mono": "QP", "person": False, "w": 0, "ppl": []},
        {"id": "p_lowell", "label": "Ira Lowell", "dom": "", "cat": "ind", "cats": ["Individual contacts"],
         "note": "Former operating partner", "n": 4, "e": 1, "first": "2025-05-01", "last": "2026-11-20",
         "recent": [], "recency": "Active", "logo": None, "mono": "IL", "person": True, "w": 4, "ppl": []},
    ],
    "edges": [{"a": "harbor", "b": "keel", "k": "backs", "l": "Sponsor"},
              {"a": "keel", "b": "quay", "k": "svc", "l": "Banker"},
              {"a": "p_lowell", "b": "keel", "k": "board", "l": "Board"}],
    "meta": {"orgs": 3, "people": 6, "meetings": 19, "clients": 1},
}


def test_network_map_import_is_previewed_applied_and_idempotent(crm):
    from openclaw_crm import importers
    from .conftest import counts

    with crm.write("sync-mail", "test") as tx:  # first seen in mail: named after its domain
        core.upsert_org(tx, domains=["keel.example"], kind="company")
    before = counts(crm)
    preview = importers.run_import(crm, "network_map", [MAP], caller="owner", dry_run=True,
                                   options={"through": "2026-12-16"})
    assert preview["dry_run"] and not preview["errors"] and counts(crm) == before
    res = importers.run_import(crm, "network_map", [MAP], caller="owner", dry_run=False,
                               options={"through": "2026-12-16"})
    assert not res["errors"], res["errors"]
    assert res["actions"] == {"category": 4, "created": 3, "matched": 1, "linked": 2, "skipped": 1}
    assert res["people_skipped"] == {"first_name_only": 1, "partial_email": 1}

    orgs = {r["name"]: dict(r) for r in crm.conn.execute("SELECT * FROM crm_orgs")}
    assert orgs["Harbor Capital"]["category"] == "cpe" and orgs["Harbor Capital"]["kind"] == "pe_firm"
    assert orgs["Quay Partners"]["kind"] == "other" and "Keel Software" in orgs
    rel = crm.conn.execute("SELECT type FROM crm_relationships WHERE org_id = ?", (orgs["Harbor Capital"]["id"],))
    assert rel.fetchone()[0] == "client"
    links = {(r["kind"], r["label"]) for r in crm.conn.execute("SELECT kind, label FROM crm_org_links")}
    assert links == {("invests", "Sponsor"), ("service", "Banker")}
    lowell = crm.conn.execute("SELECT * FROM crm_people WHERE full_name = 'Ira Lowell'").fetchone()
    assert lowell["category"] == "ind"
    base = crm.conn.execute("SELECT * FROM crm_baselines WHERE record_type = 'org' AND record_id = ?",
                            (orgs["Harbor Capital"]["id"],)).fetchone()
    assert (base["meetings"], base["emails"], base["through"], base["last_at"]) == (12, 30, "2026-12-16", "2026-12-01")
    people = {r[0] for r in crm.conn.execute("SELECT full_name FROM crm_people")}
    assert {"Rowan Hale", "Dana Reyes", "Ira Lowell"} <= people
    dana = crm.conn.execute("SELECT b.meetings, b.note FROM crm_baselines b JOIN crm_people p ON p.id = b.record_id "
                            "WHERE b.record_type = 'person' AND p.full_name = 'Dana Reyes'").fetchall()
    assert [tuple(r) for r in dana] == [(5, "CEO; Founder")]

    after = counts(crm)
    again = importers.run_import(crm, "network_map", [MAP], caller="owner", dry_run=False,
                                 options={"through": "2026-12-16"})
    assert not again["errors"] and counts(crm) == after


def test_the_map_is_read_from_its_saved_page(tmp_path):
    import json
    from openclaw_crm import importers

    page = tmp_path / "map.html"
    page.write_text(f"<html><script>window.D={json.dumps(MAP)};\nrender();</script></html>")
    rows = importers.load_rows(path=str(page))
    assert rows[0]["orgs"][0]["id"] == "harbor"
    expanded = importers.network_map_rows(rows)
    assert [r["part"] for r in expanded].count("node") == 4
    assert all("logo" not in r for r in expanded)
    assert expanded[4]["through"] == "2026-12-01"  # the latest last date when no through is given


def test_the_maps_last_contact_counts_as_a_touch(crm):
    from openclaw_crm import importers, queries

    importers.run_import(crm, "network_map", [MAP], caller="owner", dry_run=False, options={"through": "2026-12-16"})
    harbor = core.find_org(crm.conn, domain="harborcap.example")
    keel = core.find_org(crm.conn, domain="keel.example")
    last = queries.last_touch_by_org(crm.conn)
    assert last[harbor]["source"] == "network_map" and last[harbor]["channel"] == "other"
    with crm.write("owner", "test") as tx:
        core.record_touch(tx, org_id=keel, channel="meeting", at="2026-12-17T10:00:00", subject="Roadmap",
                          source="manual", source_ref="t1")
        core.record_touch(tx, org_id=harbor, channel="email", at="2026-10-01T10:00:00", subject="Old",
                          source="manual", source_ref="t2")
    last = queries.last_touch_by_org(crm.conn)
    assert last[keel]["subject"] == "Roadmap"
    assert last[harbor]["source"] == "network_map"  # the map's Dec 1 is later than the Oct 1 touch


def test_export_page_writes_the_network_with_counts_after_the_map(crm, tmp_path):
    import json
    from openclaw_crm import importers
    from openclaw_crm.cli import export_page, map_logos

    importers.run_import(crm, "network_map", [MAP], caller="owner", dry_run=False, options={"through": "2026-12-16"})
    harbor = core.find_org(crm.conn, domain="harborcap.example")
    rowan = crm.conn.execute("SELECT id FROM crm_people WHERE full_name = 'Rowan Hale'").fetchone()[0]
    with crm.write("owner", "test") as tx:
        # Before the map's date: already in its counts. After it: added on top, once per meeting.
        core.record_touch(tx, org_id=harbor, person_id=rowan, channel="meeting", at="2026-12-10T10:00:00",
                          subject="Already counted", source="calendar", source_ref="c1", event_key="ev1")
        core.record_touch(tx, org_id=harbor, person_id=rowan, channel="meeting", at="2026-12-17T10:00:00",
                          subject="Fund IV kickoff", source="calendar", source_ref="c2", event_key="ev2")
        core.record_touch(tx, org_id=harbor, channel="meeting", at="2026-12-17T10:00:00",
                          subject="Fund IV kickoff", source="calendar", source_ref="c2", event_key="ev2")
        core.record_touch(tx, org_id=harbor, person_id=rowan, channel="email", direction="out",
                          at="2026-12-17T15:00:00", subject="Follow-up", source="mail", source_ref="m1")

    out = export_page(crm, str(tmp_path / "page"), as_of="2026-12-18")
    assert [f["dataset"] for f in out["files"]] == ["relationships", "network_firms", "network_people",
                                                    "network_links"]
    firms = {r["name"]: r for r in json.loads((tmp_path / "page" / "network_firms.json").read_text())["rows"]}
    h = firms["Harbor Capital"]
    assert (h["meetings"], h["emails"], h["last"], h["recency"]) == (13, 31, "2026-12-17", "Active")
    assert h["weight"] == round(13 + 31 / 3, 2) and h["client"] and h["category_label"] == "Clients · PE & investors"
    assert h["recent"].split("\n")[:2] == ["Follow-up", "Fund IV kickoff"] and h["counted_through"] == "2026-12-16"
    assert firms["Quay Partners"]["recency"] == "No contact found"
    assert firms["Ira Lowell"]["record"] == "person" and firms["Ira Lowell"]["category"] == "ind"
    assert firms["Keel Software"]["recency"] == "Recent"  # last met 2026-06-30, 171 days before

    people = json.loads((tmp_path / "page" / "network_people.json").read_text())["rows"]
    at_harbor = [p for p in people if p["node"] == h["key"]]
    assert at_harbor[0]["name"] == "Rowan Hale" and at_harbor[0]["meetings"] == 9 and at_harbor[0]["role"]
    assert h["people"] == len(at_harbor)
    links = json.loads((tmp_path / "page" / "network_links.json").read_text())
    assert {(r["code"], r["label"]) for r in links["rows"]} == {("backs", "Sponsor"), ("svc", "Banker")}
    assert any("def network_rows" in m["value"] for m in links["meta"] if m.get("type") == "code")

    page = tmp_path / "map.html"
    page.write_text("<script>window.D=" + json.dumps({**MAP, "orgs": [
        {**MAP["orgs"][0], "logo": "data:image/png;base64,iVBORw0KGgo="},
        {**MAP["orgs"][1], "logo": "javascript:alert(1)"}]}) + ";</script>")
    res = map_logos(str(page), str(tmp_path / "logos.json"))
    assert res["logos"] == 1


def test_the_page_link_comes_from_crm_toml(tmp_path, monkeypatch):
    from openclaw_crm import Config
    from openclaw_crm.cli import export_page

    toml = tmp_path / "crm.toml"
    toml.write_text(f'[crm]\ndb_path = "{tmp_path / "crm.db"}"\n\n'
                    '[page]\nartifact = "https://claude.ai/artifact/example"\n')
    monkeypatch.delenv("CRM_PAGE_ARTIFACT", raising=False)
    cfg = Config.load(toml)
    assert cfg.page_artifact == "https://claude.ai/artifact/example"
    crm = CRM(cfg)
    try:
        out = export_page(crm, str(tmp_path / "page"), as_of="2026-12-18")
        assert out["artifact"] == "https://claude.ai/artifact/example" and len(out["files"]) == 4
    finally:
        crm.close()
