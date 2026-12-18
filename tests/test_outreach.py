"""crm_can_contact, crm_log_outbound, crm_paths and crm_attribution, including the brief's acceptance checks.
All names, firms and addresses are fictional."""

import asyncio
import json

from openclaw_crm import core, outreach
from openclaw_crm.server import build_server
from openclaw_crm.sync import ListProvider, run_job

from .conftest import OWNER, counts


def call(server, name, args):
    result = asyncio.run(server.call_tool(name, args))
    content = getattr(result, "content", result)
    if isinstance(content, tuple):
        content = content[0]
    return json.loads(content[0].text)


def setup_people(crm):
    with crm.write("owner", "test") as tx:
        sponsor = core.upsert_org(tx, name="Kestrel Partners", kind="pe_firm", domains=["kestrel.example"])["org_id"]
        company = core.upsert_org(tx, name="Alder Home Care", kind="company", domains=["alder.example"])["org_id"]
        core.set_relationship(tx, sponsor, type="sponsor")
        core.set_relationship(tx, company, type="portfolio", owner_org_id=sponsor)
        ana = core.upsert_person(tx, full_name="Ana Ruiz", emails=["aruiz@kestrel.example"], role="Partner")
        dana = core.upsert_person(tx, full_name="Dana Reyes", emails=["dana@alder.example"], role="CEO")
        lee = core.upsert_person(tx, full_name="Lee Park", emails=["lee@alder.example"], role="CFO")
    return {"sponsor": sponsor, "company": company, "ana": ana["person_id"], "dana": dana["person_id"],
            "lee": lee["person_id"]}


def rules(res):
    return {r["rule"] for r in res["reasons"]}


def test_second_note_within_14_days_from_another_agent_is_refused(crm):
    ids = setup_people(crm)
    server = build_server(crm)
    first = call(server, "crm_can_contact", {"email": "dana@alder.example", "caller": "prospect-tracker"})
    assert first["allowed"] and first["audience"] == "network"
    logged = call(server, "crm_log_outbound", {"caller": "prospect-tracker", "email": "dana@alder.example",
                                               "format": "market_note", "trigger": "event",
                                               "subject": "Home care labor data", "gmail_draft_id": "r-1"})
    assert logged["created"] and "can_contact_warning" not in logged
    assert logged["record"]["agent"] == "prospect-tracker"

    second = call(server, "crm_can_contact", {"email": "dana@alder.example", "caller": "comms-desk"})
    assert not second["allowed"] and rules(second) == {"frequency_cap"}
    assert "prospect-tracker" in second["reasons"][0]["detail"]
    assert second["next_allowed"] is not None

    # The owner asking for a note is exempt from the cap.
    assert call(server, "crm_can_contact", {"email": "dana@alder.example", "caller": "comms-desk",
                                            "trigger": "request"})["allowed"]
    # Logging is never refused, but it comes back with the reasons.
    dup = call(server, "crm_log_outbound", {"caller": "comms-desk", "email": "dana@alder.example",
                                            "format": "check_in", "trigger": "event"})
    assert dup["created"] and dup["can_contact_warning"][0]["rule"] == "frequency_cap"

    # A note that was never sent does not count against the cap.
    with crm.write("owner", "test") as tx:
        for oid in (logged["outbound_id"], dup["outbound_id"]):
            core.log_outbound(tx, outbound_id=oid, status="not_sent")
    assert outreach.can_contact(crm.conn, crm.config, person_id=ids["dana"])["allowed"]


def test_never_draft_rules_and_conflicts(crm, config):
    ids = setup_people(crm)
    check = lambda pid, **kw: outreach.can_contact(crm.conn, config, person_id=pid, **kw)  # noqa: E731

    ana = check(ids["ana"])
    assert ana["audience"] == "sponsor" and rules(ana) == {"never_draft_boards_and_sponsors"}
    assert ana["next_allowed"] is None
    config.never_draft_boards_and_sponsors = False
    assert check(ids["ana"])["allowed"]

    assert rules(check(ids["dana"], topic="Compensation plan for 2027")) == {"never_draft_topic"}

    with crm.write("owner", "test") as tx:
        core.upsert_person(tx, person_id=ids["lee"], role="Board observer", org_id=ids["company"])
    assert check(ids["lee"])["audience"] == "board"

    with crm.write("owner", "test") as tx:
        core.upsert_org(tx, org_id=ids["company"], tags=["never_draft"])
    assert "never_draft" in rules(check(ids["dana"]))
    with crm.write("owner", "test") as tx:
        core.upsert_org(tx, org_id=ids["company"], clear=["tags"])
        core.set_conflict(tx, ids["company"], kind="diligence_target", blocks="offers")
    assert check(ids["dana"])["allowed"], "a conflict that blocks only offers leaves outreach open"
    with crm.write("owner", "test") as tx:
        core.set_conflict(tx, ids["company"], kind="diligence_target", blocks="all")
    assert rules(check(ids["dana"])) == {"conflict"}

    with crm.write("owner", "test") as tx:
        core.upsert_person(tx, person_id=ids["lee"], do_not_contact=True)
    assert "do_not_contact" in rules(check(ids["lee"]))


def test_audience_cadence_for_scheduled_notes(crm, config):
    ids = setup_people(crm)
    with crm.write("owner", "test") as tx:
        core.set_relationship(tx, person_id=ids["dana"], type="ceo")
        core.log_outbound(tx, person_id=ids["dana"], format="check_in", trigger="request",
                          prepared_at="2026-12-10T09:00:00-08:00")
    assert outreach.audience_of(crm.conn, ids["dana"]) == "ceo"
    as_of = "2026-12-18T09:00:00-08:00"
    assert outreach.can_contact(crm.conn, config, person_id=ids["dana"], trigger="event", as_of=as_of)["allowed"]
    res = outreach.can_contact(crm.conn, config, person_id=ids["dana"], trigger="cadence", as_of=as_of)
    assert rules(res) == {"audience_cadence"} and res["next_allowed"] == "2026-12-24"


def test_warm_paths(crm):
    ids = setup_people(crm)
    with crm.write("owner", "test") as tx:
        core.record_touch(tx, person_id=ids["ana"], channel="call", at="2026-12-01", source="manual")
        former = core.upsert_person(tx, full_name="Kai Moss", emails=["kai@webmail.example"],
                                    org_id=ids["company"], role="VP Sales", end_date="2025-06-30")["person_id"]
        core.set_relationship(tx, person_id=ids["dana"], type="ceo", referred_by_person_id=former)
    res = outreach.paths(crm.conn, person_id=ids["dana"], as_of="2026-12-18")
    by_name = {p["via"]["name"]: {r["relation"] for r in p["relations"]} for p in res["paths"]}
    assert by_name == {"Lee Park": {"colleague"}, "Kai Moss": {"former_colleague", "referred_by"},
                       "Ana Ruiz": {"linked_org:owned_by"}}
    assert res["paths"][0]["via"]["name"] == "Ana Ruiz", "the most recently touched path comes first"
    org_paths = outreach.paths(crm.conn, org_id=ids["company"])
    assert {p["via"]["name"] for p in org_paths["paths"]} == {"Dana Reyes", "Lee Park", "Kai Moss", "Ana Ruiz"}


def test_meeting_after_a_sponsor_note_shows_in_attribution(crm, config):
    """The brief's check: a meeting booked after a sponsor note shows the note, the reply and the meeting."""
    ids = setup_people(crm)
    config.never_draft_boards_and_sponsors = False  # as once the owner amends the drafting rule
    with crm.write("sponsor-watcher", "test") as tx:
        core.log_outbound(tx, person_id=ids["ana"], format="sponsor_note", trigger="event",
                          subject="Alder add-on idea", gmail_draft_id="d-1", gmail_thread_id="t-1",
                          prepared_at="2026-11-02T08:00:00-08:00")
    records = [
        {"kind": "sent", "message_id": "msg-1", "thread_id": "t-1", "draft_id": "d-1",
         "at": "2026-11-02T09:00:00-08:00", "to": ["aruiz@kestrel.example"], "subject": "Alder add-on idea"},
        {"kind": "reply", "message_id": "msg-2", "thread_id": "t-1", "at": "2026-11-03T10:00:00-08:00",
         "from": "Ana Ruiz <aruiz@kestrel.example>", "subject": "Re: Alder add-on idea"},
    ]
    run_job(crm, "drafts", provider=ListProvider(records))
    meeting = {"id": "evt-9", "ical_uid": "uid-9@calendar.example", "start": "2026-11-10T10:00:00-08:00",
               "summary": "Kestrel / add-on", "attendees": [{"email": OWNER, "self": True},
                                                           {"email": "aruiz@kestrel.example"}]}
    run_job(crm, "calendar", provider=ListProvider([meeting]))
    with crm.write("owner", "test") as tx:
        core.set_opportunity(tx, org_id=ids["sponsor"], offer="diligence", source="sponsor_note",
                             opened="2026-11-12")

    server = build_server(crm)
    res = call(server, "crm_attribution", {"start": "2026-11-01", "end": "2026-11-30", "detail": True})
    group = res["by_format_and_agent"][0]
    assert (group["format"], group["agent"], group["sent"], group["replies"], group["meetings"],
            group["opportunities"]) == ("sponsor_note", "sponsor-watcher", 1, 1, 1, 1)
    note = res["notes"][0]
    assert note["subject"] == "Alder add-on idea" and note["status"] == "sent"
    assert note["sent_touch"]["date"] == "2026-11-02"
    assert note["reply_touch"]["date"] == "2026-11-03"
    assert note["meeting_after"]["date"] == "2026-11-10"
    assert note["opportunities_after"][0]["offer"] == "diligence"

    before = counts(crm)
    run_job(crm, "drafts", provider=ListProvider(records))
    assert counts(crm) == before
