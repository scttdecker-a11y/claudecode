"""The sync jobs for mail, calendar, Fireflies, Messages and QuickBooks.

Each takes normalized records (formats in docs/SYNC_FORMATS.md). Touches store subject
lines and source IDs only: no message, transcript or text bodies are ever read into the CRM.
"""

from __future__ import annotations

import re

from .. import core
from .. import identity as ident
from .. import timeutil
from ..db import Tx
from ..importers import import_quickbooks_customer
from .base import Job, Stats


def _addr(value) -> tuple[str | None, str | None]:
    """(email, display name) from {"email", "name"}, "Name <email>" or a bare address."""
    if value is None:
        return None, None
    if isinstance(value, dict):
        return ident.normalize_email(value.get("email") or value.get("address")), \
            value.get("name") or value.get("displayName") or value.get("display_name")
    text = str(value).strip()
    if "<" in text and ">" in text:
        name, _, rest = text.partition("<")
        return ident.normalize_email(rest.split(">")[0]), name.strip().strip('"') or None
    return ident.normalize_email(text), None


def _addrs(values) -> list[tuple[str, str | None]]:
    if not values:
        return []
    if isinstance(values, (str, dict)):
        values = [values]
    out = []
    for v in values:
        e, n = _addr(v)
        if e:
            out.append((e, n))
    return out


def _participant(tx: Tx, stats: Stats, email: str, name: str | None, *, name_source: str, source: str,
                 source_ref: str) -> tuple[int | None, int | None]:
    """Resolve one address seen in a source. Returns (person_id, org_id_for_ap_mailbox)."""
    cfg = tx.crm.config
    kind = ident.classify_address(email, name, extra_role_localparts=cfg.extra_role_localparts,
                                  ignored_domains=cfg.ignored_domains)
    if kind == "ap":
        oid = core.ensure_org_for_domain(tx, ident.split_email(email)[1], source=source, source_ref=source_ref)
        if oid:
            core.upsert_org(tx, org_id=oid, billing_emails=[email], source=source, source_ref=source_ref)
            stats.bump("billing_mailboxes")
        return None, oid
    if kind != "person":
        stats.bump(f"skipped_{kind}")
        return None, None
    res = core.resolve_person(tx, emails=[email], name=name, name_source=name_source, source=source,
                              source_ref=source_ref)
    if res["created"]:
        stats.bump("people_added")
    if res["merged"]:
        stats.bump("auto_merges", len(res["merged"]))
    if res["review"]:
        stats.bump("review_queued", len(res["review"]))
    return res["person_id"], None


def _count(stats: Stats, status: str) -> None:
    stats.bump({"added": "touches_added", "exists": "touches_existing", "attached": "touches_deduped"}[status])


class MailJob(Job):
    """Work Gmail. One touch per message per participant; direction from the owner's point of view.

    Record: {id, thread_id?, at, from, to[], cc[], bcc[]?, subject?, account?, labels[]?, is_bulk?,
    signature_name?}. Addresses are {"email", "name"} or "Name <email>".
    """
    name = "mail"
    caller = "sync:mail"
    BULK_LABELS = {"CATEGORY_PROMOTIONS", "CATEGORY_SOCIAL", "CATEGORY_FORUMS", "CATEGORY_UPDATES", "SPAM", "TRASH"}

    def process_one(self, tx: Tx, rec: dict, stats: Stats) -> None:
        cfg = tx.crm.config
        account = (rec.get("account") or "").lower()
        if account and account in cfg.excluded_accounts:
            stats.bump("skipped_excluded_account")
            return
        labels = set(rec.get("labels") or [])
        if rec.get("is_bulk") or labels & self.BULK_LABELS:
            stats.bump("skipped_bulk")
            return
        msg_id = str(rec["id"])
        sender = _addr(rec.get("from"))
        recipients = _addrs(rec.get("to")) + _addrs(rec.get("cc")) + _addrs(rec.get("bcc"))
        owner = set(cfg.owner_emails)
        outbound = sender[0] in owner
        others = [(e, n) for e, n in recipients if e not in owner]
        if outbound:
            participants = others
        else:
            participants = ([sender] if sender[0] else []) + others
        seen: dict[str, str | None] = {}
        for e, n in participants:  # one entry per address, keeping the first display name
            if e not in seen or (not seen[e] and n):
                seen[e] = n
        participants = list(seen.items())
        if len(participants) > cfg.mail_max_participants:
            if outbound:
                stats.bump("skipped_mass_mail")
                return
            participants = [sender]
        for email, name in participants:
            is_sender = email == sender[0]
            name_source = "mail"
            if is_sender and rec.get("signature_name"):
                name, name_source = rec["signature_name"], "signature"
            pid, ap_org = _participant(tx, stats, email, name, name_source=name_source, source="mail",
                                       source_ref=msg_id)
            if pid is None and ap_org is None:
                continue
            _, status = core.record_touch(
                tx, person_id=pid, org_id=ap_org if pid is None else None, channel="email",
                direction="out" if outbound else "in", at=rec["at"], subject=rec.get("subject"),
                source="mail", source_ref=msg_id, event_key=f"gmail:{msg_id}", via=email)
            _count(stats, status)


class CalendarJob(Job):
    """Work and personal Google Calendar. Attendees only; skips all-day holds, declined, cancelled
    and future events.

    Record: {id, ical_uid?, start, end?, all_day?, summary?, status?, self_response?,
    attendees: [{email, name?, response?, self?, resource?}], calendar?}.
    """
    name = "calendar"
    caller = "sync:calendar"

    def process_one(self, tx: Tx, rec: dict, stats: Stats) -> None:
        cfg = tx.crm.config
        start = rec.get("start")
        if isinstance(start, dict):
            start = start.get("dateTime") or start.get("date")
        if rec.get("status") == "cancelled":
            stats.bump("skipped_cancelled")
            return
        if rec.get("all_day") or (isinstance(start, str) and len(start) == 10):
            stats.bump("skipped_all_day")
            return
        if (rec.get("self_response") or "").lower() == "declined":
            stats.bump("skipped_declined")
            return
        when = timeutil.parse(start)
        if when > timeutil.now():
            stats.bump("skipped_future")
            return
        owner = set(cfg.owner_emails)
        attendees = []
        for a in rec.get("attendees") or []:
            email, name = _addr(a)
            if not email or email in owner or a.get("self") or a.get("resource"):
                continue
            if (a.get("response") or a.get("responseStatus") or "").lower() == "declined":
                continue
            attendees.append((email, name))
        if not attendees:
            stats.bump("skipped_no_attendees")
            return
        if len(attendees) > cfg.calendar_max_attendees:
            stats.bump("skipped_large_meeting")
            return
        event_id = str(rec["id"])
        key = f"meeting:{rec.get('ical_uid') or event_id}:{when.date().isoformat()}"
        for email, name in attendees:
            pid, ap_org = _participant(tx, stats, email, name, name_source="calendar", source="calendar",
                                       source_ref=event_id)
            if pid is None:
                continue
            _, status = core.record_touch(
                tx, person_id=pid, channel="meeting", direction="both", at=when, subject=rec.get("summary"),
                source="calendar", source_ref=event_id, event_key=key, via=email,
                dedupe_minutes=cfg.meeting_dedupe_minutes)
            _count(stats, status)


class FirefliesJob(Job):
    """Fireflies transcripts. A transcript of a calendar meeting counts as the same touch.

    Record: {id, title?, date (ISO or epoch ms), attendees: [{email, name?}] or participants: [email],
    organizer_email?, calendar_event_id?, ical_uid?}. Transcript text is never read.
    """
    name = "fireflies"
    caller = "sync:fireflies"

    def process_one(self, tx: Tx, rec: dict, stats: Stats) -> None:
        cfg = tx.crm.config
        tid = str(rec["id"])
        when = timeutil.parse(rec.get("date") or rec.get("dateString") or rec.get("start"))
        owner = set(cfg.owner_emails)
        people: dict[str, str | None] = {}
        for a in rec.get("attendees") or rec.get("meeting_attendees") or []:
            email, name = _addr(a)
            if email:
                people.setdefault(email, name)
        for e in rec.get("participants") or []:
            email, name = _addr(e)
            if email:
                people.setdefault(email, name)
        organizer = ident.normalize_email(rec.get("organizer_email"))
        if organizer:
            people.setdefault(organizer, None)
        people = {e: n for e, n in people.items() if e not in owner}
        if not people:
            stats.bump("skipped_no_attendees")
            return
        cal_id = rec.get("calendar_event_id") or rec.get("calendar_id")
        key = f"meeting:{rec['ical_uid']}:{when.date().isoformat()}" if rec.get("ical_uid") else f"fireflies:{tid}"
        for email, name in people.items():
            pid, _ = _participant(tx, stats, email, name, name_source="fireflies", source="fireflies",
                                  source_ref=tid)
            if pid is None:
                continue
            if cal_id:
                row = tx.one("SELECT t.id FROM crm_touches t JOIN crm_sources s ON s.record_type = 'touch' "
                             "AND s.record_id = t.id WHERE s.source = 'calendar' AND s.source_ref = ? "
                             "AND t.person_id = ?", (str(cal_id), pid))
                if row:
                    tx.add_source("touch", row["id"], "fireflies", tid)
                    stats.bump("touches_deduped")
                    continue
            _, status = core.record_touch(
                tx, person_id=pid, channel="meeting", direction="both", at=when, subject=rec.get("title"),
                source="fireflies", source_ref=tid, event_key=key, via=email,
                dedupe_minutes=cfg.meeting_dedupe_minutes)
            _count(stats, status)


class MessagesJob(Job):
    """Apple Messages: one text touch per known person per day. Never creates people and never reads
    message text. A phone links to a person only through an Apple Contacts card.

    Record: {handle, date (YYYY-MM-DD), at, directions: ["in", "out"], count?,
    contact?: {name?, emails: [], phones: []}} (see sync.apple.AppleMessagesProvider).
    """
    name = "messages"
    caller = "sync:messages"

    def default_provider(self, crm, input_path):
        if input_path:
            return super().default_provider(crm, input_path)
        from .apple import AppleMessagesProvider
        return AppleMessagesProvider.from_config(crm.config)

    def process_one(self, tx: Tx, rec: dict, stats: Stats) -> None:
        handle = str(rec["handle"]).strip()
        email = ident.normalize_email(handle) if "@" in handle else None
        phone = None if email else ident.normalize_phone(handle)
        pid = core.find_person_by_email(tx, email) if email else core.find_person_by_phone(tx, phone)
        contact = rec.get("contact") or {}
        if pid is None and contact:
            for e in contact.get("emails") or []:
                pid = core.find_person_by_email(tx, e)
                if pid:
                    stats.bump("linked_via_contacts_email")
                    break
            if pid is None and contact.get("name") and ident.name_parts(contact["name"]):
                cands = [r["id"] for r in tx.all(
                    "SELECT id, full_name FROM crm_people WHERE merged_into_id IS NULL AND full_name LIKE ?",
                    (f"%{ident.name_parts(contact['name'])[1]}%",))
                    if ident.names_match(contact["name"], r["full_name"]) == "exact"]
                if len(cands) == 1:
                    pid = cands[0]
                    stats.bump("linked_via_contacts_name")
            if pid is not None and phone:
                person = tx.get("crm_people", pid)
                if core._guard_dnc(tx, person, strict=False):
                    if core.add_phone(tx, pid, phone, source="apple_contacts") == "added":
                        stats.bump("phones_added")
        if pid is None:
            stats.bump("skipped_unknown_handle")
            return
        dirs = set(rec.get("directions") or [])
        direction = "both" if {"in", "out"} <= dirs else (next(iter(dirs)) if dirs else None)
        key = f"messages:{handle}:{rec['date']}"
        tid, status = core.record_touch(tx, person_id=pid, channel="text", direction=direction,
                                        at=rec.get("at") or rec["date"], source="messages", source_ref=key,
                                        event_key=key, via=email or phone)
        if status == "exists":
            t = tx.get("crm_touches", tid)
            merged = direction if t["direction"] in (None, direction) else "both"
            at_iso, at_ts = timeutil.to_store(rec.get("at") or rec["date"])
            changes = {}
            if merged != t["direction"]:
                changes["direction"] = merged
            if at_ts > t["at_ts"]:
                changes.update(at=at_iso, at_ts=at_ts)
            if changes:
                tx.update("crm_touches", tid, changes)
        _count(stats, status)


class QuickBooksJob(Job):
    """QuickBooks customers and invoices. Customers link to orgs; invoices become touches. No amounts.

    Record: {"type": "customer", id, display_name, company_name?, email?, given_name?, family_name?}
    or {"type": "invoice", id, customer_id, txn_date, doc_number?}.
    """
    name = "quickbooks"
    caller = "sync:quickbooks"

    def process(self, tx, records, stats):
        records = list(records)
        records.sort(key=lambda r: 0 if (r.get("type") or "").lower() == "customer" else 1)
        super().process(tx, records, stats)

    def process_one(self, tx: Tx, rec: dict, stats: Stats) -> None:
        kind = (rec.get("type") or "").lower()
        if kind == "customer":
            res = import_quickbooks_customer(tx, rec, source="quickbooks")
            stats.bump(f"customers_{res['action']}")
        elif kind == "invoice":
            cid = str(rec.get("customer_id") or (rec.get("CustomerRef") or {}).get("value") or "")
            row = tx.one("SELECT org_id FROM crm_relationships WHERE qb_customer_ids LIKE ?", (f'%"{cid}"%',))
            if not cid or row is None:
                stats.bump("skipped_unknown_customer")
                return
            inv_id = str(rec["id"])
            doc = rec.get("doc_number") or rec.get("DocNumber")
            _, status = core.record_touch(
                tx, org_id=row["org_id"], channel="invoice", direction="out",
                at=rec.get("txn_date") or rec.get("TxnDate"), subject=f"Invoice {doc}" if doc else "Invoice",
                source="quickbooks", source_ref=f"invoice:{inv_id}", event_key=f"quickbooks:invoice:{inv_id}")
            _count(stats, status)
        else:
            stats.bump("skipped_unknown_type")


_EMAIL_RE = re.compile(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+")
_DRAFT_ORDER = {"log": 0, "draft": 1, "draft_gone": 2, "sent": 3, "reply": 4}
_LOG_STATUS = {"open": "prepared", "replaced": "not_sent"}


class DraftsJob(Job):
    """Prepared notes and what became of them: the drafting task's log, Gmail drafts, sent mail and replies.

    Records (formats in docs/SYNC_FORMATS.md), processed in this order:
      log         a document of the drafting log (data/portfolio/drafts), as {id, data: {...}} or flat:
                  type (the note's format), status (open, gone, replaced, flagged), messageId, threadId,
                  basedOnMessageId, to, created, subject. Flagged entries were never drafted and are skipped.
                  Only the subject line before any " — " is kept; bodies and assessments are never read.
      draft       {kind: "draft", draft_id, message_id?, thread_id?, edited?}: the draft still exists
      draft_gone  {kind: "draft_gone", draft_id? , message_id?}: the draft was deleted without being sent
      sent        {kind: "sent", message_id, thread_id, draft_id?, at, to[], subject?}
      reply       {kind: "reply", message_id, thread_id, at, from}
    A sent message is matched to its note by draft ID, then message ID, then thread; the first reply on the
    thread after it is linked as reply_touch_id. Touches use the same keys as sync_mail (gmail:<message id>).
    """
    name = "drafts"
    caller = "sync:drafts"

    @staticmethod
    def _kind(rec: dict) -> str:
        kind = (rec.get("kind") or "").lower()
        return kind if kind in _DRAFT_ORDER else "log"

    def process(self, tx, records, stats):
        records = sorted(records, key=lambda r: (_DRAFT_ORDER[self._kind(r)], str(r.get("at") or "")))
        super().process(tx, records, stats)

    def process_one(self, tx: Tx, rec: dict, stats: Stats) -> None:
        getattr(self, f"_{self._kind(rec)}")(tx, rec, stats)

    # -- helpers -----------------------------------------------------------------------------
    @staticmethod
    def _find(tx: Tx, *, draft_id=None, message_id=None, thread_id=None, statuses=None, before=None) -> dict | None:
        row = core._find_outbound(tx, gmail_draft_id=draft_id, gmail_message_id=message_id)
        if row is None and thread_id:
            where = "gmail_thread_id = ?"
            params: list = [str(thread_id)]
            if statuses:
                where += f" AND status IN ({','.join('?' for _ in statuses)})"
                params += list(statuses)
            for r in tx.all(f"SELECT * FROM crm_outbound WHERE {where} ORDER BY prepared_at DESC, id DESC", tuple(params)):
                if before is None or timeutil.parse(r["prepared_at"]) <= before:
                    return dict(r)
        return row

    @staticmethod
    def _email_touch(tx: Tx, stats: Stats, pid: int, message_id: str, *, at, direction: str,
                     subject=None, via=None) -> int:
        row = tx.one("SELECT id FROM crm_touches WHERE event_key = ? AND person_id = ?", (f"gmail:{message_id}", pid))
        if row:
            return row["id"]
        tid, status = core.record_touch(tx, person_id=pid, channel="email", direction=direction, at=at,
                                        subject=subject, source="mail", source_ref=str(message_id),
                                        event_key=f"gmail:{message_id}", via=via)
        _count(stats, status)
        return tid

    # -- record kinds ------------------------------------------------------------------------
    def _log(self, tx: Tx, rec: dict, stats: Stats) -> None:
        cfg = tx.crm.config
        data = rec.get("data", rec)
        log_id = str(rec.get("id") or data.get("id") or "")
        status = (data.get("status") or "").lower()
        if status == "flagged" or (data.get("type") or "").lower() == "flagged":
            stats.bump("skipped_flagged")
            return
        if not log_id:
            raise ValueError("drafting log entry without an id")
        recipients = [e for e in (ident.normalize_email(x) for x in _EMAIL_RE.findall(data.get("to") or ""))
                      if e and e not in cfg.owner_emails]
        pid = None
        for e in recipients:
            pid = core.find_person_by_email(tx, e)
            if pid is None:
                pid, _ = _participant(tx, stats, e, None, name_source="mail", source="drafts", source_ref=log_id)
            if pid is not None:
                break
        if pid is None:
            stats.bump("skipped_no_recipient")
            return
        subject = (data.get("subject") or "").split(" — ")[0].strip()[:300] or None
        message_id = data.get("messageId") or None
        new_status = _LOG_STATUS.get(status)
        existing = core._find_outbound(tx, source_ref=f"drafts:{log_id}", gmail_message_id=message_id)
        if existing is None:
            if status == "gone":
                new_status = "not_sent"  # a later sent record for the same draft or thread moves it to sent
            res = core.log_outbound(tx, person_id=pid, format=data.get("type") or "draft", trigger="event",
                                    trigger_ref=data.get("basedOnMessageId") or None, agent=cfg.drafts_agent,
                                    status=new_status or "prepared", subject=subject, gmail_message_id=message_id,
                                    gmail_thread_id=data.get("threadId") or None,
                                    prepared_at=data.get("created") or None, source_ref=f"drafts:{log_id}")
            stats.bump("notes_added")
            return
        if status == "gone" and existing["status"] in ("prepared", "edited"):
            new_status = "not_sent"
        if new_status and existing["status"] != "sent" and new_status != existing["status"]:
            core.log_outbound(tx, outbound_id=existing["id"], status=new_status)
            stats.bump("notes_updated")

    def _draft(self, tx: Tx, rec: dict, stats: Stats) -> None:
        row = self._find(tx, draft_id=rec.get("draft_id"), message_id=rec.get("message_id"))
        if row is None:
            stats.bump("drafts_unmatched")
            return
        updates = {"gmail_draft_id": rec.get("draft_id"), "gmail_message_id": rec.get("message_id"),
                   "gmail_thread_id": rec.get("thread_id")}
        if rec.get("edited") and row["status"] == "prepared":
            updates["status"] = "edited"
        res = core.log_outbound(tx, outbound_id=row["id"], **{k: v for k, v in updates.items() if v})
        if res.get("changed"):
            stats.bump("notes_updated")

    def _draft_gone(self, tx: Tx, rec: dict, stats: Stats) -> None:
        row = self._find(tx, draft_id=rec.get("draft_id"), message_id=rec.get("message_id"))
        if row is not None and row["status"] in ("prepared", "edited"):
            core.log_outbound(tx, outbound_id=row["id"], status="not_sent")
            stats.bump("notes_updated")

    def _sent(self, tx: Tx, rec: dict, stats: Stats) -> None:
        at = timeutil.parse(rec["at"])
        if tx.one("SELECT o.id FROM crm_outbound o JOIN crm_touches t ON t.id = o.sent_touch_id "
                  "WHERE t.event_key = ?", (f"gmail:{rec['message_id']}",)):
            return  # already linked on an earlier run
        row = self._find(tx, draft_id=rec.get("draft_id"), message_id=rec.get("message_id"),
                         thread_id=rec.get("thread_id"), statuses=("prepared", "edited", "not_sent"), before=at)
        if row is None:
            stats.bump("sent_unmatched")
            return
        if row["status"] == "sent" and row["sent_touch_id"]:
            return
        pid = row["person_id"]
        to = [e for e, _ in _addrs(rec.get("to"))]
        via = next((e for e in to if core.find_person_by_email(tx, e) == pid), to[0] if to else None)
        tid = self._email_touch(tx, stats, pid, str(rec["message_id"]), at=at, direction="out",
                                subject=rec.get("subject"), via=via) if pid is not None else None
        core.log_outbound(tx, outbound_id=row["id"], status="sent", sent_touch_id=tid, sent_at=at,
                          gmail_thread_id=rec.get("thread_id"))
        stats.bump("notes_sent")

    def _reply(self, tx: Tx, rec: dict, stats: Stats) -> None:
        at = timeutil.parse(rec["at"])
        thread = rec.get("thread_id")
        if not thread:
            return
        for row in tx.all("SELECT * FROM crm_outbound WHERE gmail_thread_id = ? AND status = 'sent' "
                          "AND reply_touch_id IS NULL ORDER BY sent_at", (str(thread),)):
            if row["sent_at"] and timeutil.parse(row["sent_at"]) >= at:
                continue
            sender, name = _addr(rec.get("from"))
            pid = core.find_person_by_email(tx, sender) if sender else None
            if pid is None and sender:
                pid, _ = _participant(tx, stats, sender, name, name_source="mail", source="drafts",
                                      source_ref=str(rec.get("message_id")))
            if pid is None:
                stats.bump("replies_unmatched")
                return
            tid = self._email_touch(tx, stats, pid, str(rec["message_id"]), at=at, direction="in",
                                    subject=rec.get("subject"), via=sender)
            core.log_outbound(tx, outbound_id=row["id"], reply_touch_id=tid)
            stats.bump("replies_linked")
            return
