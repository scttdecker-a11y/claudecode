"""The CRM object: one database connection, the configuration and the OpenClaw entity index."""

from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Iterator

from . import db, timeutil
from .access import Access, build_access
from .config import Config
from .entities import EntityIndex


class CRM:
    def __init__(self, config: Config | None = None, *, db_path=None, pinned_caller: str | None = None):
        self.config = config or Config.load()
        # When set (crm serve --caller NAME), every tool call runs as this caller whatever it claims.
        self.pinned_caller = pinned_caller.strip() if pinned_caller else None
        if db_path is not None:
            self.config.db_path = db_path
        timeutil.set_zone(self.config.tz)
        self.conn = db.connect(self.config.db_path)
        self.entities = EntityIndex(self.config.ie_db_path, self.config.openclaw_columns)
        self.lock = threading.RLock()

    def close(self) -> None:
        self.conn.close()

    def access_for(self, caller: str | None) -> Access:
        """What a caller may do: its tools and data zones (see access.py)."""
        from .core import find_orgs_by_name

        def resolve(name: str):
            ids = find_orgs_by_name(self.conn, name)
            return ids[0] if len(ids) == 1 else None

        with self.lock:
            return build_access(self.config, caller, resolve)

    @contextmanager
    def write(self, caller: str, tool: str, *, dry_run: bool = False,
              access: Access | None = None) -> Iterator[db.Tx]:
        """A transaction whose changes are logged under one batch; rolled back on error or dry run.

        Writes to orgs, people, touches and opportunities are checked against the caller's data zones."""
        with self.lock:
            access = access or self.access_for(caller)
            tx = db.Tx(self.conn, caller, tool, is_human=self.config.is_human(caller), dry_run=dry_run, crm=self,
                       access=None if access.unrestricted else access)
            tx.begin()
            try:
                yield tx
            except BaseException:
                tx.rollback()
                raise
            else:
                tx.commit()

    @contextmanager
    def read(self) -> Iterator:
        with self.lock:
            yield self.conn

    def undo(self, batch_id: str, caller: str, *, force: bool = False) -> dict:
        with self.lock:
            return db.undo_batch(self.conn, batch_id, caller, is_human=self.config.is_human(caller), force=force)

    def stats(self) -> dict:
        tables = ["crm_orgs", "crm_org_domains", "crm_people", "crm_person_emails", "crm_person_phones",
                  "crm_affiliations", "crm_relationships", "crm_org_links", "crm_touches", "crm_opportunities",
                  "crm_stage_history", "crm_outbound", "crm_conflicts", "crm_categories", "crm_baselines",
                  "crm_sources", "crm_merges", "crm_review_queue", "crm_changes"]
        with self.lock:
            out = {t: self.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}
            out["orgs_active"] = self.conn.execute(
                "SELECT COUNT(*) FROM crm_orgs WHERE merged_into_id IS NULL").fetchone()[0]
            out["people_active"] = self.conn.execute(
                "SELECT COUNT(*) FROM crm_people WHERE merged_into_id IS NULL").fetchone()[0]
            out["review_open"] = self.conn.execute(
                "SELECT COUNT(*) FROM crm_review_queue WHERE status = 'open'").fetchone()[0]
        return out
