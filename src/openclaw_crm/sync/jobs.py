"""The sync jobs for mail, calendar, Fireflies, Messages and QuickBooks.

Each takes normalized records (formats in docs/SYNC_FORMATS.md). Touches store subject
lines and source IDs only: no message, transcript or text bodies are ever read into the CRM.
"""

from __future__ import annotations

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
    kind = ident.classify_address(email, name, extra_role_localparts=cfg.extra_role_localparts)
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
