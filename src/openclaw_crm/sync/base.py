"""Sync job framework: providers, cursors and run logging.

A job turns normalized source records into people, orgs and touches. Every job is
idempotent and keyed on the source's own IDs, so a rerun adds no rows.

A provider fetches records: ``fetch(cursor) -> (records, new_cursor)``. Built-in providers
read JSON/JSONL files or call a Python function named in crm.toml, which is the seam for
OpenClaw's existing Gmail, Calendar, Fireflies and QuickBooks clients:

    [crm.providers]
    mail = "openclaw.ingest.gmail:records_for_crm"     # fn(cursor, config) -> (records, cursor)
"""

from __future__ import annotations

import importlib
import json
import sqlite3
from pathlib import Path
from typing import Callable, Iterable, Protocol

from .. import timeutil
from ..db import CRMError, Tx


class Provider(Protocol):
    def fetch(self, cursor: str | None) -> tuple[Iterable[dict], str | None]: ...


class JsonFileProvider:
    """Records from a JSON array, a JSONL file, or a directory of them. The cursor is not used."""

    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()

    def fetch(self, cursor):
        files = sorted(self.path.glob("*.json*")) if self.path.is_dir() else [self.path]
        records: list[dict] = []
        for f in files:
            text = f.read_text(encoding="utf-8")
            stripped = text.lstrip()
            if stripped.startswith("["):
                records.extend(json.loads(stripped))
            elif stripped.startswith("{") and f.suffix == ".json":
                data = json.loads(stripped)
                records.extend(data.get("records") or data.get("items") or [data])
            else:
                records.extend(json.loads(line) for line in text.splitlines() if line.strip())
        return records, cursor


class ListProvider:
    def __init__(self, records: Iterable[dict]):
        self.records = list(records)

    def fetch(self, cursor):
        return self.records, cursor


class CallableProvider:
    """Calls ``module:function(cursor, config)``, which returns (records, new_cursor)."""

    def __init__(self, target: str, config):
        module, _, name = target.partition(":")
        self.fn: Callable = getattr(importlib.import_module(module), name)
        self.config = config

    def fetch(self, cursor):
        return self.fn(cursor, self.config)


class Stats(dict):
    def bump(self, key: str, n: int = 1) -> None:
        self[key] = self.get(key, 0) + n


class Job:
    name: str = ""
    caller: str = ""

    def default_provider(self, crm, input_path: str | None):
        target = (getattr(crm.config, "providers", None) or {}).get(self.name)
        if input_path:
            return JsonFileProvider(input_path)
        if target:
            return CallableProvider(target, crm.config)
        raise CRMError(f"sync_{self.name} has no provider: pass an input file, or set "
                       f"[crm.providers] {self.name} = 'module:function' in crm.toml")

    def process(self, tx: Tx, records: Iterable[dict], stats: Stats) -> None:
        for rec in records:
            stats.bump("records")
            try:
                with tx.savepoint():
                    self.process_one(tx, rec, stats)
            except (CRMError, ValueError, KeyError, sqlite3.IntegrityError) as exc:
                stats.bump("errors")
                errs = stats.setdefault("error_samples", [])
                if len(errs) < 10:
                    errs.append({"record": str(rec.get("id") or rec.get("guid") or "")[:80], "error": str(exc)[:300]})

    def process_one(self, tx: Tx, rec: dict, stats: Stats) -> None:
        raise NotImplementedError


def get_cursor(conn, job: str) -> str | None:
    row = conn.execute("SELECT cursor FROM crm_sync_state WHERE job = ?", (job,)).fetchone()
    return row["cursor"] if row else None


def run(crm, job: Job, provider: Provider | None = None, *, input_path: str | None = None,
        dry_run: bool = False) -> dict:
    """Fetch from the provider, process every record in one transaction, save the cursor, log the run."""
    started = timeutil.now_iso()
    stats = Stats()
    new_cursor = None
    status, error = "ok", None
    try:
        provider = provider or job.default_provider(crm, input_path)
        with crm.read() as conn:
            cursor = get_cursor(conn, job.name)
        records, new_cursor = provider.fetch(cursor)
        with crm.write(job.caller or f"sync:{job.name}", f"sync_{job.name}", dry_run=dry_run) as tx:
            before = tx.change_count
            job.process(tx, records, stats)
            stats["changes"] = tx.change_count - before
            if getattr(provider, "new_cursor", None) is not None:
                new_cursor = provider.new_cursor
            if not dry_run:
                tx.conn.execute(
                    "INSERT INTO crm_sync_state(job, cursor, last_run_at, last_status, last_stats) VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(job) DO UPDATE SET cursor = excluded.cursor, last_run_at = excluded.last_run_at, "
                    "last_status = excluded.last_status, last_stats = excluded.last_stats",
                    (job.name, new_cursor if new_cursor is not None else cursor, started, "ok", json.dumps(stats)))
            batch_id = tx.root_batch_id
    except Exception as exc:  # logged, then raised
        status, error = "error", f"{type(exc).__name__}: {exc}"
        if not dry_run:
            with crm.lock:
                crm.conn.execute("INSERT INTO crm_sync_runs(job, started_at, finished_at, status, stats, error) "
                                 "VALUES (?, ?, ?, ?, ?, ?)",
                                 (job.name, started, timeutil.now_iso(), status, json.dumps(stats), error))
        raise
    if not dry_run:
        with crm.lock:
            crm.conn.execute("INSERT INTO crm_sync_runs(job, started_at, finished_at, status, stats, error) "
                             "VALUES (?, ?, ?, ?, ?, ?)",
                             (job.name, started, timeutil.now_iso(), status, json.dumps(stats), error))
    return {"job": job.name, "dry_run": dry_run, "status": status, "stats": dict(stats),
            "batch_id": None if dry_run else batch_id}
