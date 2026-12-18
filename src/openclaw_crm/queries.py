"""Reads: org and person views, search, due-for-touch, pipeline and snapshots. All return plain JSON-ready dicts.

Derived values are computed here and never stored: last touch per org and per person,
days since last touch, whether a relationship is due (days since last touch over its
cadence), and touch counts by quarter.

Every read takes an optional ``access`` (see access.py). Rows in data zones the caller may not
see are left out in SQL, so counts and lists agree; the tools also pass results through
``access.redact`` as a second net for nested references.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import date

from . import identity as ident
from . import timeutil
from .access import Access
from .core import PERSON_REL_TYPES, REL_TYPE_ORDER, canonical_org, canonical_person, find_org_by_domain, \
    find_orgs_by_name, find_person_by_email
from .db import Conflict, NotFound, row_to_dict

# Seed touches from the dashboard import date a last touch but are not real interactions.
NON_COUNTING_SOURCES = ("dashboard",)


def _as_of(as_of) -> date:
    return timeutil.parse_date(as_of) if as_of else timeutil.today()


def _touch_date(ts: int | None) -> str | None:
    return timeutil.local_date_of_ts(ts).isoformat() if ts is not None else None


# --- data zones ------------------------------------------------------------------------------------

def zone_sql(alias: str, access: Access | None) -> tuple[str, list]:
    """A SQL condition keeping only rows of ``alias`` the caller may see."""
    if access is None or access.unrestricted:
        return "1", []
    conds, params = [], []
    plain = sorted(access.zones - {"client"})
    if plain:
        conds.append(f"{alias}.zone IN ({','.join('?' for _ in plain)})")
        params += plain
    if "client" in access.zones:
        if access.clients is None:
            conds.append(f"{alias}.zone = 'client'")
        elif access.clients:
            ids = sorted(access.clients)
            conds.append(f"({alias}.zone = 'client' AND {alias}.zone_org_id IN ({','.join('?' for _ in ids)}))")
            params += ids
    return ("(" + " OR ".join(conds) + ")") if conds else "0", params


def _sees(access: Access | None, row) -> bool:
    return access is None or access.sees_row(row)


def _zone_keys(out: dict, row) -> dict:
    """Zone keys on a record, only when it is not in the owner's own zone."""
    if row["zone"] and row["zone"] != "yours":
        out["zone"] = row["zone"]
        if row["zone_org_id"] is not None:
            out["zone_org_id"] = row["zone_org_id"]
    return out


def conflict_sql(alias: str, as_of: date) -> str:
    """True for an org with a manual conflict flag or an open entry in the conflicts register."""
    return (f"({alias}.conflict_flag OR EXISTS (SELECT 1 FROM crm_conflicts c WHERE c.org_id = {alias}.id "
            f"AND (c.until IS NULL OR c.until >= '{as_of.isoformat()}')))")


# --- references ------------------------------------------------------------------------------------

def org_domains(conn, oid: int) -> list[str]:
    return [r["domain"] for r in conn.execute("SELECT domain FROM crm_org_domains WHERE org_id = ? ORDER BY id", (oid,))]


def active_conflicts(conn, oid: int, as_of=None, *, blocking: tuple[str, ...] | None = None) -> list[dict]:
    """Open entries of the conflicts register for an org."""
    as_of = _as_of(as_of)
    out = []
    for r in conn.execute("SELECT * FROM crm_conflicts WHERE org_id = ? AND (until IS NULL OR until >= ?) ORDER BY id",
                          (oid, as_of.isoformat())):
        if blocking and r["blocks"] not in blocking:
            continue
        against = conn.execute("SELECT id, name FROM crm_orgs WHERE id = ?", (r["against_org_id"],)).fetchone() \
            if r["against_org_id"] else None
        out.append({"id": r["id"], "kind": r["kind"], "blocks": r["blocks"], "until": r["until"], "note": r["note"],
                    "against": {"id": against["id"], "name": against["name"]} if against else None})
    return out


def org_ref(conn, oid: int | None) -> dict | None:
    if oid is None:
        return None
    row = conn.execute("SELECT id, name, kind, conflict_flag, conflict_note, zone, zone_org_id FROM crm_orgs "
                       "WHERE id = ?", (oid,)).fetchone()
    if row is None:
        return None
    conflicts = active_conflicts(conn, oid)
    out = {"id": row["id"], "name": row["name"], "kind": row["kind"],
           "conflict_flag": bool(row["conflict_flag"]) or bool(conflicts)}
    if row["conflict_flag"] and row["conflict_note"]:
        out["conflict_note"] = row["conflict_note"]
    if conflicts:
        out["conflicts"] = [c["kind"] + (f" ({c['against']['name']})" if c["against"] else "") for c in conflicts]
    return _zone_keys(out, row)


def person_ref(conn, pid: int | None) -> dict | None:
    if pid is None:
        return None
    row = conn.execute("SELECT id, full_name, do_not_contact, zone, zone_org_id FROM crm_people WHERE id = ?",
                       (pid,)).fetchone()
    if row is None:
        return None
    out = {"id": row["id"], "name": row["full_name"]}
    if row["do_not_contact"]:
        out["do_not_contact"] = True
    return _zone_keys(out, row)


def work_email(conn, pid: int) -> str | None:
    row = conn.execute("SELECT email FROM crm_person_emails WHERE person_id = ? AND kind = 'work' ORDER BY id LIMIT 1",
                       (pid,)).fetchone()
    return row["email"] if row else None


def person_emails(conn, pid: int, *, include_personal: bool = True) -> list[dict]:
    rows = conn.execute("SELECT email, kind FROM crm_person_emails WHERE person_id = ? "
                        "ORDER BY kind = 'work' DESC, id", (pid,)).fetchall()
    return [{"email": r["email"], "kind": r["kind"]} for r in rows if include_personal or r["kind"] == "work"]


def primary_org_id(conn, pid: int) -> int | None:
    row = conn.execute("SELECT org_id FROM crm_affiliations WHERE person_id = ? AND end_date IS NULL "
                       "ORDER BY is_primary DESC, id LIMIT 1", (pid,)).fetchone()
    return row["org_id"] if row else None


def last_touch_by_org(conn, access: Access | None = None) -> dict[int, dict]:
    zw, zp = zone_sql("t", access)
    rows = conn.execute(f"SELECT org_id, MAX(at_ts) AS at_ts, at, channel, direction, subject, person_id, source "
                        f"FROM crm_touches t WHERE org_id IS NOT NULL AND {zw} GROUP BY org_id", zp).fetchall()
    return {r["org_id"]: dict(r) for r in rows}


def last_touch_by_person(conn, access: Access | None = None) -> dict[int, dict]:
    zw, zp = zone_sql("t", access)
    rows = conn.execute(f"SELECT person_id, MAX(at_ts) AS at_ts, at, channel, direction, subject, source "
                        f"FROM crm_touches t WHERE person_id IS NOT NULL AND {zw} GROUP BY person_id", zp).fetchall()
    return {r["person_id"]: dict(r) for r in rows}


def _last_touch_view(conn, lt: dict | None) -> dict | None:
    if not lt:
        return None
    out = {"date": _touch_date(lt["at_ts"]), "at": lt["at"], "channel": lt["channel"],
           "direction": lt.get("direction"), "subject": lt["subject"], "source": lt["source"]}
    if lt.get("person_id"):
        out["person"] = person_ref(conn, lt["person_id"])
    return out


def touch_ref(conn, tid: int | None) -> dict | None:
    if tid is None:
        return None
    r = conn.execute("SELECT * FROM crm_touches WHERE id = ?", (tid,)).fetchone()
    if r is None:
        return None
    out = {"id": r["id"], "date": _touch_date(r["at_ts"]), "at": r["at"], "channel": r["channel"],
           "direction": r["direction"], "subject": r["subject"], "person": person_ref(conn, r["person_id"])}
    return _zone_keys(out, r)


def _touches(conn, where: str, params: tuple, limit: int, *, group_events: bool,
             access: Access | None = None) -> list[dict]:
    zw, zp = zone_sql("t", access)
    sql = f"SELECT * FROM crm_touches t WHERE {where} AND {zw} ORDER BY at_ts DESC, id DESC"
    out, seen = [], {}
    for r in conn.execute(sql, (*params, *zp)):
        if group_events and r["event_key"] in seen:
            person = person_ref(conn, r["person_id"])
            if person and person not in seen[r["event_key"]]["people"]:
                seen[r["event_key"]]["people"].append(person)
            continue
        if len(out) >= limit:
            if group_events:
                continue
            break
        item = {"id": r["id"], "at": r["at"], "channel": r["channel"], "direction": r["direction"],
                "subject": r["subject"], "source": r["source"], "source_ref": r["source_ref"]}
        if group_events:
            item["people"] = [p for p in [person_ref(conn, r["person_id"])] if p]
            seen[r["event_key"]] = item
        else:
            item["org"] = org_ref(conn, r["org_id"]) if r["org_id"] else None
        extra = [s["source"] for s in conn.execute(
            "SELECT DISTINCT source FROM crm_sources WHERE record_type = 'touch' AND record_id = ? AND source != ?",
            (r["id"], r["source"]))]
        if extra:
            item["also_from"] = extra
        out.append(_zone_keys(item, r))
    return out


def touch_counts_by_quarter(conn, *, org_id: int | None = None, person_id: int | None = None,
                            quarters: int = 4, as_of=None, access: Access | None = None) -> dict[str, int]:
    as_of = _as_of(as_of)
    labels = []
    y, q = as_of.year, (as_of.month - 1) // 3 + 1
    for _ in range(quarters):
        labels.append(f"{y}-Q{q}")
        q -= 1
        if q == 0:
            y, q = y - 1, 4
    marks = ",".join("?" for _ in NON_COUNTING_SOURCES)
    zw, zp = zone_sql("t", access)
    col, val = ("org_id", org_id) if org_id is not None else ("person_id", person_id)
    rows = conn.execute(f"SELECT event_key, MIN(at_ts) AS ts FROM crm_touches t WHERE {col} = ? "
                        f"AND source NOT IN ({marks}) AND {zw} GROUP BY event_key", (val, *NON_COUNTING_SOURCES, *zp))
    counts = {label: 0 for label in labels}
    for r in rows:
        label = timeutil.quarter_label(r["ts"])
        if label in counts:
            counts[label] += 1
    return counts


def _sources_summary(conn, record_type: str, rid: int) -> list[dict]:
    rows = conn.execute("SELECT source, MIN(first_seen) AS first_seen, MAX(last_seen) AS last_seen, COUNT(*) AS n "
                        "FROM crm_sources WHERE record_type = ? AND record_id = ? GROUP BY source ORDER BY first_seen",
                        (record_type, rid)).fetchall()
    return [dict(r) for r in rows]


def stage_history(conn, record_type: str, rid: int, limit: int = 10) -> list[dict]:
    rows = conn.execute("SELECT from_stage, to_stage, at, by, cause_touch_id FROM crm_stage_history "
                        "WHERE record_type = ? AND record_id = ? ORDER BY id DESC LIMIT ?",
                        (record_type, rid, limit)).fetchall()
    return [dict(r) for r in rows]


def _relationship_view(conn, rel: dict | None, lt: dict | None, as_of: date) -> dict | None:
    if not rel:
        return None
    days = timeutil.days_since(lt["at_ts"], as_of) if lt else None
    cadence = rel["cadence_days"]
    out = {
        "id": rel["id"], "type": rel["type"], "tier": rel["tier"], "stage": rel["stage"], "cadence_days": cadence,
        "audience": rel["audience"], "next_step": rel["next_step"], "next_step_due": rel["next_step_due"],
        "notes": rel["notes"], "days_since_last_touch": days,
        "due": bool(cadence) and (days is None or days > cadence),
    }
    if rel["org_id"] is not None:
        out["owner"] = org_ref(conn, rel["owner_org_id"])
        out["qb_customer_ids"] = rel["qb_customer_ids"]
    if rel["referred_by_person_id"] is not None:
        out["referred_by"] = person_ref(conn, rel["referred_by_person_id"])
    if cadence and days is not None:
        out["overdue_by_days"] = max(0, days - cadence)
    out["stage_history"] = stage_history(conn, "relationship", rel["id"], 5)
    return out


def opportunity_view(conn, r) -> dict:
    out = {"id": r["id"], "org": org_ref(conn, r["org_id"]), "person": person_ref(conn, r["person_id"]),
           "offer": r["offer"], "stage": r["stage"], "value": r["value"], "source": r["source"],
           "origin_touch": touch_ref(conn, r["origin_touch_id"]), "opened": r["opened"], "closed": r["closed"],
           "notes": r["notes"], "stage_history": stage_history(conn, "opportunity", r["id"], 5)}
    return _zone_keys(out, r)


def _opportunities(conn, where: str, params: tuple, access: Access | None) -> list[dict]:
    zw, zp = zone_sql("x", access)
    rows = conn.execute(f"SELECT * FROM crm_opportunities x WHERE {where} AND {zw} "
                        f"ORDER BY x.closed IS NOT NULL, x.opened DESC, x.id DESC", (*params, *zp)).fetchall()
    return [opportunity_view(conn, r) for r in rows]


def outbound_view(conn, r) -> dict:
    return {"id": r["id"], "person": person_ref(conn, r["person_id"]), "org": org_ref(conn, r["org_id"]),
            "format": r["format"], "trigger": r["trigger"], "agent": r["agent"], "status": r["status"],
            "edited": bool(r["edited"]),
            "subject": r["subject"], "prepared_at": r["prepared_at"], "sent_at": r["sent_at"],
            "sent_touch": touch_ref(conn, r["sent_touch_id"]), "reply_touch": touch_ref(conn, r["reply_touch_id"])}


# --- org and person views ------------------------------------------------------------------------

def resolve_org_id(conn, *, org_id=None, name: str | None = None, domain: str | None = None) -> int:
    if org_id is not None:
        return canonical_org(conn, org_id)
    if domain:
        oid = find_org_by_domain(conn, ident.normalize_domain(domain) or domain)
        if oid:
            return oid
    if name:
        ids = find_orgs_by_name(conn, name)
        if len(ids) == 1:
            return ids[0]
        if len(ids) > 1:
            raise Conflict(f"several orgs are named {name!r}: {[org_ref(conn, i) for i in ids]}; pass org_id")
        like = conn.execute("SELECT id FROM crm_orgs WHERE merged_into_id IS NULL AND (name LIKE ? OR aliases LIKE ?) "
                            "LIMIT 6", (f"%{name}%", f"%{name}%")).fetchall()
        if len(like) == 1:
            return like[0]["id"]
        if like:
            raise Conflict(f"{name!r} matches several orgs: {[org_ref(conn, r['id']) for r in like]}; pass org_id")
    raise NotFound(f"no org matches {org_id or domain or name!r}")


def _visible_or_missing(conn, table: str, rid: int, access: Access | None, what: str):
    row = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (rid,)).fetchone()
    if row is None or not _sees(access, row):
        raise NotFound(f"no {what} matches {rid}")
    return row


def get_org(conn: sqlite3.Connection, *, org_id=None, name: str | None = None, domain: str | None = None,
            touches: int = 10, as_of=None, entities=None, access: Access | None = None) -> dict:
    oid = resolve_org_id(conn, org_id=org_id, name=name, domain=domain)
    as_of = _as_of(as_of)
    org = row_to_dict(_visible_or_missing(conn, "crm_orgs", oid, access, "org"))
    rel = row_to_dict(conn.execute("SELECT * FROM crm_relationships WHERE org_id = ?", (oid,)).fetchone())
    lt = last_touch_by_org(conn, access).get(oid)
    person_last = last_touch_by_person(conn, access)

    people, former = [], []
    for a in conn.execute("SELECT * FROM crm_affiliations WHERE org_id = ? ORDER BY is_primary DESC, id", (oid,)):
        p = conn.execute("SELECT * FROM crm_people WHERE id = ?", (a["person_id"],)).fetchone()
        if p is None or p["merged_into_id"] is not None or not _sees(access, p):
            continue
        plt = person_last.get(p["id"])
        item = {"id": p["id"], "name": p["full_name"], "title": p["title"], "role": a["role"] or None,
                "email": work_email(conn, p["id"]), "last_touch": _touch_date(plt["at_ts"]) if plt else None}
        if p["do_not_contact"]:
            item["do_not_contact"] = True
        if a["end_date"]:
            item["end_date"] = a["end_date"]
            former.append(item)
        else:
            people.append(item)
    people.sort(key=lambda i: i["last_touch"] or "", reverse=True)

    zw, zp = zone_sql("o", access)
    portfolio = [{"org": org_ref(conn, r["org_id"]), "type": r["type"]} for r in conn.execute(
        f"SELECT r.org_id, r.type FROM crm_relationships r JOIN crm_orgs o ON o.id = r.org_id "
        f"WHERE r.owner_org_id = ? AND o.merged_into_id IS NULL AND {zw}", (oid, *zp))]
    links = []
    for r in conn.execute("SELECT * FROM crm_org_links WHERE from_org_id = ? OR to_org_id = ? ORDER BY id", (oid, oid)):
        out_dir = r["from_org_id"] == oid
        links.append({"direction": "out" if out_dir else "in", "kind": r["kind"], "label": r["label"],
                      "org": org_ref(conn, r["to_org_id"] if out_dir else r["from_org_id"]),
                      "start_date": r["start_date"], "end_date": r["end_date"]})

    view = {k: org[k] for k in ("id", "name", "kind", "suggested_kind", "website", "segment", "hq", "aliases",
                                "tags", "billing_emails", "entity_id", "notes", "created_at", "updated_at")}
    view["domains"] = org_domains(conn, oid)
    conflicts = active_conflicts(conn, oid, as_of)
    view["conflict_flag"] = bool(org["conflict_flag"]) or bool(conflicts)
    view["conflict_note"] = org["conflict_note"]
    _zone_keys(view, org)
    if entities is not None and org["entity_id"] is not None:
        view["entity_name"] = entities.entity_name(org["entity_id"])
    return {
        "org": view,
        "relationship": _relationship_view(conn, rel, lt, as_of),
        "conflicts": conflicts,
        "conflicts_against_it": [{"org": org_ref(conn, r["org_id"]), "kind": r["kind"], "until": r["until"]}
                                 for r in conn.execute(
                                     "SELECT org_id, kind, until FROM crm_conflicts WHERE against_org_id = ? "
                                     "AND (until IS NULL OR until >= ?)", (oid, as_of.isoformat()))],
        "opportunities": _opportunities(conn, "x.org_id = ?", (oid,), access),
        "last_touch": _last_touch_view(conn, lt),
        "days_since_last_touch": timeutil.days_since(lt["at_ts"], as_of) if lt else None,
        "touch_counts_by_quarter": touch_counts_by_quarter(conn, org_id=oid, as_of=as_of, access=access),
        "people": people,
        "former_people": former,
        "recent_touches": _touches(conn, "org_id = ?", (oid,), touches, group_events=True, access=access),
        "portfolio": portfolio,
        "links": links,
        "merged_from": [r["id"] for r in conn.execute("SELECT id FROM crm_orgs WHERE merged_into_id = ?", (oid,))],
        "sources": _sources_summary(conn, "org", oid),
    }


def resolve_person_id(conn, *, person_id=None, email: str | None = None, name: str | None = None) -> int:
    if person_id is not None:
        return canonical_person(conn, person_id)
    if email:
        pid = find_person_by_email(conn, email)
        if pid:
            return pid
        raise NotFound(f"no person has the email {email}")
    if name:
        rows = conn.execute("SELECT id, full_name FROM crm_people WHERE merged_into_id IS NULL AND full_name LIKE ? "
                            "LIMIT 6", (f"%{name}%",)).fetchall()
        if len(rows) == 1:
            return rows[0]["id"]
        if rows:
            raise Conflict(f"{name!r} matches several people: {[dict(r) for r in rows]}; pass person_id")
    raise NotFound(f"no person matches {person_id or email or name!r}")


def get_person(conn: sqlite3.Connection, *, person_id=None, email: str | None = None, name: str | None = None,
               touches: int = 10, as_of=None, access: Access | None = None) -> dict:
    pid = resolve_person_id(conn, person_id=person_id, email=email, name=name)
    as_of = _as_of(as_of)
    p = row_to_dict(_visible_or_missing(conn, "crm_people", pid, access, "person"))
    lt = last_touch_by_person(conn, access).get(pid)
    rel = row_to_dict(conn.execute("SELECT * FROM crm_relationships WHERE person_id = ?", (pid,)).fetchone())
    affiliations = []
    for a in conn.execute("SELECT * FROM crm_affiliations WHERE person_id = ? ORDER BY end_date IS NOT NULL, "
                          "is_primary DESC, id", (pid,)):
        affiliations.append({"org": org_ref(conn, a["org_id"]), "role": a["role"] or None,
                             "is_primary": bool(a["is_primary"]), "start_date": a["start_date"],
                             "end_date": a["end_date"]})
    reviews = [dict(r) for r in conn.execute(
        "SELECT id, a_id, b_id, reason FROM crm_review_queue WHERE record_type = 'person' AND status = 'open' "
        "AND (a_id = ? OR b_id = ?)", (pid, pid))]
    referred = []
    for r in conn.execute("SELECT org_id, person_id, type FROM crm_relationships WHERE referred_by_person_id = ?",
                          (pid,)):
        referred.append({"type": r["type"], "org": org_ref(conn, r["org_id"]) if r["org_id"] else None,
                         "person": person_ref(conn, r["person_id"]) if r["person_id"] else None})
    person = {
        "id": p["id"], "name": p["full_name"], "name_source": p["name_source"], "title": p["title"],
        "linkedin": p["linkedin"], "notes": p["notes"], "tags": p["tags"],
        "do_not_contact": bool(p["do_not_contact"]),
        "emails": person_emails(conn, pid),
        "phones": [r["phone"] for r in conn.execute(
            "SELECT phone FROM crm_person_phones WHERE person_id = ? ORDER BY id", (pid,))],
        "created_at": p["created_at"], "updated_at": p["updated_at"],
    }
    return {
        "person": _zone_keys(person, p),
        "relationship": _relationship_view(conn, rel, lt, as_of),
        "affiliations": affiliations,
        "last_touch": _last_touch_view(conn, lt),
        "days_since_last_touch": timeutil.days_since(lt["at_ts"], as_of) if lt else None,
        "touch_counts_by_quarter": touch_counts_by_quarter(conn, person_id=pid, as_of=as_of, access=access),
        "recent_touches": _touches(conn, "person_id = ?", (pid,), touches, group_events=False, access=access),
        "opportunities": _opportunities(conn, "x.person_id = ?", (pid,), access),
        "recent_notes": [outbound_view(conn, r) for r in conn.execute(
            "SELECT * FROM crm_outbound WHERE person_id = ? ORDER BY prepared_at DESC, id DESC LIMIT 5", (pid,))],
        "referred": referred,
        "open_reviews": reviews,
        "merged_from": [r["id"] for r in conn.execute("SELECT id FROM crm_people WHERE merged_into_id = ?", (pid,))],
        "sources": _sources_summary(conn, "person", pid),
    }


# --- search ---------------------------------------------------------------------------------------

def search(conn: sqlite3.Connection, *, query: str | None = None, record_type: str = "any",
           kind: str | None = None, rel_type: str | None = None, tier: str | None = None,
           stage: str | None = None, tag: str | None = None, domain: str | None = None,
           email: str | None = None, conflict: bool | None = None, limit: int = 25,
           access: Access | None = None) -> dict:
    limit = max(1, min(int(limit or 25), 200))
    today = timeutil.today()
    org_last = last_touch_by_org(conn, access)
    person_last = last_touch_by_person(conn, access)
    results: list[dict] = []
    org_filters = any(v is not None for v in (kind, rel_type, tier, stage, conflict))
    tier_value = ("Pass" if tier.lower() == "pass" else tier.upper()) if tier else None

    if record_type in ("any", "org") and not email and rel_type not in PERSON_REL_TYPES:
        zw, zp = zone_sql("o", access)
        where, params = ["o.merged_into_id IS NULL", zw], list(zp)
        if query:
            q = f"%{query.strip()}%"
            where.append("(o.name LIKE ? OR o.aliases LIKE ? OR o.segment LIKE ? OR EXISTS "
                         "(SELECT 1 FROM crm_org_domains d WHERE d.org_id = o.id AND d.domain LIKE ?))")
            params += [q, q, q, q]
        if domain:
            where.append("EXISTS (SELECT 1 FROM crm_org_domains d WHERE d.org_id = o.id AND d.domain = ?)")
            params.append(ident.normalize_domain(domain) or domain.lower())
        for col, val in (("o.kind", kind), ("r.type", rel_type), ("r.tier", tier_value), ("r.stage", stage)):
            if val:
                where.append(f"{col} = ?")
                params.append(val)
        if tag:
            where.append("o.tags LIKE ?")
            params.append(f'%"{tag}"%')
        if conflict is not None:
            where.append(f"{conflict_sql('o', today)} = ?")
            params.append(int(bool(conflict)))
        sql = (f"SELECT o.*, r.type AS rel_type, r.tier, r.stage FROM crm_orgs o "
               f"LEFT JOIN crm_relationships r ON r.org_id = o.id WHERE {' AND '.join(where)} "
               f"ORDER BY o.name COLLATE NOCASE LIMIT ?")
        for r in conn.execute(sql, (*params, limit)):
            lt = org_last.get(r["id"])
            ref = org_ref(conn, r["id"])
            item = {"type": "org", "id": r["id"], "name": r["name"], "kind": r["kind"],
                    "domains": org_domains(conn, r["id"]), "conflict_flag": ref["conflict_flag"],
                    "relationship": {"type": r["rel_type"], "tier": r["tier"], "stage": r["stage"]}
                    if r["rel_type"] else None,
                    "last_touch": _touch_date(lt["at_ts"]) if lt else None}
            for key in ("conflict_note", "conflicts"):
                if key in ref:
                    item[key] = ref[key]
            results.append(_zone_keys(item, r))

    if record_type in ("any", "person") and not (org_filters and record_type == "any" and not query
                                                 and rel_type not in PERSON_REL_TYPES):
        zw, zp = zone_sql("p", access)
        where, params = ["p.merged_into_id IS NULL", zw], list(zp)
        if query:
            q = f"%{query.strip()}%"
            where.append("(p.full_name LIKE ? OR p.title LIKE ? OR EXISTS (SELECT 1 FROM crm_person_emails e "
                         "WHERE e.person_id = p.id AND e.email LIKE ?))")
            params += [q, q, q]
        if email:
            where.append("EXISTS (SELECT 1 FROM crm_person_emails e WHERE e.person_id = p.id AND e.email = ?)")
            params.append(ident.normalize_email(email) or email.lower())
        if domain:
            where.append("EXISTS (SELECT 1 FROM crm_person_emails e WHERE e.person_id = p.id AND e.email LIKE ?)")
            params.append(f"%@{ident.normalize_domain(domain) or domain.lower()}")
        if tag:
            where.append("p.tags LIKE ?")
            params.append(f'%"{tag}"%')
        if org_filters:
            # A person matches through their own relationship or through a current affiliation's org.
            own, own_params = ["r.person_id = p.id"], []
            sub, sub_params = ["a.person_id = p.id", "a.end_date IS NULL"], []
            for col, val in (("type", rel_type), ("stage", stage), ("tier", tier_value)):
                if val:
                    own.append(f"r.{col} = ?")
                    own_params.append(val)
                    sub.append(f"r.{col} = ?")
                    sub_params.append(val)
            if kind:
                sub.append("o.kind = ?")
                sub_params.append(kind)
            if conflict is not None:
                sub.append(f"{conflict_sql('o', today)} = ?")
                sub_params.append(int(bool(conflict)))
            alternatives = ["EXISTS (SELECT 1 FROM crm_affiliations a JOIN crm_orgs o ON o.id = a.org_id "
                            "LEFT JOIN crm_relationships r ON r.org_id = o.id WHERE " + " AND ".join(sub) + ")"]
            alt_params = list(sub_params)
            if not kind and conflict is None:
                alternatives.insert(0, "EXISTS (SELECT 1 FROM crm_relationships r WHERE " + " AND ".join(own) + ")")
                alt_params = own_params + alt_params
            where.append("(" + " OR ".join(alternatives) + ")")
            params += alt_params
        sql = (f"SELECT p.* FROM crm_people p WHERE {' AND '.join(where)} "
               f"ORDER BY p.full_name COLLATE NOCASE LIMIT ?")
        for r in conn.execute(sql, (*params, limit)):
            lt = person_last.get(r["id"])
            oid = primary_org_id(conn, r["id"])
            emails = person_emails(conn, r["id"])
            rel = conn.execute("SELECT type, tier, stage FROM crm_relationships WHERE person_id = ?",
                               (r["id"],)).fetchone()
            item = {"type": "person", "id": r["id"], "name": r["full_name"], "title": r["title"],
                    "email": emails[0]["email"] if emails else None,
                    "org": org_ref(conn, oid) if oid else None,
                    "relationship": dict(rel) if rel else None,
                    "last_touch": _touch_date(lt["at_ts"]) if lt else None}
            if r["do_not_contact"]:
                item["do_not_contact"] = True
            results.append(_zone_keys(item, r))
    return {"count": len(results), "results": results[: limit * 2]}


# --- due and pipeline -----------------------------------------------------------------------------

def _org_people(conn, oid: int, person_last: dict, n: int, access: Access | None = None) -> list[dict]:
    """Up to n current people at an org, most recently touched first. Work emails only; no phones."""
    zw, zp = zone_sql("p", access)
    out = []
    for r in conn.execute(f"SELECT p.id, p.full_name, p.title, p.do_not_contact FROM crm_affiliations a "
                          f"JOIN crm_people p ON p.id = a.person_id WHERE a.org_id = ? AND a.end_date IS NULL "
                          f"AND p.merged_into_id IS NULL AND {zw}", (oid, *zp)):
        if r["do_not_contact"]:
            continue
        lt = person_last.get(r["id"])
        out.append({"id": r["id"], "name": r["full_name"], "title": r["title"], "email": work_email(conn, r["id"]),
                    "last_touch": _touch_date(lt["at_ts"]) if lt else None})
    out.sort(key=lambda i: i["last_touch"] or "", reverse=True)
    return out[:n]


def _org_relationship_rows(conn, access: Access | None, extra_where: str = "1", params: tuple = ()) -> list:
    zw, zp = zone_sql("o", access)
    return conn.execute(f"SELECT r.*, o.name, o.kind, o.conflict_flag, o.conflict_note, o.notes AS org_notes "
                        f"FROM crm_relationships r JOIN crm_orgs o ON o.id = r.org_id "
                        f"WHERE o.merged_into_id IS NULL AND {zw} AND {extra_where} ORDER BY o.name COLLATE NOCASE",
                        (*zp, *params)).fetchall()


def _person_relationship_rows(conn, access: Access | None, extra_where: str = "1", params: tuple = ()) -> list:
    zw, zp = zone_sql("p", access)
    return conn.execute(f"SELECT r.*, p.full_name, p.title, p.do_not_contact FROM crm_relationships r "
                        f"JOIN crm_people p ON p.id = r.person_id WHERE p.merged_into_id IS NULL AND {zw} "
                        f"AND {extra_where} ORDER BY p.full_name COLLATE NOCASE", (*zp, *params)).fetchall()


def due_state(days: int | None, cadence: int | None) -> tuple[bool, int | None]:
    """Whether a relationship is due (past its cadence, or never touched) and by how many days."""
    is_due = bool(cadence) and (days is None or days > cadence)
    return is_due, (days - cadence if is_due and days is not None else None)


def due(conn: sqlite3.Connection, *, as_of=None, types: list[str] | None = None, people_per_org: int = 3,
        include_upcoming_days: int = 7, access: Access | None = None) -> dict:
    """Orgs and people past their cadence, grouped by relationship type with sponsors first, plus next steps due.

    Due means days since the last touch exceed cadence_days, or no touch at all. Output carries
    work emails only and no phones, so it is safe to snapshot to the dashboard. People marked
    do_not_contact are left out.
    """
    as_of = _as_of(as_of)
    org_last = last_touch_by_org(conn, access)
    person_last = last_touch_by_person(conn, access)
    groups: dict[str, dict[str, list]] = {t: {"orgs": [], "people": []} for t in REL_TYPE_ORDER}
    next_steps, upcoming = [], []
    horizon = timeutil.add_days(as_of, include_upcoming_days).isoformat()

    def place(base: dict, kind: str, days, cadence, extra) -> None:
        if base["next_step_due"]:
            if base["next_step_due"] <= as_of.isoformat():
                next_steps.append(base)
            elif base["next_step_due"] <= horizon:
                upcoming.append(base)
        is_due, overdue = due_state(days, cadence)
        if is_due:
            item = dict(base)
            item["overdue_by_days"] = overdue
            item.update(extra())
            groups.setdefault(base["type"], {"orgs": [], "people": []})[kind].append(item)

    for r in _org_relationship_rows(conn, access):
        if types and r["type"] not in types:
            continue
        lt = org_last.get(r["org_id"])
        days = timeutil.days_since(lt["at_ts"], as_of) if lt else None
        ref = org_ref(conn, r["org_id"])
        base = {"org_id": r["org_id"], "name": r["name"], "type": r["type"], "tier": r["tier"], "stage": r["stage"],
                "cadence_days": r["cadence_days"], "last_touch": _touch_date(lt["at_ts"]) if lt else None,
                "last_touch_channel": lt["channel"] if lt else None, "days_since_last_touch": days,
                "next_step": r["next_step"], "next_step_due": r["next_step_due"],
                "conflict_flag": ref["conflict_flag"]}
        for key in ("conflict_note", "conflicts"):
            if key in ref:
                base[key] = ref[key]
        place(base, "orgs", days, r["cadence_days"],
              lambda oid=r["org_id"]: {"people": _org_people(conn, oid, person_last, people_per_org, access)})

    for r in _person_relationship_rows(conn, access):
        if (types and r["type"] not in types) or r["do_not_contact"]:
            continue
        lt = person_last.get(r["person_id"])
        days = timeutil.days_since(lt["at_ts"], as_of) if lt else None
        oid = primary_org_id(conn, r["person_id"])
        base = {"person_id": r["person_id"], "name": r["full_name"], "type": r["type"], "audience": r["audience"],
                "tier": r["tier"], "stage": r["stage"], "cadence_days": r["cadence_days"],
                "last_touch": _touch_date(lt["at_ts"]) if lt else None,
                "last_touch_channel": lt["channel"] if lt else None, "days_since_last_touch": days,
                "next_step": r["next_step"], "next_step_due": r["next_step_due"],
                "email": work_email(conn, r["person_id"]), "org": org_ref(conn, oid) if oid else None}
        place(base, "people", days, r["cadence_days"], lambda: {})

    out = []
    for t in [*REL_TYPE_ORDER, *[k for k in groups if k not in REL_TYPE_ORDER]]:
        g = groups.get(t)
        if not g or not (g["orgs"] or g["people"]):
            continue
        for items in g.values():
            items.sort(key=lambda i: (i["overdue_by_days"] is not None, -(i["overdue_by_days"] or 0), i["name"] or ""))
        out.append({"type": t, "count": len(g["orgs"]) + len(g["people"]), "orgs": g["orgs"], "people": g["people"]})
    next_steps.sort(key=lambda i: i["next_step_due"])
    upcoming.sort(key=lambda i: i["next_step_due"])
    return {"as_of": as_of.isoformat(), "total_due": sum(g["count"] for g in out), "groups": out,
            "next_steps_due": next_steps, "next_steps_upcoming": upcoming}


def relationship_rows(conn: sqlite3.Connection, *, as_of=None, access: Access | None = None) -> list[dict]:
    """Every relationship, with firms and people alike, as one flat row each, for a page or a spreadsheet.

    due and overdue_by_days follow the same rule as due(). No emails, phones or notes; people marked
    do_not_contact are left out."""
    as_of = _as_of(as_of)
    org_last = last_touch_by_org(conn, access)
    person_last = last_touch_by_person(conn, access)

    def row(key: str, record: str, name, org, r, lt, conflict: bool) -> dict:
        days = timeutil.days_since(lt["at_ts"], as_of) if lt else None
        is_due, overdue = due_state(days, r["cadence_days"])
        return {"key": key, "record": record, "name": name or "", "org": org or "", "type": r["type"],
                "tier": r["tier"] or "", "stage": r["stage"] or "",
                "status": "dormant" if r["stage"] == "dormant" else "active", "cadence_days": r["cadence_days"],
                "last_touch": _touch_date(lt["at_ts"]) if lt else "", "last_channel": lt["channel"] if lt else "",
                "days_since": days, "due": is_due, "overdue_by_days": overdue, "next_step": r["next_step"] or "",
                "next_step_due": r["next_step_due"] or "", "conflict": conflict, "as_of": as_of.isoformat()}

    out = []
    for r in _org_relationship_rows(conn, access):
        out.append(row(f"org-{r['org_id']}", "firm", r["name"], "", r, org_last.get(r["org_id"]),
                       bool(org_ref(conn, r["org_id"])["conflict_flag"])))
    for r in _person_relationship_rows(conn, access):
        if r["do_not_contact"]:
            continue
        oid = primary_org_id(conn, r["person_id"])
        org = conn.execute("SELECT name FROM crm_orgs WHERE id = ?", (oid,)).fetchone() if oid else None
        conflict = bool(oid) and bool(org_ref(conn, oid)["conflict_flag"])
        out.append(row(f"person-{r['person_id']}", "person", r["full_name"], org["name"] if org else "", r,
                       person_last.get(r["person_id"]), conflict))
    return out


def pipeline(conn: sqlite3.Connection, *, rel_type: str | None = None, as_of=None,
             access: Access | None = None) -> dict:
    """Counts by stage and tier, the orgs in each stage, person relationships by type, and opportunities."""
    as_of = _as_of(as_of)
    org_last = last_touch_by_org(conn, access)
    rows = _org_relationship_rows(conn, access, "r.type = ?" if rel_type else "1", (rel_type,) if rel_type else ())
    by_stage: dict[str, int] = {}
    by_tier: dict[str, int] = {}
    by_type: dict[str, int] = {}
    matrix: dict[str, dict[str, int]] = {}
    lists: dict[str, list] = {}
    for r in rows:
        stage = r["stage"] or "none"
        tier = r["tier"] or "none"
        by_stage[stage] = by_stage.get(stage, 0) + 1
        by_tier[tier] = by_tier.get(tier, 0) + 1
        by_type[r["type"]] = by_type.get(r["type"], 0) + 1
        matrix.setdefault(stage, {}).setdefault(tier, 0)
        matrix[stage][tier] += 1
        lt = org_last.get(r["org_id"])
        lists.setdefault(stage, []).append({
            "org_id": r["org_id"], "name": r["name"], "type": r["type"], "tier": r["tier"],
            "next_step": r["next_step"], "next_step_due": r["next_step_due"],
            "last_touch": _touch_date(lt["at_ts"]) if lt else None,
            "days_since_last_touch": timeutil.days_since(lt["at_ts"], as_of) if lt else None,
            "conflict_flag": org_ref(conn, r["org_id"])["conflict_flag"],
        })
    people_by_type: dict[str, int] = {}
    for r in _person_relationship_rows(conn, access, "r.type = ?" if rel_type else "1",
                                       (rel_type,) if rel_type else ()):
        people_by_type[r["type"]] = people_by_type.get(r["type"], 0) + 1

    zw, zp = zone_sql("x", access)
    opps = conn.execute(f"SELECT x.*, o.name AS org_name FROM crm_opportunities x JOIN crm_orgs o ON o.id = x.org_id "
                        f"WHERE {zw} ORDER BY x.opened DESC, x.id DESC", zp).fetchall()
    opp_stage: dict[str, int] = {}
    opp_offer: dict[str, int] = {}
    open_items, open_value = [], 0.0
    for o in opps:
        opp_stage[o["stage"]] = opp_stage.get(o["stage"], 0) + 1
        if o["stage"] not in ("won", "lost"):
            opp_offer[o["offer"]] = opp_offer.get(o["offer"], 0) + 1
            open_value += o["value"] or 0
            open_items.append({"id": o["id"], "org_id": o["org_id"], "org": o["org_name"], "offer": o["offer"],
                               "stage": o["stage"], "value": o["value"], "source": o["source"], "opened": o["opened"]})
    return {"as_of": as_of.isoformat(), "type": rel_type, "total": len(rows), "by_type": by_type,
            "by_stage": by_stage, "by_tier": by_tier, "stage_by_tier": matrix, "orgs_by_stage": lists,
            "people_by_type": people_by_type,
            "opportunities": {"open": len(open_items), "open_value": open_value, "by_stage": opp_stage,
                              "open_by_offer": opp_offer, "open_items": open_items}}


# --- review, history, snapshot -----------------------------------------------------------------------

def _side(conn, record_type: str, rid: int) -> dict | None:
    table = "crm_people" if record_type == "person" else "crm_orgs"
    row = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (rid,)).fetchone()
    if row is None:
        return None
    if record_type == "org":
        return _zone_keys({"id": rid, "name": row["name"], "kind": row["kind"], "domains": org_domains(conn, rid),
                           "merged_into_id": row["merged_into_id"]}, row)
    lt = conn.execute("SELECT MAX(at_ts) AS ts FROM crm_touches WHERE person_id = ?", (rid,)).fetchone()
    orgs = [{**(org_ref(conn, r["org_id"]) or {}), "end_date": r["end_date"]} for r in conn.execute(
        "SELECT org_id, end_date FROM crm_affiliations WHERE person_id = ? ORDER BY end_date IS NOT NULL, id", (rid,))]
    return _zone_keys({"id": rid, "name": row["full_name"], "title": row["title"], "emails": person_emails(conn, rid),
                       "orgs": orgs, "last_touch": _touch_date(lt["ts"]) if lt and lt["ts"] else None,
                       "merged_into_id": row["merged_into_id"]}, row)


def review_items(conn: sqlite3.Connection, *, limit: int = 20) -> dict:
    import json
    rows = conn.execute("SELECT * FROM crm_review_queue WHERE status = 'open' ORDER BY id LIMIT ?",
                        (limit,)).fetchall()
    total = conn.execute("SELECT COUNT(*) FROM crm_review_queue WHERE status = 'open'").fetchone()[0]
    items = []
    for r in rows:
        items.append({"review_id": r["id"], "record_type": r["record_type"], "reason": r["reason"],
                      "evidence": json.loads(r["evidence"] or "{}"), "created_at": r["created_at"],
                      "a": _side(conn, r["record_type"], r["a_id"]), "b": _side(conn, r["record_type"], r["b_id"])})
    return {"open": total, "items": items,
            "how_to_resolve": "crm_review_queue(action='resolve', review_id=..., resolution='same'|'moved'|"
                              "'different', caller=...)"}


def merge_history(conn: sqlite3.Connection, *, limit: int = 20) -> dict:
    rows = conn.execute("SELECT * FROM crm_merges ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return {"merges": [dict(r) for r in rows]}


def recent_batches(conn: sqlite3.Connection, *, limit: int = 20, caller: str | None = None) -> dict:
    where, params = ("WHERE caller = ?", (caller,)) if caller else ("", ())
    rows = conn.execute(
        f"SELECT root_batch AS batch_id, MIN(at) AS at, caller, tool, COUNT(*) AS changes, "
        f"COUNT(undone_at) AS undone FROM crm_changes {where} GROUP BY root_batch ORDER BY MIN(id) DESC LIMIT ?",
        (*params, limit)).fetchall()
    return {"batches": [dict(r) for r in rows]}


def _dashboard_slug(conn, record_type: str, rid: int, name: str, prefix: str = "") -> str:
    # Partner docs are keyed by their slug; relationship-log docs by 'contacts/<slug>'.
    like, unlike = (f"{prefix}%", "") if prefix else ("%", "contacts/%")
    src = conn.execute("SELECT source_ref FROM crm_sources WHERE record_type = ? AND record_id = ? "
                       "AND source = 'dashboard' AND source_ref LIKE ? AND source_ref NOT LIKE ? "
                       "AND source_ref NOT LIKE '%:%' ORDER BY id LIMIT 1",
                       (record_type, rid, like, unlike)).fetchone()
    if src:
        return src["source_ref"][len(prefix):]
    joiner = "-" if prefix else ""
    return re.sub(r"[^a-z0-9]+", joiner, (name or "").lower()).strip("-")


_LAST_WHAT = {("email", "in"): "Their email", ("email", "out"): "Your email", ("meeting", None): "Meeting",
              ("text", None): "Text", ("call", None): "Call", ("invoice", None): "Invoice"}


def _last_what(lt: dict | None) -> str:
    if not lt:
        return ""
    return (_LAST_WHAT.get((lt["channel"], lt.get("direction"))) or _LAST_WHAT.get((lt["channel"], None))
            or lt["subject"] or lt["channel"])


def dashboard_snapshot(conn: sqlite3.Connection, *, collection: str = "partners", types: list[str] | None = None,
                       as_of=None, access: Access | None = None) -> dict:
    """Documents in the shape of the dashboard's data/portfolio/partners collection (org relationships) or
    data/portfolio/contacts (the relationship log: person-level relationships). No phones; partners carry no
    personal emails, and contacts carry one only when the person has no work email."""
    as_of = _as_of(as_of)
    if collection == "contacts":
        return _contacts_snapshot(conn, types=types, as_of=as_of, access=access)
    if collection != "partners":
        raise NotFound("collection must be 'partners' or 'contacts'")
    types = types or ["sponsor", "client", "relationship"]
    org_last = last_touch_by_org(conn, access)
    person_last = last_touch_by_person(conn, access)
    rows = _org_relationship_rows(conn, access, f"r.type IN ({','.join('?' for _ in types)})", tuple(types))
    docs = []
    for r in rows:
        oid = r["org_id"]
        lt = org_last.get(oid)
        people = _org_people(conn, oid, person_last, 50, access)
        links = [row["label"] or row["name"] for row in conn.execute(
            "SELECT l.label, o.name FROM crm_org_links l LEFT JOIN crm_orgs o ON o.id = l.to_org_id "
            "WHERE l.from_org_id = ? AND l.end_date IS NULL ORDER BY l.id", (oid,))]
        links = list(dict.fromkeys(links))
        for row in conn.execute("SELECT o.name FROM crm_relationships x JOIN crm_orgs o ON o.id = x.org_id "
                                "WHERE x.owner_org_id = ? AND o.merged_into_id IS NULL", (oid,)):
            if not any(row["name"] in link for link in links):
                links.append(row["name"])
        data = {
            "name": r["name"], "type": r["type"], "tier": r["tier"], "stage": r["stage"],
            "status": "dormant" if r["stage"] == "dormant" else "active",
            "cadence": r["cadence_days"], "domains": ", ".join(org_domains(conn, oid)),
            "last": _touch_date(lt["at_ts"]) if lt else "", "lastWhat": (lt["subject"] or lt["channel"]) if lt else "",
            "next": r["next_step"] or "", "nextDue": r["next_step_due"] or "", "notes": r["notes"] or "",
            "linked": "; ".join(links), "contacts": ", ".join(p["name"] for p in people[:3] if p["name"]),
            "people": [{k: v for k, v in p.items() if k != "id" and v is not None} for p in people],
            "qbCustomerIds": r["qb_customer_ids"], "conflict": org_ref(conn, oid)["conflict_flag"],
            "asOf": as_of.isoformat(), "src": "OpenClaw CRM",
        }
        docs.append({"id": _dashboard_slug(conn, "org", oid, r["name"]), "org_id": oid, "data": data})
    return {"as_of": as_of.isoformat(), "collection": "partners", "count": len(docs), "docs": docs}


def _contacts_snapshot(conn, *, types, as_of: date, access) -> dict:
    person_last = last_touch_by_person(conn, access)
    where, params = "1", ()
    if types:
        where, params = f"r.type IN ({','.join('?' for _ in types)})", tuple(types)
    docs = []
    for r in _person_relationship_rows(conn, access, where, params):
        if r["do_not_contact"]:
            continue
        pid = r["person_id"]
        lt = person_last.get(pid)
        oid = primary_org_id(conn, pid)
        org = conn.execute("SELECT name FROM crm_orgs WHERE id = ?", (oid,)).fetchone() if oid else None
        role = conn.execute("SELECT role FROM crm_affiliations WHERE person_id = ? AND org_id = ? AND end_date IS NULL "
                            "ORDER BY is_primary DESC, id LIMIT 1", (pid, oid)).fetchone() if oid else None
        todo = conn.execute("SELECT source_ref FROM crm_sources WHERE record_type = 'relationship' AND record_id = ? "
                            "AND field = 'next_step' AND source = 'dashboard_todo' ORDER BY id DESC LIMIT 1",
                            (r["id"],)).fetchone()
        data = {
            # The log keeps a personal address when it is the only one (referrals, fellow advisors).
            "name": r["full_name"] or "", "email": next((e["email"] for e in person_emails(conn, pid)), ""),
            "domains": ",".join(org_domains(conn, oid)) if oid else "", "org": org["name"] if org else "",
            "role": (role["role"] if role else "") or r["title"] or "", "type": r["type"],
            "cadence": r["cadence_days"], "last": _touch_date(lt["at_ts"]) if lt else "", "lastWhat": _last_what(lt),
            "next": r["next_step"] or "", "followUp": r["next_step_due"] or "",
            "todo": todo["source_ref"] if todo and r["next_step"] else "", "context": r["notes"] or "",
            "status": "dormant" if r["stage"] == "dormant" else "active",
            "asOf": as_of.isoformat(), "src": "OpenClaw CRM",
        }
        docs.append({"id": _dashboard_slug(conn, "person", pid, r["full_name"], "contacts/"), "person_id": pid,
                     "data": data})
    return {"as_of": as_of.isoformat(), "collection": "contacts", "count": len(docs), "docs": docs}
