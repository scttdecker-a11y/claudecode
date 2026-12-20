"""sync_drafts: the drafting log, Gmail drafts, sent mail and replies. All names and addresses are fictional."""

from openclaw_crm import core, queries
from openclaw_crm.sync import ListProvider, run_job

from .conftest import OWNER, counts

LOG = [
    {"id": "log-1", "data": {"type": "follow_up", "status": "open", "messageId": "dm-1", "threadId": "t-1",
                             "basedOnMessageId": "in-1", "to": "Dana Reyes <dana@alder.example>",
                             "created": "2026-12-01T08:00:00-08:00",
                             "subject": "Next steps on the plan — answers her question on timing",
                             "bodyStart": "PRIVATE-BODY", "read": "PRIVATE-READ", "judgment": "PRIVATE-JUDGMENT"}},
    {"id": "log-2", "data": {"type": "flagged", "status": "flagged", "to": "lee@alder.example",
                             "created": "2026-12-01T08:00:00-08:00", "subject": "Needs the owner"}},
    {"id": "log-3", "data": {"type": "nudge", "status": "gone", "messageId": "dm-3", "threadId": "t-3",
                             "to": f"lee@alder.example, {OWNER}", "created": "2026-12-02T08:00:00-08:00",
                             "subject": "Checking in"}},
    {"id": "log-4", "data": {"type": "scheduling", "status": "replaced", "messageId": "dm-4", "threadId": "t-4",
                             "to": "kai@birch.example", "created": "2026-12-02T08:00:00-08:00",
                             "subject": "Times next week"}},
]
GMAIL = [
    {"kind": "draft", "draft_id": "g-1", "message_id": "dm-1", "thread_id": "t-1", "edited": True},
    {"kind": "sent", "message_id": "sm-1", "thread_id": "t-1", "draft_id": "g-1", "at": "2026-12-01T10:00:00-08:00",
     "to": ["dana@alder.example"], "subject": "Next steps on the plan"},
    {"kind": "reply", "message_id": "rm-1", "thread_id": "t-1", "at": "2026-12-02T09:00:00-08:00",
     "from": "Dana Reyes <dana@alder.example>", "subject": "Re: Next steps on the plan"},
    {"kind": "reply", "message_id": "rm-2", "thread_id": "t-1", "at": "2026-12-03T09:00:00-08:00",
     "from": "dana@alder.example", "subject": "Re: Next steps on the plan"},
    {"kind": "sent", "message_id": "sm-3", "thread_id": "t-3", "at": "2026-12-05T09:00:00-08:00",
     "to": ["lee@alder.example"], "subject": "Checking in"},
]


def notes(crm):
    return {r["source_ref"]: dict(r) for r in crm.conn.execute("SELECT * FROM crm_outbound")}


def test_drafting_log_then_gmail(crm):
    first = run_job(crm, "drafts", provider=ListProvider(LOG))
    assert first["stats"]["skipped_flagged"] == 1 and first["stats"]["notes_added"] == 3
    n = notes(crm)
    assert set(n) == {"drafts:log-1", "drafts:log-3", "drafts:log-4"}
    assert n["drafts:log-1"]["subject"] == "Next steps on the plan", "only the subject before the dash is kept"
    assert n["drafts:log-1"]["agent"] == crm.config.drafts_agent and n["drafts:log-1"]["format"] == "follow_up"
    assert n["drafts:log-3"]["status"] == "not_sent" and n["drafts:log-4"]["status"] == "not_sent"
    assert n["drafts:log-3"]["person_id"] == core.find_person_by_email(crm.conn, "lee@alder.example")

    run_job(crm, "drafts", provider=ListProvider(GMAIL))
    n = notes(crm)
    one = n["drafts:log-1"]
    assert (one["status"], one["gmail_draft_id"], one["edited"]) == ("sent", "g-1", 1), "the edit is kept once sent"
    sent = crm.conn.execute("SELECT * FROM crm_touches WHERE id = ?", (one["sent_touch_id"],)).fetchone()
    reply = crm.conn.execute("SELECT * FROM crm_touches WHERE id = ?", (one["reply_touch_id"],)).fetchone()
    assert (sent["event_key"], sent["direction"]) == ("gmail:sm-1", "out")
    assert reply["event_key"] == "gmail:rm-1", "the first reply is the one linked"
    assert n["drafts:log-3"]["status"] == "sent", "a send on the thread overrides an earlier 'gone'"
    assert n["drafts:log-4"]["status"] == "not_sent"

    before = counts(crm)
    run_job(crm, "drafts", provider=ListProvider(LOG + GMAIL))
    assert counts(crm) == before, "a rerun adds zero rows"
    assert notes(crm)["drafts:log-1"]["status"] == "sent", "a rerun of the log does not move a sent note back"

    # sync_mail sees the same sent message under the same key: no second touch.
    run_job(crm, "mail", provider=ListProvider([{"id": "sm-1", "at": "2026-12-01T10:00:00-08:00", "from": OWNER,
                                                 "to": ["dana@alder.example"], "subject": "Next steps on the plan"}]))
    assert crm.conn.execute("SELECT COUNT(*) FROM crm_touches WHERE event_key = 'gmail:sm-1'").fetchone()[0] == 1

    dana = queries.get_person(crm.conn, email="dana@alder.example")
    assert dana["recent_notes"][0]["status"] == "sent"


def test_no_body_or_assessment_is_stored(crm):
    run_job(crm, "drafts", provider=ListProvider(LOG + GMAIL))
    dump = "\n".join(crm.conn.iterdump())
    for secret in ("PRIVATE-BODY", "PRIVATE-READ", "PRIVATE-JUDGMENT", "answers her question"):
        assert secret not in dump


def test_draft_deleted_before_sending(crm):
    run_job(crm, "drafts", provider=ListProvider(LOG[:1]))
    run_job(crm, "drafts", provider=ListProvider([{"kind": "draft", "draft_id": "g-1", "message_id": "dm-1"},
                                                 {"kind": "draft_gone", "draft_id": "g-1"}]))
    assert notes(crm)["drafts:log-1"]["status"] == "not_sent"
