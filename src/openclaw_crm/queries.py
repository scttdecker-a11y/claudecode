"""Reads: org and person views, search, due-for-touch, pipeline and snapshots. All return plain JSON-ready dicts.

Derived values are computed here and never stored: last touch per org and per person,
days since last touch, whether a relationship is due (days since last touch over its
cadence), and touch counts by quarter.

Every read takes an optional ``access`` (see access.py). Rows in data zones the caller may not
see are left out in SQL, so counts and lists agree; the tools also pass results through
``access.redact`` as a second net for nested references.
"""

from __future__ import annotations

import json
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
    """The latest touch of each org, or its baseline's last contact when that is later (or there is no touch)."""
    zw, zp = zone_sql("t", access)
    rows = conn.execute(f"SELECT org_id, MAX(at_ts) AS at_ts, at, channel, direction, subject, person_id, source "
                        f"FROM crm_touches t WHERE org_id IS NOT NULL AND {zw} GROUP BY org_id", zp).fetchall()
    return _with_baselines({r["org_id"]: dict(r) for r in rows}, baseline_last(conn, "org", access))


def last_touch_by_person(conn, access: Access | None = None) -> dict[int, dict]:
    zw, zp = zone_sql("t", access)
    rows = conn.execute(f"SELECT person_id, MAX(at_ts) AS at_ts, at, channel, direction, subject, source "
                        f"FROM crm_touches t WHERE person_id IS NOT NULL AND {zw} GROUP BY person_id", zp).fetchall()
    return _with_baselines({r["person_id"]: dict(r) for r in rows}, baseline_last(conn, "person", access))


def baseline_last(conn, record_type: str, access: Access | None = None) -> dict[int, dict]:
    """{record_id: last contact} from baselines, the counts a source such as the network map gave up to a date.

    Read as a touch on channel 'other' at noon of that day, with no subject."""
    table = "crm_orgs" if record_type == "org" else "crm_people"
    zw, zp = zone_sql("r", access)
    out = {}
    for b in conn.execute(f"SELECT b.record_id, b.source, MAX(b.last_at) AS last_at FROM crm_baselines b "
                          f"JOIN {table} r ON r.id = b.record_id WHERE b.record_type = ? AND b.last_at IS NOT NULL "
                          f"AND {zw} GROUP BY b.record_id", (record_type, *zp)):
        at, ts = timeutil.to_store(f"{b['last_at']}T12:00:00")
        out[b["record_id"]] = {"at_ts": ts, "at": at, "channel": "other", "direction": None, "subject": None,
                               "person_id": None, "source": b["source"]}
    return out


def _with_baselines(touches: dict[int, dict], baselines: dict[int, dict]) -> dict[int, dict]:
    for rid, b in baselines.items():
        if rid not in touches or (touches[rid]["at_ts"] or 0) < b["at_ts"]:
            touches[rid] = b
    return touches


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
    put_off = is_put_off(rel["put_off_until"], as_of)
    out = {
        "id": rel["id"], "type": rel["type"], "tier": rel["tier"], "stage": rel["stage"], "cadence_days": cadence,
        "audience": rel["audience"], "next_step": rel["next_step"], "next_step_due": rel["next_step_due"],
        "notes": rel["notes"], "days_since_last_touch": days,
        "put_off_until": rel["put_off_until"], "put_off": put_off,
        "due": due_state(days, cadence, put_off)[0],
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
                                "tags", "billing_emails", "entity_id", "notes", "category", "created_at",
                                "updated_at")}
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
        "do_not_contact": bool(p["do_not_contact"]), "category": p["category"],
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


def is_put_off(put_off_until: str | None, as_of: date) -> bool:
    """Whether the owner put a relationship off until a date still ahead; on the date itself it is back."""
    return bool(put_off_until) and put_off_until > as_of.isoformat()


def due_state(days: int | None, cadence: int | None, put_off: bool) -> tuple[bool, int | None]:
    """Whether a relationship is due (past its cadence, or never touched, and not put off) and by how many days."""
    is_due = not put_off and bool(cadence) and (days is None or days > cadence)
    return is_due, (days - cadence if is_due and days is not None else None)


def next_step_past(next_step: str | None, next_step_due: str | None, as_of: date) -> bool:
    """True when a next step is probably over: every date its text names has passed, and its due date, if any, has
    too. A step that names no date is never past."""
    if next_step_due and next_step_due >= as_of.isoformat():
        return False
    dates = timeutil.named_dates(next_step, as_of)
    return bool(dates) and max(dates) < as_of


def due(conn: sqlite3.Connection, *, as_of=None, types: list[str] | None = None, people_per_org: int = 3,
        include_upcoming_days: int = 7, access: Access | None = None) -> dict:
    """Orgs and people past their cadence, grouped by relationship type with sponsors first, plus next steps due.

    next_steps_past holds steps with no due date whose text names only dates that have passed: confirm or clear them.

    Due means days since the last touch exceed cadence_days, or no touch at all. put_off holds the ones the
    owner put off until a later date, soonest back first; they are not due before it. Output carries
    work emails only and no phones, so it is safe to snapshot to the dashboard. People marked
    do_not_contact are left out.
    """
    as_of = _as_of(as_of)
    org_last = last_touch_by_org(conn, access)
    person_last = last_touch_by_person(conn, access)
    groups: dict[str, dict[str, list]] = {t: {"orgs": [], "people": []} for t in REL_TYPE_ORDER}
    next_steps, upcoming, past, put_off = [], [], [], []
    horizon = timeutil.add_days(as_of, include_upcoming_days).isoformat()

    def place(base: dict, kind: str, days, cadence, extra) -> None:
        if base["next_step_due"]:
            if base["next_step_due"] <= as_of.isoformat():
                next_steps.append(base)
            elif base["next_step_due"] <= horizon:
                upcoming.append(base)
        elif base["next_step_past"]:
            past.append(base)
        off = is_put_off(base["put_off_until"], as_of)
        if off:
            put_off.append(base)
        is_due, overdue = due_state(days, cadence, off)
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
                "next_step_past": next_step_past(r["next_step"], r["next_step_due"], as_of),
                "put_off_until": r["put_off_until"], "conflict_flag": ref["conflict_flag"]}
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
                "next_step_past": next_step_past(r["next_step"], r["next_step_due"], as_of),
                "put_off_until": r["put_off_until"],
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
    past.sort(key=lambda i: i["name"] or "")
    put_off.sort(key=lambda i: (i["put_off_until"], i["name"] or ""))
    return {"as_of": as_of.isoformat(), "total_due": sum(g["count"] for g in out), "groups": out,
            "next_steps_due": next_steps, "next_steps_upcoming": upcoming, "next_steps_past": past,
            "put_off": put_off}


def relationship_rows(conn: sqlite3.Connection, *, as_of=None, access: Access | None = None) -> list[dict]:
    """Every relationship, with firms and people alike, as one flat row each, for a page or a spreadsheet.

    due and overdue_by_days follow the same rule as due(). No emails, phones or notes; people marked
    do_not_contact are left out."""
    as_of = _as_of(as_of)
    org_last = last_touch_by_org(conn, access)
    person_last = last_touch_by_person(conn, access)

    def row(key: str, record: str, name, org, r, lt, conflict: bool) -> dict:
        days = timeutil.days_since(lt["at_ts"], as_of) if lt else None
        is_due, overdue = due_state(days, r["cadence_days"], is_put_off(r["put_off_until"], as_of))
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


# --- the network map ------------------------------------------------------------------------------
# Firms and individuals with a category are the map's nodes; their links, people and contact counts are
# read from the CRM each time, so the map follows the syncs.

RECENCY_ACTIVE_DAYS = 60
RECENCY_RECENT_DAYS = 183
# Org link kinds as the map's link codes, which its page styles.
MAP_LINK_CODES = {"owns": "backs", "co_invests": "backs", "invests": "backs", "diligence": "dd", "service": "svc",
                  "refers": "svc", "partner": "partner", "other": "partner", "customer": "customer",
                  "board": "board", "placed_owner": "board", "deal_interest": "deal", "competes_with": "comp"}


def recency(days: int | None) -> str:
    """Active within 60 days, Recent within 183, else Dormant; No contact found without any contact."""
    if days is None:
        return "No contact found"
    if days <= RECENCY_ACTIVE_DAYS:
        return "Active"
    return "Recent" if days <= RECENCY_RECENT_DAYS else "Dormant"


def contact_counts(conn, record_type: str, access: Access | None = None) -> dict[int, dict]:
    """{record_id: {meetings, emails, first, last, recent}} for orgs or people.

    A record's baselines are added together, then its touches after the latest baseline's `through` date
    are counted on top: meetings, and email the owner sent (one per interaction, however many people it
    reached). Without a baseline every touch counts. recent holds subject lines, newest first."""
    col = "org_id" if record_type == "org" else "person_id"
    out: dict[int, dict] = {}
    for b in conn.execute("SELECT * FROM crm_baselines WHERE record_type = ? ORDER BY last_at DESC",
                          (record_type,)):
        c = out.setdefault(b["record_id"], {"meetings": 0, "emails": 0, "first": None, "last": None,
                                            "recent": [], "through": None, "notes": []})
        c["meetings"] += b["meetings"]
        c["emails"] += b["emails"]
        c["first"] = min(d for d in (c["first"], b["first_at"]) if d) if (c["first"] or b["first_at"]) else None
        c["last"] = max(d for d in (c["last"], b["last_at"]) if d) if (c["last"] or b["last_at"]) else None
        c["through"] = max(c["through"] or "", b["through"])
        c["recent"] += [s for s in json.loads(b["recent"] or "[]") if s not in c["recent"]]
        if b["note"] and b["note"] not in c["notes"]:
            c["notes"].append(b["note"])
    zw, zp = zone_sql("t", access)
    for t in conn.execute(f"SELECT {col} AS rid, channel, direction, substr(at, 1, 10) AS day, subject, event_key, "
                          f"at_ts FROM crm_touches t WHERE {col} IS NOT NULL AND {zw} ORDER BY at_ts DESC", zp):
        c = out.setdefault(t["rid"], {"meetings": 0, "emails": 0, "first": None, "last": None, "recent": [],
                                      "through": None, "notes": []})
        if c["through"] and t["day"] <= c["through"]:
            continue
        seen = c.setdefault("_events", set())
        if t["event_key"] in seen:
            continue
        seen.add(t["event_key"])
        if t["channel"] == "meeting":
            c["meetings"] += 1
        elif t["channel"] == "email" and t["direction"] in ("out", "both"):
            c["emails"] += 1
        c["first"] = min(c["first"] or t["day"], t["day"])
        c["last"] = max(c["last"] or t["day"], t["day"])
        if t["subject"] and t["channel"] in ("meeting", "email") and t["subject"] not in c["recent"]:
            c.setdefault("_new", []).append(t["subject"])
    for c in out.values():
        c["recent"] = (c.pop("_new", []) + c["recent"])[:3]
        c.pop("_events", None)
    return out


def network_rows(conn: sqlite3.Connection, *, as_of=None, access: Access | None = None) -> dict[str, list[dict]]:
    """The network map as flat rows: {firms, people, links}.

    firms: one per node (an org or person with a category), with its group, relationship, counts and recency.
    people: the people at each firm node, with their own meeting counts. links: org links between two nodes.
    No emails or phones, except as the name of a person the CRM has no name for; do_not_contact people are
    left out of the people list."""
    as_of = _as_of(as_of)
    cats = {r["key"]: dict(r) for r in conn.execute("SELECT key, label, sort FROM crm_categories")}
    org_counts, person_counts = contact_counts(conn, "org", access), contact_counts(conn, "person", access)
    org_last, person_last = last_touch_by_org(conn, access), last_touch_by_person(conn, access)

    def node(key, record, name, domain, cat, rel, counts, lt, people) -> dict:
        c = counts or {"meetings": 0, "emails": 0, "first": None, "last": None, "recent": [], "notes": [],
                       "through": None}
        last = max(d for d in (c["last"], _touch_date(lt["at_ts"]) if lt else None) if d) \
            if (c["last"] or lt) else None
        days = (as_of - timeutil.parse_date(last)).days if last else None
        cat_row = cats.get(cat) or {"label": cat, "sort": 99}
        return {"key": key, "record": record, "name": name or "", "domain": domain or "", "category": cat,
                "category_label": cat_row["label"], "category_sort": cat_row["sort"], "relationship": rel or "",
                "client": rel == "client", "meetings": c["meetings"], "emails": c["emails"],
                "weight": round(c["meetings"] + c["emails"] / 3, 2), "first": c["first"] or "", "last": last or "",
                "days_since": days, "recency": recency(days), "recent": "\n".join(c["recent"]),
                "note": "; ".join(c["notes"]), "people": people, "counted_through": c.get("through") or "",
                "as_of": as_of.isoformat()}

    zo, zop = zone_sql("o", access)
    firms, people, node_ids = [], [], set()
    for o in conn.execute(f"SELECT o.id, o.name, o.category, r.type AS rel, "
                          f"(SELECT domain FROM crm_org_domains d WHERE d.org_id = o.id ORDER BY d.id LIMIT 1) AS dom "
                          f"FROM crm_orgs o LEFT JOIN crm_relationships r ON r.org_id = o.id "
                          f"WHERE o.category IS NOT NULL AND o.merged_into_id IS NULL AND {zo} ORDER BY o.name", zop):
        node_ids.add(o["id"])
        staff = []
        for p in conn.execute(f"SELECT DISTINCT p.id, p.full_name, a.role, "
                              f"(SELECT email FROM crm_person_emails e WHERE e.person_id = p.id ORDER BY e.id LIMIT 1)"
                              f" AS email FROM crm_affiliations a JOIN crm_people p ON p.id = a.person_id "
                              f"WHERE a.org_id = ? AND a.end_date IS NULL AND p.merged_into_id IS NULL "
                              f"AND p.do_not_contact = 0 AND {zone_sql('p', access)[0]}",
                              (o["id"], *zone_sql("p", access)[1])):
            c = person_counts.get(p["id"]) or {"meetings": 0, "emails": 0, "last": None, "notes": []}
            lt = person_last.get(p["id"])
            last = max(d for d in (c["last"], _touch_date(lt["at_ts"]) if lt else None) if d) \
                if (c["last"] or lt) else None
            staff.append({"key": f"org-{o['id']}-person-{p['id']}", "node": f"org-{o['id']}",
                          "name": p["full_name"] or p["email"] or "", "role": p["role"] or "; ".join(c["notes"]),
                          "meetings": c["meetings"], "emails": c["emails"], "last": last or ""})
        staff.sort(key=lambda s: (-s["meetings"], -s["emails"], s["name"].lower()))
        people += staff
        firms.append(node(f"org-{o['id']}", "firm", o["name"], o["dom"], o["category"], o["rel"],
                          org_counts.get(o["id"]), org_last.get(o["id"]), len(staff)))
    zp_sql, zp_params = zone_sql("p", access)
    for p in conn.execute(f"SELECT p.id, p.full_name, p.category, r.type AS rel FROM crm_people p "
                          f"LEFT JOIN crm_relationships r ON r.person_id = p.id WHERE p.category IS NOT NULL "
                          f"AND p.merged_into_id IS NULL AND {zp_sql} ORDER BY p.full_name", zp_params):
        firms.append(node(f"person-{p['id']}", "person", p["full_name"], "", p["category"], p["rel"],
                          person_counts.get(p["id"]), person_last.get(p["id"]), 0))
    links = []
    for k in conn.execute("SELECT * FROM crm_org_links WHERE to_org_id IS NOT NULL AND end_date IS NULL ORDER BY id"):
        a, b = canonical_org(conn, k["from_org_id"]), canonical_org(conn, k["to_org_id"])
        if a in node_ids and b in node_ids and a != b:
            links.append({"key": f"link-{k['id']}", "a": f"org-{a}", "b": f"org-{b}", "kind": k["kind"],
                          "code": MAP_LINK_CODES.get(k["kind"], "partner"), "label": k["label"] or ""})
    return {"firms": firms, "people": people, "links": links}


# --- lists for the UI -------------------------------------------------------------------------------

def org_rows(conn: sqlite3.Connection, *, as_of=None, access: Access | None = None) -> list[dict]:
    """Every org as one flat row for a table: kind, first domain, map group, relationship, last touch, due,
    current people and open opportunities."""
    as_of = _as_of(as_of)
    last = last_touch_by_org(conn, access)
    zo, zop = zone_sql("o", access)
    zp, zpp = zone_sql("p", access)
    zx, zxp = zone_sql("x", access)
    sql = (f"SELECT o.id, o.name, o.kind, o.segment, o.hq, o.tags, o.category, o.zone, o.zone_org_id, "
           f"c.label AS category_label, r.type, r.tier, r.stage, r.cadence_days, r.next_step, r.next_step_due, r.put_off_until, "
           f"{conflict_sql('o', as_of)} AS conflict, "
           f"(SELECT domain FROM crm_org_domains d WHERE d.org_id = o.id ORDER BY d.id LIMIT 1) AS domain, "
           f"(SELECT COUNT(DISTINCT a.person_id) FROM crm_affiliations a JOIN crm_people p ON p.id = a.person_id "
           f" WHERE a.org_id = o.id AND a.end_date IS NULL AND p.merged_into_id IS NULL AND {zp}) AS people, "
           f"(SELECT COUNT(*) FROM crm_opportunities x WHERE x.org_id = o.id AND x.stage NOT IN ('won', 'lost') "
           f" AND {zx}) AS open_opportunities "
           f"FROM crm_orgs o LEFT JOIN crm_relationships r ON r.org_id = o.id "
           f"LEFT JOIN crm_categories c ON c.key = o.category "
           f"WHERE o.merged_into_id IS NULL AND {zo} ORDER BY o.name COLLATE NOCASE")
    out = []
    for r in conn.execute(sql, (*zpp, *zxp, *zop)):
        lt = last.get(r["id"])
        days = timeutil.days_since(lt["at_ts"], as_of) if lt else None
        is_due, overdue = (due_state(days, r["cadence_days"], is_put_off(r["put_off_until"], as_of))
                           if r["type"] else (False, None))
        out.append(_zone_keys({
            "id": r["id"], "name": r["name"], "kind": r["kind"], "domain": r["domain"], "segment": r["segment"],
            "hq": r["hq"], "tags": json.loads(r["tags"] or "[]"), "category": r["category"],
            "category_label": r["category_label"] or r["category"], "type": r["type"], "tier": r["tier"],
            "stage": r["stage"], "cadence_days": r["cadence_days"], "next_step": r["next_step"],
            "next_step_due": r["next_step_due"], "conflict": bool(r["conflict"]),
            "next_step_past": next_step_past(r["next_step"], r["next_step_due"], as_of),
            "last_touch": _touch_date(lt["at_ts"]) if lt else None, "last_channel": lt["channel"] if lt else None,
            "days_since": days, "recency": recency(days), "due": is_due, "overdue_by_days": overdue,
            "people": r["people"], "open_opportunities": r["open_opportunities"]}, r))
    return out


def person_rows(conn: sqlite3.Connection, *, as_of=None, access: Access | None = None) -> list[dict]:
    """Every person as one flat row for a table: title, current org, email (work first), relationship,
    last touch and due. No phones."""
    as_of = _as_of(as_of)
    last = last_touch_by_person(conn, access)
    zo, zop = zone_sql("o", access)
    orgs = {r["id"]: r["name"] for r in conn.execute(
        f"SELECT o.id, o.name FROM crm_orgs o WHERE o.merged_into_id IS NULL AND {zo}", zop)}
    zp, zpp = zone_sql("p", access)
    sql = (f"SELECT p.id, p.full_name, p.title, p.do_not_contact, p.tags, p.zone, p.zone_org_id, "
           f"r.type, r.tier, r.stage, r.cadence_days, r.next_step, r.next_step_due, r.put_off_until, "
           f"(SELECT email FROM crm_person_emails e WHERE e.person_id = p.id ORDER BY e.kind = 'work' DESC, e.id "
           f" LIMIT 1) AS email, "
           f"(SELECT a.org_id FROM crm_affiliations a WHERE a.person_id = p.id AND a.end_date IS NULL "
           f" ORDER BY a.is_primary DESC, a.id LIMIT 1) AS org_id, "
           f"(SELECT a.role FROM crm_affiliations a WHERE a.person_id = p.id AND a.end_date IS NULL "
           f" ORDER BY a.is_primary DESC, a.id LIMIT 1) AS role "
           f"FROM crm_people p LEFT JOIN crm_relationships r ON r.person_id = p.id "
           f"WHERE p.merged_into_id IS NULL AND {zp} ORDER BY p.full_name IS NULL, p.full_name COLLATE NOCASE")
    out = []
    for r in conn.execute(sql, zpp):
        lt = last.get(r["id"])
        days = timeutil.days_since(lt["at_ts"], as_of) if lt else None
        is_due, overdue = (due_state(days, r["cadence_days"], is_put_off(r["put_off_until"], as_of))
                           if r["type"] else (False, None))
        org_id = r["org_id"] if r["org_id"] in orgs else None
        out.append(_zone_keys({
            "id": r["id"], "name": r["full_name"], "title": r["title"], "role": r["role"] if org_id else None,
            "email": r["email"], "org_id": org_id, "org": orgs.get(org_id), "tags": json.loads(r["tags"] or "[]"),
            "do_not_contact": bool(r["do_not_contact"]), "type": r["type"], "tier": r["tier"], "stage": r["stage"],
            "cadence_days": r["cadence_days"], "next_step": r["next_step"], "next_step_due": r["next_step_due"],
            "next_step_past": next_step_past(r["next_step"], r["next_step_due"], as_of),
            "last_touch": _touch_date(lt["at_ts"]) if lt else None, "last_channel": lt["channel"] if lt else None,
            "days_since": days, "recency": recency(days), "due": is_due, "overdue_by_days": overdue}, r))
    return out


def opportunity_rows(conn: sqlite3.Connection, *, access: Access | None = None) -> list[dict]:
    """Every opportunity, open and closed, with its org and person names."""
    zx, zxp = zone_sql("x", access)
    zo, zop = zone_sql("o", access)
    rows = conn.execute(f"SELECT x.*, o.name AS org_name FROM crm_opportunities x JOIN crm_orgs o ON o.id = x.org_id "
                        f"WHERE {zx} AND {zo} ORDER BY x.closed IS NOT NULL, x.opened DESC, x.id DESC",
                        (*zxp, *zop)).fetchall()
    out = []
    for r in rows:
        person = person_ref(conn, r["person_id"])
        if person and access is not None and not access.sees(person.get("zone"), person.get("zone_org_id")):
            person = None
        out.append(_zone_keys({"id": r["id"], "org_id": r["org_id"], "org": r["org_name"], "person": person,
                               "offer": r["offer"], "stage": r["stage"], "value": r["value"], "source": r["source"],
                               "opened": r["opened"], "closed": r["closed"], "notes": r["notes"]}, r))
    return out


def activity(conn: sqlite3.Connection, *, limit: int = 30, upcoming_days: int = 14,
             access: Access | None = None) -> dict:
    """Recent touches across the CRM, newest first, one per interaction (a meeting with three people is one
    item), and the meetings booked in the next upcoming_days. Subject lines only."""
    now_ts = int(timeutil.now().timestamp())
    horizon = now_ts + upcoming_days * 86400
    zt, ztp = zone_sql("t", access)
    zo, zop = zone_sql("o", access)
    orgs = {r["id"]: r["name"] for r in conn.execute(f"SELECT o.id, o.name FROM crm_orgs o WHERE {zo}", zop)}
    zp, zpp = zone_sql("p", access)
    people = {r["id"]: r["full_name"] for r in conn.execute(f"SELECT p.id, p.full_name FROM crm_people p WHERE {zp}",
                                                            zpp)}

    def collect(where: str, params: tuple, order: str, n: int) -> list[dict]:
        items: dict[str, dict] = {}
        for t in conn.execute(f"SELECT * FROM crm_touches t WHERE {where} AND {zt} ORDER BY at_ts {order}, id {order}",
                              (*params, *ztp)):
            item = items.get(t["event_key"])
            if item is None:
                if len(items) >= n:
                    break
                item = items[t["event_key"]] = {
                    "id": t["id"], "at": t["at"], "date": _touch_date(t["at_ts"]), "channel": t["channel"],
                    "direction": t["direction"], "subject": t["subject"], "source": t["source"], "orgs": [],
                    "people": []}
            if t["org_id"] in orgs and not any(o["id"] == t["org_id"] for o in item["orgs"]):
                item["orgs"].append({"id": t["org_id"], "name": orgs[t["org_id"]]})
            if t["person_id"] in people and not any(p["id"] == t["person_id"] for p in item["people"]):
                item["people"].append({"id": t["person_id"], "name": people[t["person_id"]]})
        return list(items.values())

    return {"recent": collect("t.at_ts <= ?", (now_ts,), "DESC", limit),
            "upcoming": collect("t.at_ts > ? AND t.at_ts <= ? AND t.channel = 'meeting'", (now_ts, horizon),
                                "ASC", limit)}
