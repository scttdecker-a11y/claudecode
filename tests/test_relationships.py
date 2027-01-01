"""Person-level relationships, stage history, opportunities, conflicts, org links and the relationship-log import.
All names, firms and addresses are fictional."""

import json
import pytest

from openclaw_crm import core, importers, queries
from openclaw_crm.db import Invalid, PermissionDenied

from .conftest import counts


def org(crm, name, domain, **kw):
    with crm.write("owner", "test") as tx:
        return core.upsert_org(tx, name=name, domains=[domain], **kw)["org_id"]


def person(crm, name, email, caller="owner", **kw):
    with crm.write(caller, "test") as tx:
        return core.upsert_person(tx, full_name=name, emails=[email], **kw)["person_id"]


def test_person_relationship_with_cadence_audience_and_history(crm):
    pid = person(crm, "Rowan Hale", "rowan@harbor.example", org_domain="harbor.example", role="CEO")
    with crm.write("owner", "test") as tx:
        res = core.set_relationship(tx, person_id=pid, type="ceo", stage="engaged", next_step="Board prep",
                                    next_step_due="2027-01-10")
    assert res["created"] and res["person_id"] == pid
    view = queries.get_person(crm.conn, person_id=pid)
    rel = view["relationship"]
    assert rel["type"] == "ceo" and rel["audience"] == "ceo" and rel["cadence_days"] == 90
    assert [h["to_stage"] for h in rel["stage_history"]] == ["engaged"]

    with crm.write("owner", "test") as tx:
        core.set_relationship(tx, person_id=pid, stage="dormant")
    rel = queries.get_person(crm.conn, person_id=pid)["relationship"]
    assert [(h["from_stage"], h["to_stage"]) for h in rel["stage_history"]][0] == ("engaged", "dormant")

    with crm.write("owner", "test") as tx, pytest.raises(Invalid):
        core.set_relationship(tx, person_id=pid, type="client", qb_customer_ids=["7"])
    with crm.write("owner", "test") as tx, pytest.raises(Invalid):
        core.set_relationship(tx, org_id=view["affiliations"][0]["org"]["id"], type="ceo")
    with crm.write("owner", "test") as tx, pytest.raises(Invalid):
        core.set_relationship(tx, type="client")


def test_person_relationship_respects_do_not_contact(crm):
    pid = person(crm, "Quinn Vale", "quinn@vale.example", do_not_contact=True)
    with crm.write("assistant", "test") as tx, pytest.raises(PermissionDenied):
        core.set_relationship(tx, person_id=pid, type="referral")
    with crm.write("owner", "test") as tx:
        assert core.set_relationship(tx, person_id=pid, type="referral")["created"]


def test_due_lists_people_with_their_own_relationship(crm):
    pid = person(crm, "Rowan Hale", "rowan@harbor.example", org_domain="harbor.example")
    with crm.write("owner", "test") as tx:
        core.set_relationship(tx, person_id=pid, type="advisor", cadence_days=30)
        core.record_touch(tx, person_id=pid, channel="call", at="2026-10-01", source="manual")
    due = queries.due(crm.conn, as_of="2026-12-15")
    people = [p for g in due["groups"] for p in g.get("people", [])]
    assert [p["name"] for p in people] == ["Rowan Hale"]
    assert people[0]["days_since_last_touch"] == 75 and people[0]["overdue_by_days"] == 45


def test_sponsor_owner_link_and_stage_history(crm):
    sponsor = org(crm, "Kestrel Partners", "kestrel.example", kind="pe_firm")
    company = org(crm, "Alder Home Care", "alder.example", kind="company")
    other = org(crm, "Birch Capital", "birch.example", kind="pe_firm")
    with crm.write("owner", "test") as tx:
        core.set_relationship(tx, company, type="portfolio", stage="engaged", owner_org_id=sponsor)
    links = crm.conn.execute("SELECT from_org_id, kind, end_date FROM crm_org_links WHERE to_org_id = ?",
                             (company,)).fetchall()
    assert [(r["from_org_id"], r["kind"], r["end_date"]) for r in links] == [(sponsor, "owns", None)]
    with crm.write("owner", "test") as tx:
        core.set_relationship(tx, company, owner_org_id=other)
    links = {(r["from_org_id"], r["end_date"] is None) for r in crm.conn.execute(
        "SELECT from_org_id, end_date FROM crm_org_links WHERE to_org_id = ? AND kind = 'owns'", (company,))}
    assert links == {(sponsor, False), (other, True)}, "the old owner's link is ended, not deleted"
    view = queries.get_org(crm.conn, org_id=company)
    assert view["relationship"]["stage_history"][0]["to_stage"] == "engaged"


def test_opportunity_open_move_close_with_history(crm):
    oid = org(crm, "Alder Home Care", "alder.example")
    with crm.write("owner", "test") as tx:
        first = core.set_opportunity(tx, org_id=oid, offer="diagnostic", source="warm_intro", value="$25,000")
        again = core.set_opportunity(tx, org_id=oid, offer="diagnostic", stage="proposal")
    assert first["created"] and not again["created"] and again["opportunity_id"] == first["opportunity_id"]
    with crm.write("owner", "test") as tx:
        won = core.set_opportunity(tx, org_id=oid, offer="diagnostic", stage="won")
        nxt = core.set_opportunity(tx, org_id=oid, offer="diagnostic")
    assert won["stage"] == "won"
    assert nxt["created"], "a won opportunity is closed: the next one for the same offer is new"
    opp = crm.conn.execute("SELECT * FROM crm_opportunities WHERE id = ?", (first["opportunity_id"],)).fetchone()
    assert opp["closed"] and opp["value"] == 25000
    hist = [(h["from_stage"], h["to_stage"]) for h in queries.stage_history(crm.conn, "opportunity", opp["id"])]
    assert hist == [("proposal", "won"), ("identified", "proposal"), (None, "identified")]
    pipe = queries.pipeline(crm.conn)
    assert pipe["opportunities"]["open"] == 1 and pipe["opportunities"]["by_stage"]["won"] == 1

    with crm.write("owner", "test") as tx, pytest.raises(Invalid):
        core.set_opportunity(tx, org_id=oid, offer="consulting")
    with crm.write("owner", "test") as tx, pytest.raises(Invalid):
        core.set_opportunity(tx, org_id=oid, offer="retainer", source="cold call")


def test_conflicts_register_derives_the_flag_and_expires(crm):
    target = org(crm, "Cobalt Care", "cobalt.example")
    portfolio = org(crm, "Alder Home Care", "alder.example")
    with crm.write("owner", "test") as tx:
        core.set_conflict(tx, target, kind="portfolio_competitor", against_org_id=portfolio, blocks="all")
        core.set_conflict(tx, target, kind="diligence_target", until="2026-01-31")
        again = core.set_conflict(tx, target, kind="portfolio_competitor", against_org_id=portfolio, blocks="all")
    assert again["action"] == "unchanged"
    view = queries.get_org(crm.conn, org_id=target)
    assert view["org"]["conflict_flag"] is True
    assert [c["kind"] for c in view["conflicts"]] == ["portfolio_competitor"], "expired entries drop out"
    assert queries.get_org(crm.conn, org_id=portfolio)["conflicts_against_it"][0]["org"]["name"] == "Cobalt Care"
    assert {r["name"] for r in queries.search(crm.conn, conflict=True)["results"]} == {"Cobalt Care"}
    with crm.write("owner", "test") as tx:
        core.set_conflict(tx, target, kind="portfolio_competitor", against_org_id=portfolio, remove=True)
    assert queries.get_org(crm.conn, org_id=target)["org"]["conflict_flag"] is False


def test_org_links_by_kind(crm):
    a = org(crm, "Kestrel Partners", "kestrel.example")
    b = org(crm, "Birch Capital", "birch.example")
    with crm.write("owner", "test") as tx:
        core.upsert_org(tx, org_id=a, links=[{"to_org_id": b, "kind": "co_invests"},
                                             {"label": "Lakeside Advisors", "kind": "refers"}])
        core.upsert_org(tx, org_id=a, links=[{"to_org_id": b, "kind": "co_invests"}])
    assert crm.conn.execute("SELECT COUNT(*) FROM crm_org_links").fetchone()[0] == 2
    links = queries.get_org(crm.conn, org_id=a)["links"]
    assert {(link["kind"], link["org"]["name"] if link["org"] else link["label"]) for link in links} \
        == {("co_invests", "Birch Capital"), ("refers", "Lakeside Advisors")}
    assert queries.get_org(crm.conn, org_id=b)["links"][0]["direction"] == "in"
    with crm.write("owner", "test") as tx, pytest.raises(Invalid):
        core.add_org_link(tx, a, b, kind="likes")


CONTACTS = [
    {"id": "rowan-hale", "data": {"name": "Rowan Hale", "email": "rowan@harbor.example", "org": "Harbor Health",
                                  "domains": "harbor.example", "role": "CEO", "type": "ceo", "cadence": 60,
                                  "last": "2026-11-20", "lastWhat": "Meeting", "next": "Send board recap",
                                  "followUp": "2026-12-28", "todo": "todo-17", "context": "Met through Kestrel",
                                  "status": "active"}},
    {"id": "jo-park", "data": {"name": "Jo Park", "email": "jo@webmail.example", "domains": "webmail.example",
                               "type": "referral", "cadence": 120, "last": "2026-09-02", "lastWhat": "Their email"}},
    {"id": "sam-ito", "data": {"name": "Sam Ito", "email": "sam@talentco.example", "org": "TalentCo",
                               "type": "recruiter", "cadence": 120, "status": "dormant"}},
]


def test_relationship_log_import_round_trips(crm):
    preview = importers.run_import(crm, "dashboard_contacts", CONTACTS, caller="owner", dry_run=True)
    assert preview["dry_run"] and counts(crm)["crm_people"] == 0
    res = importers.run_import(crm, "dashboard_contacts", CONTACTS, caller="owner", dry_run=False)
    assert res["actions"] == {"created": 3}
    rows = crm.conn.execute("SELECT r.type, r.cadence_days, r.next_step_due, r.stage, p.full_name "
                            "FROM crm_relationships r JOIN crm_people p ON p.id = r.person_id ORDER BY p.full_name"
                            ).fetchall()
    assert [(r["full_name"], r["type"], r["cadence_days"], r["next_step_due"], r["stage"]) for r in rows] == [
        ("Jo Park", "referral", 120, None, None), ("Rowan Hale", "ceo", 60, "2026-12-28", None),
        ("Sam Ito", "recruiter", 120, None, "dormant")]
    jo = queries.get_person(crm.conn, email="jo@webmail.example")
    assert jo["affiliations"] == [], "webmail domains make no org"
    assert jo["last_touch"]["direction"] == "in"

    before = counts(crm)
    again = importers.run_import(crm, "dashboard_contacts", CONTACTS, caller="owner", dry_run=False)
    assert counts(crm) == before, "a re-import adds zero rows"
    assert again["actions"].get("created", 0) == 0

    snap = queries.dashboard_snapshot(crm.conn, collection="contacts", as_of="2026-12-18")
    docs = {d["id"]: d["data"] for d in snap["docs"]}
    assert set(docs) == {"rowan-hale", "jo-park", "sam-ito"}
    rowan = docs["rowan-hale"]
    assert (rowan["org"], rowan["role"], rowan["cadence"], rowan["last"], rowan["lastWhat"], rowan["next"],
            rowan["followUp"], rowan["todo"], rowan["context"]) == (
        "Harbor Health", "CEO", 60, "2026-11-20", "Meeting", "Send board recap", "2026-12-28", "todo-17",
        "Met through Kestrel")
    assert docs["sam-ito"]["status"] == "dormant"
    assert docs["jo-park"]["email"] == "jo@webmail.example"


def test_merging_people_carries_relationships_notes_and_opportunities(crm):
    oid = org(crm, "Harbor Health", "harbor.example")
    a = person(crm, "Rowan Hale", "rowan@harbor.example")
    b = person(crm, "R. Hale", "rhale@webmail.example")
    with crm.write("owner", "test") as tx:
        core.set_relationship(tx, person_id=b, type="ceo", stage="engaged", cadence_days=30)
        core.log_outbound(tx, person_id=b, format="check_in", trigger="cadence")
        core.set_opportunity(tx, org_id=oid, offer="retainer", person_id=b)
    with crm.write("owner", "test") as tx:
        core.merge_people(tx, a, b, reason="test", by="owner")
    view = queries.get_person(crm.conn, person_id=a)
    assert view["relationship"]["type"] == "ceo" and view["relationship"]["cadence_days"] == 30
    assert view["relationship"]["stage_history"][0]["to_stage"] == "engaged"
    assert len(view["recent_notes"]) == 1 and len(view["opportunities"]) == 1


def test_merging_orgs_carries_conflicts_links_and_opportunities(crm):
    keep = org(crm, "Cobalt Care", "cobalt.example")
    gone = org(crm, "Cobalt Home Services", "cobaltcare.example")
    portfolio = org(crm, "Alder Home Care", "alder.example")
    sponsor = org(crm, "Kestrel Partners", "kestrel.example")
    with crm.write("owner", "test") as tx:
        core.set_conflict(tx, gone, kind="portfolio_competitor", against_org_id=portfolio)
        core.set_conflict(tx, keep, kind="portfolio_competitor", against_org_id=portfolio)
        core.add_org_link(tx, sponsor, gone, kind="owns")
        core.set_opportunity(tx, org_id=gone, offer="diligence")
    with crm.write("owner", "test") as tx:
        core.merge_orgs(tx, keep, gone, reason="test", by="owner")
    view = queries.get_org(crm.conn, org_id=keep)
    assert len(view["conflicts"]) == 1, "the duplicate conflict is dropped"
    assert len(view["opportunities"]) == 1
    assert crm.conn.execute("SELECT COUNT(*) FROM crm_org_links WHERE to_org_id = ? AND kind = 'owns'",
                            (keep,)).fetchone()[0] == 1


def test_page_rows_agree_with_the_due_list(crm, tmp_path):
    importers.run_import(crm, "dashboard_contacts", CONTACTS, caller="owner", dry_run=False)
    oid = org(crm, "Kestrel Partners", "kestrel.example")
    with crm.write("owner", "test") as tx:
        core.set_relationship(tx, oid, type="sponsor", next_step="Q1 plan", next_step_due="2026-12-20")
    rows = queries.relationship_rows(crm.conn, as_of="2026-12-18")
    by_name = {r["name"]: r for r in rows}
    assert set(by_name) == {"Kestrel Partners", "Rowan Hale", "Jo Park", "Sam Ito"}
    assert by_name["Kestrel Partners"]["record"] == "firm" and by_name["Rowan Hale"]["org"] == "Harbor Health"
    assert (by_name["Jo Park"]["days_since"], by_name["Jo Park"]["due"], by_name["Jo Park"]["overdue_by_days"]) == \
        (107, False, None)
    assert by_name["Kestrel Partners"]["due"] and by_name["Kestrel Partners"]["overdue_by_days"] is None
    assert by_name["Sam Ito"]["status"] == "dormant"
    due = queries.due(crm.conn, as_of="2026-12-18")
    assert sum(r["due"] for r in rows) == due["total_due"]
    assert not any("@" in str(v) for r in rows for v in r.values()), "no email addresses on the page"

    from openclaw_crm.cli import export_page
    out = export_page(crm, str(tmp_path / "page.json"), as_of="2026-12-18")
    assert out["rows"] == 4 and out["due"] == due["total_due"]
    doc = json.loads((tmp_path / "page.json").read_text())
    code = {m["label"]: m["value"] for m in doc["meta"] if m.get("type") == "code"}
    assert "def relationship_rows" in code["queries.relationship_rows"] and "def due_state" in code["queries.due_state"]


def test_next_steps_whose_named_dates_have_passed(crm):
    with crm.write("owner", "t") as tx:
        ids = {}
        for name, step, due in [
            ("Alder Group", "Call Fri Dec 4", None),
            ("Birch Partners", "Board meeting Jan 25-26", None),
            ("Cedar Health", "Call Dec 4, then dinner Jan 8", None),
            ("Dogwood Labs", "Send the recap", None),
            ("Elm Capital", "Follow up on the Dec 4 call", "2027-01-15"),
            ("Fir Systems", "Review March 15% growth plan", None),
        ]:
            ids[name] = core.upsert_org(tx, name=name, kind="company")["org_id"]
            core.set_relationship(tx, ids[name], type="client", next_step=step, next_step_due=due)
        pid = core.upsert_person(tx, full_name="Gale Moss", emails=["gale@alder.example"])["person_id"]
        core.set_relationship(tx, person_id=pid, type="ceo", next_step="Lunch Nov 20")
    d = queries.due(crm.conn, as_of="2026-12-31")
    assert [s["name"] for s in d["next_steps_past"]] == ["Alder Group", "Gale Moss"]
    past = {r["name"] for r in queries.org_rows(crm.conn, as_of="2026-12-31") if r["next_step_past"]}
    assert past == {"Alder Group"}
    assert [r["name"] for r in queries.person_rows(crm.conn, as_of="2026-12-31") if r["next_step_past"]] == ["Gale Moss"]
    # The day itself is not past, and the next day is.
    assert "Alder Group" not in [s["name"] for s in queries.due(crm.conn, as_of="2026-12-04")["next_steps_past"]]
    assert "Birch Partners" in [s["name"] for s in queries.due(crm.conn, as_of="2027-01-27")["next_steps_past"]]
