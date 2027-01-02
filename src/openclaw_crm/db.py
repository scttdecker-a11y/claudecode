"""SQLite access, the change log and undo.

Every write goes through a ``Tx``. A Tx is one SQLite transaction and one change-log
batch: each insert, update and delete it makes is recorded in ``crm_changes`` with the
row's values before and after, under the Tx's batch id and caller. ``undo_batch``
replays a batch backwards. A dry-run Tx records the same changes, reports them and
rolls everything back.
"""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from contextlib import contextmanager
from importlib import resources
from pathlib import Path
from typing import Any, Iterator

from . import timeutil

SCHEMA_VERSION = "4"


def _schema_sql() -> str:
    return resources.files("openclaw_crm").joinpath("schema.sql").read_text()


def _create_statement(table: str) -> str:
    """The CREATE TABLE statement for one table, as schema.sql has it now."""
    m = re.search(rf"CREATE TABLE IF NOT EXISTS {table} \(.*?\n\);", _schema_sql(), re.S)
    if not m:
        raise RuntimeError(f"schema.sql has no table {table}")
    return m.group(0)


def _migrate_2_to_3(conn: sqlite3.Connection) -> None:
    """Version 3: network map categories and baselines, and more kinds of org link."""
    conn.execute("ALTER TABLE crm_orgs ADD COLUMN category TEXT")
    conn.execute("ALTER TABLE crm_people ADD COLUMN category TEXT")
    # SQLite cannot change a CHECK constraint in place, so crm_org_links is rebuilt with the new kinds.
    # schema.sql recreates its indexes once the migration is done.
    cols = ", ".join(r[1] for r in conn.execute("PRAGMA table_info(crm_org_links)"))
    conn.execute("ALTER TABLE crm_org_links RENAME TO crm_org_links_v2")
    for index in ("crm_org_links_pair", "crm_org_links_label", "crm_org_links_to"):
        conn.execute(f"DROP INDEX IF EXISTS {index}")
    conn.execute(_create_statement("crm_org_links"))
    conn.execute(f"INSERT INTO crm_org_links ({cols}) SELECT {cols} FROM crm_org_links_v2")
    conn.execute("DROP TABLE crm_org_links_v2")


def _migrate_3_to_4(conn: sqlite3.Connection) -> None:
    """Version 4: a relationship can be put off until a date."""
    conn.execute("ALTER TABLE crm_relationships ADD COLUMN put_off_until TEXT")


# Steps that bring an older database up to SCHEMA_VERSION: {from_version: function(conn)}.
# Version 1 came from the first build, which was never deployed; it is rebuilt, not migrated.
MIGRATIONS: dict[int, Any] = {2: _migrate_2_to_3, 3: _migrate_3_to_4}

JSON_COLUMNS = {"aliases", "tags", "billing_emails", "qb_customer_ids", "evidence", "recent"}
# Bookkeeping tables whose writes are not logged as data changes.
# crm_merges is an audit log of its own: undoing a merge marks its row undone instead of deleting it.
UNLOGGED_TABLES = {"crm_changes", "crm_sync_state", "crm_sync_runs", "crm_meta", "crm_merges"}
TIMESTAMP_FIELDS = ("created_at", "updated_at")


class CRMError(Exception):
    code = "error"

    def to_dict(self) -> dict:
        return {"error": self.code, "message": str(self)}


class NotFound(CRMError):
    code = "not_found"


class Invalid(CRMError):
    code = "invalid"


class PermissionDenied(CRMError):
    code = "permission_denied"


class Conflict(CRMError):
    code = "conflict"


def connect(path: str | Path) -> sqlite3.Connection:
    path = str(path)
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    if path != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    init_schema(conn)
    return conn


def schema_version(conn: sqlite3.Connection) -> int | None:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'crm_meta'").fetchone():
        return None
    row = conn.execute("SELECT value FROM crm_meta WHERE key = 'schema_version'").fetchone()
    return int(row[0]) if row else None


def init_schema(conn: sqlite3.Connection) -> None:
    version = schema_version(conn)
    target = int(SCHEMA_VERSION)
    while version is not None and version < target:
        step = MIGRATIONS.get(version)
        if step is None:
            raise CRMError(f"this database has schema version {version}, from an earlier build that has no "
                           f"migration to version {target}. Move the file aside and rebuild it with "
                           f"`crm init`, the imports and the sync jobs.")
        conn.execute("BEGIN IMMEDIATE")
        try:
            step(conn)
            version += 1
            conn.execute("UPDATE crm_meta SET value = ? WHERE key = 'schema_version'", (str(version),))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        _columns_cache.clear()
    conn.executescript(_schema_sql())
    conn.execute(
        "INSERT INTO crm_meta(key, value) VALUES ('schema_version', ?) "
        "ON CONFLICT(key) DO NOTHING",
        (SCHEMA_VERSION,),
    )


_columns_cache: dict[str, list[str]] = {}


def table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    if table not in _columns_cache:
        _columns_cache[table] = [r["name"] for r in conn.execute(f"PRAGMA table_info({table})")]
    return _columns_cache[table]


def _encode(column: str, value: Any) -> Any:
    if column in JSON_COLUMNS and not isinstance(value, str) and value is not None:
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bool):
        return int(value)
    return value


def row_to_dict(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    out = {}
    for key in row.keys():
        value = row[key]
        if key in JSON_COLUMNS and isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                pass
        out[key] = value
    return out


def _raw(row: sqlite3.Row | None) -> dict | None:
    return None if row is None else {k: row[k] for k in row.keys()}


class Tx:
    """One transaction and one change-log batch."""

    def __init__(self, conn: sqlite3.Connection, caller: str, tool: str, *,
                 is_human: bool = False, dry_run: bool = False, crm=None, access=None):
        if not caller or not str(caller).strip():
            raise Invalid("caller is required: say who is making the change, e.g. 'daily-brief', 'assistant' or the owner's name")
        self.conn = conn
        self.caller = str(caller).strip()
        self.tool = tool
        self.is_human = is_human
        self.dry_run = dry_run
        self.crm = crm  # the CRM service object (config, entity index)
        self.access = access  # access.Access, or None for no zone checks (the owner, sync jobs, undo)
        self.batch_id = uuid.uuid4().hex[:16]
        self.root_batch_id = self.batch_id
        self.change_count = 0
        self._savepoints = 0
        self._start_change_id = 0

    # -- transaction control -------------------------------------------------
    def begin(self) -> None:
        self.conn.execute("BEGIN IMMEDIATE")
        self._start_change_id = self.conn.execute("SELECT COALESCE(MAX(id), 0) FROM crm_changes").fetchone()[0]

    def commit(self) -> None:
        if self.dry_run:
            self.conn.execute("ROLLBACK")
        else:
            self.conn.execute("COMMIT")

    def rollback(self) -> None:
        if self.conn.in_transaction:
            self.conn.execute("ROLLBACK")

    @contextmanager
    def savepoint(self) -> Iterator[None]:
        """Run a block that is rolled back on its own if it raises."""
        self._savepoints += 1
        name = f"sp{self._savepoints}"
        self.conn.execute(f"SAVEPOINT {name}")
        try:
            yield
        except BaseException:
            self.conn.execute(f"ROLLBACK TO {name}")
            self.conn.execute(f"RELEASE {name}")
            raise
        else:
            self.conn.execute(f"RELEASE {name}")

    @contextmanager
    def sub_batch(self) -> Iterator[str]:
        """Give the changes made inside the block their own batch id, so they can be undone alone.
        Nested blocks share the outer block's id."""
        outer = self.batch_id
        if outer != self.root_batch_id:
            yield outer
            return
        self.batch_id = uuid.uuid4().hex[:16]
        try:
            yield self.batch_id
        finally:
            self.batch_id = outer

    # -- reads -----------------------------------------------------------------
    def get(self, table: str, row_id: int) -> dict | None:
        return row_to_dict(self.conn.execute(f"SELECT * FROM {table} WHERE id = ?", (row_id,)).fetchone())

    def one(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        return self.conn.execute(sql, params).fetchone()

    def all(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, params).fetchall()

    # -- logged writes -----------------------------------------------------------
    def _log(self, op: str, table: str, row_id: int, before: dict | None, after: dict | None) -> None:
        self.change_count += 1
        if table in UNLOGGED_TABLES:
            return
        self.conn.execute(
            "INSERT INTO crm_changes(batch_id, root_batch, at, caller, tool, op, record_type, record_id, before, after) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (self.batch_id, self.root_batch_id, timeutil.now_iso(), self.caller, self.tool, op, table, row_id,
             json.dumps(before, ensure_ascii=False) if before is not None else None,
             json.dumps(after, ensure_ascii=False) if after is not None else None),
        )

    def _check_zone(self, table: str, row: dict | None) -> None:
        if self.access is not None and row is not None:
            self.access.check_row(table, row)

    def insert(self, table: str, values: dict, *, row_id: int | None = None) -> int:
        cols = table_columns(self.conn, table)
        values = {k: _encode(k, v) for k, v in values.items() if k in cols}
        self._check_zone(table, values)
        stamp = timeutil.now_iso()
        for f in TIMESTAMP_FIELDS:
            if f in cols and not values.get(f):
                values[f] = stamp
        if row_id is not None:
            values["id"] = row_id
        names = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        cur = self.conn.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})", tuple(values.values()))
        new_id = cur.lastrowid if row_id is None else row_id
        after = _raw(self.conn.execute(f"SELECT * FROM {table} WHERE id = ?", (new_id,)).fetchone())
        self._log("insert", table, new_id, None, after)
        return new_id

    def update(self, table: str, row_id: int, values: dict) -> bool:
        """Update the given columns; log and return True only if something changed."""
        cols = table_columns(self.conn, table)
        current = _raw(self.conn.execute(f"SELECT * FROM {table} WHERE id = ?", (row_id,)).fetchone())
        if current is None:
            raise NotFound(f"{table} {row_id} not found")
        self._check_zone(table, current)
        values = {k: _encode(k, v) for k, v in values.items() if k in cols and k != "id"}
        if "zone" in values or "zone_org_id" in values:
            self._check_zone(table, {**current, **values})
        changed = {k: v for k, v in values.items() if current.get(k) != v}
        if not changed:
            return False
        if "updated_at" in cols and "updated_at" not in changed:
            changed["updated_at"] = timeutil.now_iso()
        sets = ", ".join(f"{k} = ?" for k in changed)
        self.conn.execute(f"UPDATE {table} SET {sets} WHERE id = ?", (*changed.values(), row_id))
        before = {k: current.get(k) for k in changed}
        self._log("update", table, row_id, before, changed)
        return True

    def delete(self, table: str, row_id: int) -> None:
        current = _raw(self.conn.execute(f"SELECT * FROM {table} WHERE id = ?", (row_id,)).fetchone())
        if current is None:
            return
        self._check_zone(table, current)
        self.conn.execute(f"DELETE FROM {table} WHERE id = ?", (row_id,))
        self._log("delete", table, row_id, current, None)

    # -- provenance ------------------------------------------------------------------
    def add_source(self, record_type: str, record_id: int, source: str, source_ref: str | None = "",
                   field: str = "") -> None:
        """Record that ``source`` vouches for a record (or one field of it). Re-seeing it bumps last_seen."""
        source_ref = "" if source_ref is None else str(source_ref)
        row = self.one(
            "SELECT id FROM crm_sources WHERE record_type = ? AND record_id = ? AND field = ? "
            "AND source = ? AND source_ref = ?",
            (record_type, record_id, field, source, source_ref),
        )
        stamp = timeutil.now_iso()
        if row:
            self.conn.execute("UPDATE crm_sources SET last_seen = ? WHERE id = ?", (stamp, row["id"]))
            return
        self.insert("crm_sources", {
            "record_type": record_type, "record_id": record_id, "field": field,
            "source": source, "source_ref": source_ref, "first_seen": stamp, "last_seen": stamp,
        })

    # -- reporting -------------------------------------------------------------------------
    def changes(self) -> list[dict]:
        rows = self.all("SELECT * FROM crm_changes WHERE id > ? ORDER BY id", (self._start_change_id,))
        out = []
        for r in rows:
            out.append({
                "op": r["op"], "table": r["record_type"], "id": r["record_id"],
                "before": json.loads(r["before"]) if r["before"] else None,
                "after": json.loads(r["after"]) if r["after"] else None,
            })
        return out


def undo_batch(conn: sqlite3.Connection, batch_id: str, caller: str, *, is_human: bool = False,
               force: bool = False) -> dict:
    """Reverse every change of a batch, newest first. Refuses if a row has changed since, unless forced.

    A tool call's batch id also undoes the merges made inside it; a merge's own batch id
    (from crm_merges) undoes just that merge.
    """
    rows = conn.execute(
        "SELECT * FROM crm_changes WHERE (batch_id = ? OR root_batch = ?) AND undone_at IS NULL ORDER BY id DESC",
        (batch_id, batch_id),
    ).fetchall()
    if not rows:
        raise NotFound(f"no changes to undo in batch {batch_id}")
    if not is_human:
        others = sorted({r["caller"] for r in rows if r["caller"] != caller})
        if others:
            raise PermissionDenied(f"batch {batch_id} was made by {others}; only that caller or the owner can undo it")
    tx = Tx(conn, caller, "undo", is_human=is_human)
    tx.begin()
    try:
        reversed_count = 0
        for r in rows:
            table, rid = r["record_type"], r["record_id"]
            before = json.loads(r["before"]) if r["before"] else None
            after = json.loads(r["after"]) if r["after"] else None
            current = _raw(conn.execute(f"SELECT * FROM {table} WHERE id = ?", (rid,)).fetchone())
            if r["op"] == "insert":
                if current is None:
                    continue
                _check_unchanged(table, rid, current, after, force)
                try:
                    tx.delete(table, rid)
                except sqlite3.IntegrityError as exc:
                    raise Conflict(f"cannot undo: later records still point at {table} {rid} ({exc})") from exc
            elif r["op"] == "update":
                if current is None:
                    raise Conflict(f"cannot undo: {table} {rid} no longer exists")
                _check_unchanged(table, rid, current, after, force)
                tx.update(table, rid, {k: v for k, v in before.items() if k != "updated_at"})
            elif r["op"] == "delete":
                if current is not None:
                    continue
                cols = {k: v for k, v in before.items() if k != "id"}
                names = ", ".join(["id", *cols])
                marks = ", ".join("?" for _ in range(len(cols) + 1))
                conn.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})", (rid, *cols.values()))
                tx._log("insert", table, rid, None, before)
            reversed_count += 1
        stamp = timeutil.now_iso()
        undone_batches = {r["batch_id"] for r in rows}
        conn.execute("UPDATE crm_changes SET undone_at = ? WHERE id IN (%s)" % ",".join("?" * len(rows)),
                     (stamp, *[r["id"] for r in rows]))
        for b in undone_batches:
            conn.execute("UPDATE crm_merges SET undone_at = ? WHERE batch_id = ?", (stamp, b))
        tx.commit()
    except BaseException:
        tx.rollback()
        raise
    return {"undone_batch": batch_id, "reversed": reversed_count, "undo_batch": tx.batch_id}


def _check_unchanged(table: str, rid: int, current: dict, after: dict | None, force: bool) -> None:
    if force or not after:
        return
    drift = {k: {"expected": v, "now": current.get(k)} for k, v in after.items()
             if k not in ("updated_at", "created_at", "last_seen") and current.get(k) != v}
    if drift:
        raise Conflict(f"cannot undo: {table} {rid} changed since ({drift}); pass force to undo anyway")
