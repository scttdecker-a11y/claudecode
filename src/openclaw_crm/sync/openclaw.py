"""Backfill from OpenClaw's ie.db, then incremental by created_at.

Reads entities, engagement_orgs, contacts, engagement_observations and contact_activities,
read-only. Column names are found by introspection (see entities.pick); run
``crm openclaw-describe`` on the Mac mini to see the real schema, and set overrides in
``[crm.openclaw_columns.<table>]`` if a guess is wrong.
"""

from __future__ import annotations

import json
import re
import sqlite3

from .. import core
from .. import identity as ident
from ..db import CRMError, Tx
from ..entities import columns_of, open_readonly, pick, split_multi, table_names
from .base import Job, Stats

PLACEHOLDER = re.compile(r"^\s*(tbd|tba|unknown|n/?a)\b|primary contact", re.I)
GMAIL_ID = re.compile(r"\b([0-9a-f]{15,16})\b")
CHANNEL_WORDS = {"email": "email", "mail": "email", "gmail": "email", "meeting": "meeting", "call": "call",
                 "phone": "call", "transcript": "meeting", "fireflies": "meeting", "calendar": "meeting",
                 "text": "text", "sms": "text", "imessage": "text", "message": "text", "invoice": "invoice"}


def _channel(value, default="other") -> str:
    text = str(value or "").lower()
    for word, channel in CHANNEL_WORDS.items():
        if word in text:
            return channel
    return default


class OpenClawSource:
    """Column-mapped reader over ie.db."""

    def __init__(self, path, overrides: dict | None = None):
        self.conn = open_readonly(path)
        self.tables = table_names(self.conn)
        self.overrides = overrides or {}

    def close(self):
        self.conn.close()

    def cols(self, table: str) -> list[str]:
        return columns_of(self.conn, table)

    def col(self, table: str, field: str, *candidates: str, required: bool = False) -> str | None:
        return pick(self.cols(table), *candidates, override=self.overrides.get(table, {}).get(field),
                    required=required, table=table)

    def rows(self, table: str, since_col: str | None, since) -> list[sqlite3.Row]:
        if table not in self.tables:
            return []
        if since_col and since is not None:
            return self.conn.execute(f"SELECT * FROM {table} WHERE {since_col} > ? ORDER BY {since_col}",
                                     (since,)).fetchall()
        order = f" ORDER BY {since_col}" if since_col else ""
        return self.conn.execute(f"SELECT * FROM {table}{order}").fetchall()


class OpenClawJob(Job):
    name = "openclaw"
    caller = "sync:openclaw"

    def default_provider(self, crm, input_path):
        path = input_path or crm.config.ie_db_path
        if not path:
            raise CRMError("sync_openclaw needs ie.db: set CRM_IE_DB_PATH or ie_db_path in crm.toml")
        return _IeDbProvider(path, crm.config.openclaw_columns)

    def process(self, tx: Tx, records, stats: Stats) -> None:
        # `records` is a single bundle: the source and the per-table cursor.
        bundle = list(records)[0]
        src: OpenClawSource = bundle["source"]
        cursor: dict = bundle["cursor"]
        new_cursor = dict(cursor)
        try:
            self._engagement_orgs(tx, src, cursor, new_cursor, stats)
            self._entities(tx, src, stats)
            self._contacts(tx, src, cursor, new_cursor, stats)
            self._observations(tx, src, cursor, new_cursor, stats)
            self._activities(tx, src, cursor, new_cursor, stats)
        finally:
            src.close()
        bundle["provider"].new_cursor = json.dumps(new_cursor)

    # -- each table -------------------------------------------------------------------------
    def _since(self, src: OpenClawSource, table: str) -> str | None:
        if table not in src.tables:
            return None
        return src.col(table, "created_at", "created_at", "inserted_at", "created", "id")

    def _each(self, tx: Tx, rows, stats: Stats, fn) -> None:
        for row in rows:
            stats.bump("records")
            try:
                with tx.savepoint():
                    fn(row)
            except (CRMError, ValueError, KeyError, sqlite3.IntegrityError) as exc:
                stats.bump("errors")
                errs = stats.setdefault("error_samples", [])
                if len(errs) < 10:
                    errs.append({"record": str(dict(row).get("id", ""))[:40], "error": str(exc)[:300]})

    def _track(self, new_cursor: dict, table: str, since_col: str | None, row) -> None:
        if since_col and row[since_col] is not None:
            current = new_cursor.get(table)
            if current is None or str(row[since_col]) > str(current):
                new_cursor[table] = row[since_col]

    def _engagement_orgs(self, tx, src, cursor, new_cursor, stats):
        table = "engagement_orgs"
        if table not in src.tables:
            return
        domain_col = src.col(table, "domain", "domain", "email_domain", required=True)
        since = self._since(src, table)

        def one(row):
            self._track(new_cursor, table, since, row)
            domain = ident.normalize_domain(row[domain_col])
            if domain and not core.find_org_by_domain(tx, domain):
                if core.ensure_org_for_domain(tx, domain, source="openclaw", source_ref=f"{table}:{domain}"):
                    stats.bump("orgs_added")
        self._each(tx, src.rows(table, since, cursor.get(table)), stats, one)

    def _entities(self, tx, src, stats):
        """Orgs for entities that have contacts or engagement links."""
        if "entities" not in src.tables:
            return
        referenced: set = set()
        for table in ("contacts", "engagement_orgs"):
            if table in src.tables:
                col = src.col(table, "entity_id", "entity_id")
                if col:
                    referenced |= {r[0] for r in src.conn.execute(f"SELECT DISTINCT {col} FROM {table}") if r[0]}
        id_col = src.col("entities", "id", "id", "entity_id", required=True)
        name_col = src.col("entities", "name", "name", "entity_name", "company_name", "display_name", required=True)
        kind_col = src.col("entities", "type", "type", "entity_type", "kind", "category")
        domain_cols = [c for c in src.cols("entities")
                       if c.lower() in ("domain", "domains", "website", "url", "primary_domain")]
        for row in src.conn.execute("SELECT * FROM entities"):
            eid = row[id_col]
            if eid not in referenced:
                continue
            stats.bump("records")
            if tx.one("SELECT id FROM crm_orgs WHERE entity_id = ? AND merged_into_id IS NULL", (eid,)):
                continue
            domains = [d for c in domain_cols for d in split_multi(row[c])]
            kind = ident.map_org_kind(row[kind_col]) if kind_col else None
            try:
                with tx.savepoint():
                    res = core.upsert_org(tx, name=row[name_col], kind=kind or "company", domains=domains,
                                          entity_id=eid, source="openclaw", source_ref=f"entities:{eid}")
                    if res["created"]:
                        stats.bump("orgs_added")
            except CRMError as exc:
                stats.bump("errors")
                stats.setdefault("error_samples", []).append({"record": f"entities:{eid}", "error": str(exc)[:300]})

    def _org_for_entity(self, tx, eid) -> int | None:
        if eid is None:
            return None
        row = tx.one("SELECT id FROM crm_orgs WHERE entity_id = ? AND merged_into_id IS NULL", (eid,))
        return row["id"] if row else None

    def _contacts(self, tx, src, cursor, new_cursor, stats):
        table = "contacts"
        if table not in src.tables:
            return
        c = lambda f, *cands: src.col(table, f, *cands)  # noqa: E731
        id_col = src.col(table, "id", "id", "contact_id", required=True)
        name_col, first_col, last_col = c("name", "name", "full_name", "contact_name"), c("first_name", "first_name"), \
            c("last_name", "last_name")
        email_col, phone_col = c("email", "email", "email_address"), c("phone", "phone", "mobile", "phone_number")
        title_col, role_col = c("title", "title", "job_title"), c("role", "role", "contact_role")
        entity_col = c("entity_id", "entity_id")
        since = self._since(src, table)

        def one(row):
            self._track(new_cursor, table, since, row)
            name = row[name_col] if name_col else " ".join(p for p in (row[first_col] if first_col else None,
                                                                         row[last_col] if last_col else None) if p)
            email = row[email_col] if email_col else None
            if (not name or PLACEHOLDER.search(name)) and not ident.normalize_email(email):
                stats.bump("skipped_placeholder")
                return
            if name and PLACEHOLDER.search(name):
                name = None
            oid = self._org_for_entity(tx, row[entity_col]) if entity_col else None
            res = core.resolve_person(
                tx, emails=[email] if email else [], name=name, name_source="openclaw_contacts",
                phones=[row[phone_col]] if phone_col and row[phone_col] else [], org_id=oid,
                title=row[title_col] if title_col else None, role=row[role_col] if role_col else None,
                source="openclaw_contacts", source_ref=f"contacts:{row[id_col]}")
            if res["created"]:
                stats.bump("people_added")
        self._each(tx, src.rows(table, since, cursor.get(table)), stats, one)

    def _observations(self, tx, src, cursor, new_cursor, stats):
        table = "engagement_observations"
        if table not in src.tables:
            return
        c = lambda f, *cands: src.col(table, f, *cands)  # noqa: E731
        id_col = src.col(table, "id", "id", "observation_id", required=True)
        email_col = src.col(table, "email", "email", "email_address", "address", required=True)
        name_col = c("name", "name", "display_name", "person_name")
        kind_col = c("source", "source", "source_type", "channel", "kind", "type", "origin")
        when_col = c("observed_at", "observed_at", "seen_at", "occurred_at", "date", "message_date", "timestamp",
                     "created_at")
        subject_col = c("subject", "subject", "title", "meeting_title")
        ref_col = c("source_ref", "message_id", "gmail_id", "gmail_message_id", "source_id", "external_id",
                    "transcript_id", "ref")
        dir_col = c("direction", "direction")
        since = self._since(src, table)
        dedupe = tx.crm.config.meeting_dedupe_minutes

        def one(row):
            self._track(new_cursor, table, since, row)
            email = ident.normalize_email(row[email_col])
            if not email or email in tx.crm.config.owner_emails:
                return
            channel = _channel(row[kind_col] if kind_col else None, default="email")
            pid, ap_org = _person(tx, stats, email, row[name_col] if name_col else None,
                                  "mail" if channel == "email" else "fireflies", f"{table}:{row[id_col]}")
            if (pid is None and ap_org is None) or not when_col or not row[when_col]:
                return
            ref = str(row[ref_col]) if ref_col and row[ref_col] else None
            if ref and channel == "email":
                key = f"gmail:{ref}"
            elif ref and channel == "meeting":
                key = f"fireflies:{ref}"
            else:
                key = f"openclaw:{table}:{row[id_col]}"
            direction = row[dir_col] if dir_col and row[dir_col] in core.DIRECTIONS else None
            _, status = core.record_touch(
                tx, person_id=pid, org_id=ap_org if pid is None else None, channel=channel, direction=direction,
                at=row[when_col], subject=row[subject_col] if subject_col else None, source="openclaw",
                source_ref=f"{table}:{row[id_col]}", event_key=key, via=email,
                dedupe_minutes=dedupe if channel == "meeting" else None)
            stats.bump({"added": "touches_added", "exists": "touches_existing", "attached": "touches_deduped"}[status])
        self._each(tx, src.rows(table, since, cursor.get(table)), stats, one)

    def _activities(self, tx, src, cursor, new_cursor, stats):
        table = "contact_activities"
        if table not in src.tables:
            return
        c = lambda f, *cands: src.col(table, f, *cands)  # noqa: E731
        id_col = src.col(table, "id", "id", "activity_id", required=True)
        contact_col = src.col(table, "contact_id", "contact_id", required=True)
        kind_col = c("type", "activity_type", "type", "channel", "kind")
        when_col = c("date", "occurred_at", "activity_date", "date", "timestamp", "at", "created_at")
        subject_col = c("subject", "subject", "title", "summary")
        notes_col = c("notes", "notes", "note", "details")
        dir_col = c("direction", "direction")
        since = self._since(src, table)

        def one(row):
            self._track(new_cursor, table, since, row)
            srow = tx.one("SELECT record_id FROM crm_sources WHERE record_type = 'person' AND source = "
                          "'openclaw_contacts' AND source_ref = ?", (f"contacts:{row[contact_col]}",))
            if srow is None or not when_col or not row[when_col]:
                stats.bump("skipped_unknown_contact")
                return
            pid = core.canonical_person(tx, srow["record_id"])
            channel = _channel(row[kind_col] if kind_col else None)
            notes = str(row[notes_col]) if notes_col and row[notes_col] else ""
            gmail = GMAIL_ID.search(notes)
            if gmail and channel in ("other", "email"):
                channel = "email"
            key = f"gmail:{gmail.group(1)}" if gmail else f"openclaw:{table}:{row[id_col]}"
            direction = row[dir_col] if dir_col and row[dir_col] in core.DIRECTIONS else None
            # Notes may hold message content: only the subject column is kept.
            _, status = core.record_touch(
                tx, person_id=pid, channel=channel, direction=direction, at=row[when_col],
                subject=row[subject_col] if subject_col else None, source="openclaw",
                source_ref=f"{table}:{row[id_col]}", event_key=key)
            stats.bump({"added": "touches_added", "exists": "touches_existing", "attached": "touches_deduped"}[status])
        self._each(tx, src.rows(table, since, cursor.get(table)), stats, one)


def _person(tx, stats, email, name, name_source, ref):
    from .jobs import _participant
    return _participant(tx, stats, email, name, name_source=name_source, source="openclaw", source_ref=ref)


class _IeDbProvider:
    """Hands the job a reader over ie.db plus the per-table cursor; the job sets new_cursor."""

    def __init__(self, path, overrides):
        self.path = path
        self.overrides = overrides
        self.new_cursor = None

    def fetch(self, cursor):
        bundle = {"source": OpenClawSource(self.path, self.overrides),
                  "cursor": json.loads(cursor) if cursor else {}, "provider": self}
        return [bundle], None
