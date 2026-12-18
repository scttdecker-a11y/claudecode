import pytest

from openclaw_crm import core, queries
from openclaw_crm.db import PermissionDenied


def _person(crm, pid):
    return crm.conn.execute("SELECT * FROM crm_people WHERE id = ?", (pid,)).fetchone()


def test_exact_email_is_case_insensitive(crm):
    with crm.write("sync:mail", "t") as tx:
        a = core.resolve_person(tx, emails=["Jane.Doe@Acme.example"], name="Jane Doe", source="mail")
        b = core.resolve_person(tx, emails=["jane.doe@acme.example"], source="mail")
    assert a["person_id"] == b["person_id"] and b["matched_by"] == "email"


def test_same_domain_initial_matches_only_when_unique(crm):
    with crm.write("sync:mail", "t") as tx:
        arsi = core.resolve_person(tx, emails=["asefaj@acme.example"], name="Arsi Sefaj", source="mail")
        same = core.resolve_person(tx, emails=["arsi.s@acme.example"], name="A. Sefaj", source="mail")
        assert same["person_id"] == arsi["person_id"] and same["matched_by"] == "domain_initial"
        core.resolve_person(tx, emails=["adam@acme.example"], name="Adam Sefaj", source="mail")
        ambiguous = core.resolve_person(tx, emails=["as3@acme.example"], name="A. Sefaj", source="mail")
    assert ambiguous["created"]
    assert ambiguous["review"], "an ambiguous initial goes to the review queue"


def test_same_name_different_domain_goes_to_review_not_merge(crm):
    with crm.write("sync:mail", "t") as tx:
        old = core.resolve_person(tx, emails=["jordan.lee@oldfirm.example"], name="Jordan Lee", source="mail")
        new = core.resolve_person(tx, emails=["jlee@newfirm.example"], name="Jordan Lee", source="calendar",
                                  name_source="calendar")
    assert new["created"] and new["person_id"] != old["person_id"]
    items = queries.review_items(crm.conn)["items"]
    assert len(items) == 1 and items[0]["reason"] == "same_name_different_domain"

    with crm.write("owner", "t") as tx:
        core.resolve_review(tx, items[0]["review_id"], "moved")
    view = queries.get_person(crm.conn, email="jlee@newfirm.example")
    assert view["person"]["id"] == old["person_id"]
    ended = [a for a in view["affiliations"] if a["end_date"]]
    current = [a for a in view["affiliations"] if not a["end_date"]]
    assert ended[0]["org"]["name"] == "oldfirm.example"
    assert current[0]["org"]["name"] == "newfirm.example" and current[0]["is_primary"]

    merge = crm.conn.execute("SELECT batch_id FROM crm_merges").fetchone()
    crm.undo(merge["batch_id"], "owner")
    old_view = queries.get_person(crm.conn, email="jordan.lee@oldfirm.example")
    assert all(a["end_date"] is None for a in old_view["affiliations"]), "undo restores the ended affiliation"
    assert queries.review_items(crm.conn)["open"] == 1


def test_webmail_never_creates_an_org_and_role_mailboxes_are_not_people(crm):
    with crm.write("sync:mail", "t") as tx:
        r = core.resolve_person(tx, emails=["someone@webmail.example"], name="Some One", source="mail")
        role = core.resolve_person(tx, emails=["dealteam@acme.example"], source="mail")
    assert r["person_id"] is not None
    assert crm.conn.execute("SELECT COUNT(*) FROM crm_orgs").fetchone()[0] == 0
    assert role["person_id"] is None and role["ignored_addresses"][0]["kind"] == "role"
    emails = queries.get_person(crm.conn, email="someone@webmail.example")["person"]["emails"]
    assert emails == [{"email": "someone@webmail.example", "kind": "personal"}]


def test_better_names_replace_worse_ones(crm):
    with crm.write("sync:mail", "t") as tx:
        r = core.resolve_person(tx, emails=["pat.kim@acme.example"], source="mail")
        assert _person(crm, r["person_id"])["full_name"] == "Pat Kim"  # guessed from the local part
        core.resolve_person(tx, emails=["pat.kim@acme.example"], name="Patricia Kim", name_source="calendar",
                            source="calendar")
        assert _person(crm, r["person_id"])["full_name"] == "Patricia Kim"
        core.resolve_person(tx, emails=["pat.kim@acme.example"], name="P. Kim", name_source="mail", source="mail")
    assert _person(crm, r["person_id"])["full_name"] == "Patricia Kim"
    with crm.write("owner", "t") as tx:
        core.upsert_person(tx, person_id=r["person_id"], full_name="Trish Kim")
    assert _person(crm, r["person_id"])["full_name"] == "Trish Kim"


def test_initials_stay_until_a_better_source(crm):
    with crm.write("dashboard-import", "t") as tx:
        org = core.upsert_org(tx, name="Acme Capital", domains=["acme.example"])["org_id"]
        r = core.resolve_person(tx, emails=["mmcd@acme.example"], name="M. McDonald", name_source="import",
                                org_id=org, source="dashboard")
        core.resolve_person(tx, emails=["mmcd@acme.example"], name="Morgan McDonald", name_source="calendar",
                            source="calendar")
    assert _person(crm, r["person_id"])["full_name"] == "Morgan McDonald"


def test_two_known_emails_in_one_record_merge_and_log(crm):
    with crm.write("sync:mail", "t") as tx:
        a = core.resolve_person(tx, emails=["sam@acme.example"], name="Sam Ortiz", source="mail")
        b = core.resolve_person(tx, emails=["sam.ortiz@webmail.example"], name="Sam O", source="mail")
        merged = core.resolve_person(tx, emails=["sam@acme.example", "sam.ortiz@webmail.example"], source="contacts")
    assert merged["merged"] == [b["person_id"]]
    m = crm.conn.execute("SELECT * FROM crm_merges").fetchall()
    assert len(m) == 1 and m[0]["kept_id"] == a["person_id"] and m[0]["by"] == "rule:exact_email"
    assert queries.get_person(crm.conn, email="sam.ortiz@webmail.example")["person"]["id"] == a["person_id"]

    crm.undo(m[0]["batch_id"], "owner")
    assert queries.get_person(crm.conn, email="sam.ortiz@webmail.example")["person"]["id"] == b["person_id"]
    assert crm.conn.execute("SELECT undone_at FROM crm_merges").fetchone()[0] is not None


def test_do_not_contact_blocks_automated_changes(crm):
    with crm.write("owner", "t") as tx:
        pid = core.upsert_person(tx, full_name="Casey Wu", emails=["casey@acme.example"],
                                 do_not_contact=True)["person_id"]
    with pytest.raises(PermissionDenied):
        with crm.write("daily-brief", "t") as tx:
            core.upsert_person(tx, person_id=pid, title="Partner")
    with crm.write("sync:mail", "t") as tx:
        r = core.resolve_person(tx, emails=["casey@acme.example"], name="Casey Q. Wu", name_source="signature",
                                source="mail")
    assert r["dnc_blocked"] and _person(crm, pid)["full_name"] == "Casey Wu"
    with crm.write("owner", "t") as tx:
        core.upsert_person(tx, person_id=pid, title="Partner")
    assert _person(crm, pid)["title"] == "Partner"
    with pytest.raises(PermissionDenied):
        with crm.write("assistant", "t") as tx:
            core.upsert_person(tx, person_id=pid, do_not_contact=False)


def test_ap_mailbox_refused_as_person(crm):
    with pytest.raises(Exception) as exc:
        with crm.write("owner", "t") as tx:
            core.upsert_person(tx, full_name="Payables", emails=["ap@acme.example"])
    assert "billing_emails" in str(exc.value)


def test_org_merge_moves_everything_and_undoes(crm):
    with crm.write("owner", "t") as tx:
        a = core.upsert_org(tx, name="Leading Light", kind="company", domains=["leadinglight.example"])["org_id"]
        b = core.upsert_org(tx, name="LL Holdings", domains=["llholdings.example"])["org_id"]
        core.set_relationship(tx, b, type="client", qb_customer_ids=["58"])
        core.resolve_person(tx, emails=["kai@llholdings.example"], name="Kai Moss", source="mail")
    with crm.write("owner", "t") as tx:
        mid = core.merge_orgs(tx, a, b, reason="manual", by="owner")
    view = queries.get_org(crm.conn, org_id=a)
    assert set(view["org"]["domains"]) == {"leadinglight.example", "llholdings.example"}
    assert view["relationship"]["qb_customer_ids"] == ["58"]
    assert [p["name"] for p in view["people"]] == ["Kai Moss"]
    assert "LL Holdings" in view["org"]["aliases"]
    batch = crm.conn.execute("SELECT batch_id FROM crm_merges WHERE id = ?", (mid,)).fetchone()[0]
    crm.undo(batch, "owner")
    assert queries.get_org(crm.conn, org_id=b)["org"]["id"] == b
    assert queries.get_org(crm.conn, org_id=a)["relationship"] is None
