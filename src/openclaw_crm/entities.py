"""Read-only access to OpenClaw's ie.db: entity links and engagement_orgs' suggested types.

The CRM never writes to ie.db. Column names are found by introspection, with
overrides from ``[crm.openclaw_columns]`` in crm.toml, because this module was
written without a copy of ie.db's schema. ``crm openclaw-describe`` prints the
real schema so the candidates below can be checked.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from .identity import normalize_domain, org_name_key


def pick(columns: list[str], *candidates: str, override: str | None = None,
         required: bool = False, table: str = "") -> str | None:
    if override:
        if override not in columns:
            raise KeyError(f"{table}.{override} (from crm.toml) is not a column; columns are {columns}")
        return override
    lower = {c.lower(): c for c in columns}
    for cand in candidates:
        if cand.lower() in lower:
            return lower[cand.lower()]
    if required:
        raise KeyError(
            f"none of {list(candidates)} is a column of {table}; columns are {columns}. "
            f"Set [crm.openclaw_columns.{table}] in crm.toml."
        )
    return None


def split_multi(value) -> list[str]:
    """A column that may hold one value, a comma list or a JSON array."""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value if v]
    text = str(value).strip()
    if text.startswith("["):
        try:
            return [str(v) for v in json.loads(text) if v]
        except ValueError:
            pass
    return [p.strip() for p in text.replace(";", ",").split(",") if p.strip()]


def open_readonly(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def table_names(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")}


def columns_of(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


class EntityIndex:
    """Lookup of OpenClaw entities by domain and name. Empty when no ie.db is configured."""

    def __init__(self, path: Path | None, overrides: dict | None = None):
        self.path = Path(path) if path else None
        self.overrides = overrides or {}
        self._loaded = False
        self.by_domain: dict[str, int] = {}
        self.by_name: dict[str, list[int]] = {}
        self.names: dict[int, str] = {}
        self.kinds: dict[int, str] = {}
        self.engagement: dict[str, dict] = {}

    @property
    def available(self) -> bool:
        return bool(self.path and self.path.exists())

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if not self.available:
            return
        conn = open_readonly(self.path)
        try:
            tables = table_names(conn)
            if "entities" in tables:
                self._load_entities(conn)
            if "engagement_orgs" in tables:
                self._load_engagement(conn)
        finally:
            conn.close()

    def _load_entities(self, conn: sqlite3.Connection) -> None:
        ov = self.overrides.get("entities", {})
        cols = columns_of(conn, "entities")
        id_col = pick(cols, "id", "entity_id", override=ov.get("id"), required=True, table="entities")
        name_col = pick(cols, "name", "entity_name", "company_name", "display_name", "title",
                        override=ov.get("name"), required=True, table="entities")
        kind_col = pick(cols, "type", "entity_type", "kind", "category", override=ov.get("type"))
        domain_cols = [c for c in cols if c.lower() in
                       ("domain", "domains", "website", "url", "primary_domain", "web", "homepage")]
        if ov.get("domains"):
            domain_cols = [ov["domains"]]
        select = ", ".join(dict.fromkeys([id_col, name_col, *( [kind_col] if kind_col else []), *domain_cols]))
        for row in conn.execute(f"SELECT {select} FROM entities"):
            eid = row[id_col]
            name = row[name_col]
            if name:
                self.names[eid] = name
                self.by_name.setdefault(org_name_key(name), []).append(eid)
            if kind_col and row[kind_col]:
                self.kinds[eid] = str(row[kind_col])
            for col in domain_cols:
                for value in split_multi(row[col]):
                    domain = normalize_domain(value)
                    if domain:
                        self.by_domain.setdefault(domain, eid)

    def _load_engagement(self, conn: sqlite3.Connection) -> None:
        ov = self.overrides.get("engagement_orgs", {})
        cols = columns_of(conn, "engagement_orgs")
        domain_col = pick(cols, "domain", "email_domain", override=ov.get("domain"),
                          required=True, table="engagement_orgs")
        type_col = pick(cols, "suggested_type", "org_type", "type", "kind", "category",
                        override=ov.get("suggested_type"))
        entity_col = pick(cols, "entity_id", override=ov.get("entity_id"))
        name_col = pick(cols, "name", "org_name", "display_name", "label", override=ov.get("name"))
        for row in conn.execute("SELECT * FROM engagement_orgs"):
            domain = normalize_domain(row[domain_col])
            if not domain:
                continue
            info = {
                "suggested_type": row[type_col] if type_col else None,
                "entity_id": row[entity_col] if entity_col else None,
                "name": row[name_col] if name_col else None,
            }
            self.engagement[domain] = info
            if info["entity_id"]:
                self.by_domain.setdefault(domain, info["entity_id"])

    # -- lookups -------------------------------------------------------------------------
    def match(self, name: str | None = None, domains: list[str] | tuple = ()) -> int | None:
        self._load()
        for d in domains or ():
            d = normalize_domain(d)
            if d and d in self.by_domain:
                return self.by_domain[d]
        if name:
            ids = self.by_name.get(org_name_key(name), [])
            if len(ids) == 1:
                return ids[0]
        return None

    def engagement_info(self, domain: str | None) -> dict | None:
        self._load()
        return self.engagement.get(domain or "")

    def entity_name(self, entity_id: int | None) -> str | None:
        self._load()
        return self.names.get(entity_id) if entity_id is not None else None

    def entity_kind(self, entity_id: int | None) -> str | None:
        self._load()
        return self.kinds.get(entity_id) if entity_id is not None else None
