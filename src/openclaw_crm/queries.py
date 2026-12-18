"""Reads: org and person views, search, due-for-touch and pipeline. All return plain JSON-ready dicts.

Derived values are computed here and never stored: last touch per org and per person,
days since last touch, whether a relationship is due (days since last touch over its
cadence), and touch counts by quarter.
"""

from __future__ import annotations

import sqlite3
from datetime import date

from . import identity as ident
from . import timeutil
from .core import REL_TYPE_ORDER, canonical_org, canonical_person, find_org_by_domain, find_orgs_by_name, \
    find_person_by_email
from .db import Conflict, NotFound, row_to_dict

# Seed touches from the dashboard import date a last touch but are not real interactions.
NON_COUNTING_SOURCES = ("dashboard",)


def _as_of(as_of) -> date:
    return timeutil.parse_date(as_of) if as_of else timeutil.today()


def _touch_date(ts: int | None) -> str | None:
    return timeutil.local_date_of_ts(ts).isoformat() if ts is not None else None


def org_domains(conn, oid: int) -> list[str]:
    return [r["domain"] for r in conn.execute("SELECT domain FROM crm_org_domains WHERE org_id = ? ORDER BY id", (oid,))]


def org_ref(conn, oid: int | None) -> dict | None:
    if oid is None:
        return None
    row = conn.execute("SELECT id, name, kind, conflict_flag, conflict_note FROM crm_orgs WHERE id = ?",
                       (oid,)).fetchone()
    if row is None:
        return None
    out = {"id": row["id"], "name": row["name"], "kind": row["kind"], "conflict_flag": bool(row["conflict_flag"])}
    if row["conflict_flag"] and row["conflict_note"]:
        out["conflict_note"] = row["conflict_note"]
    return out


def person_ref(conn, pid: int | None) -> dict | None:
    if pid is None:
        return None
    row = conn.execute("SELECT id, full_name, do_not_contact FROM crm_people WHERE id = ?", (pid,)).fetchone()
    if row is None:
        return None
    out = {"id": row["id"], "name": row["full_name"]}
    if row["do_not_contact"]:
        out["do_not_contact"] = True
    return out


def work_email(conn, pid: int) -> str | None:
    row = conn.execute("SELECT email FROM crm_person_emails WHERE person_id = ? AND kind = 'work' ORDER BY id LIMIT 1",
                       (pid,)).fetchone()
    return row["email"] if row else None


def person_emails(conn, pid: int, *, include_personal: bool = True) -> list[dict]:
    rows = conn.execute("SELECT email, kind FROM crm_person_emails WHERE person_id = ? "
                        "ORDER BY kind = 'work' DESC, id", (pid,)).fetchall()
    return [{"email": r["email"], "kind": r["kind"]} for r in rows if include_personal or r["kind"] == "work"]


def last_touch_by_org(conn) -> dict[int, dict]:
    rows = conn.execute("SELECT org_id, MAX(at_ts) AS at_ts, at, channel, subject, person_id, source "
                        "FROM crm_touches WHERE org_id IS NOT NULL GROUP BY org_id").fetchall()
    return {r["org_id"]: dict(r) for r in rows}


def last_touch_by_person(conn) -> dict[int, dict]:
    rows = conn.execute("SELECT person_id, MAX(at_ts) AS at_ts, at, channel, subject, source "
                        "FROM crm_touches WHERE person_id IS NOT NULL GROUP BY person_id").fetchall()
    return {r["person_id"]: dict(r) for r in rows}


def _last_touch_view(conn, lt: dict | None) -> dict | None:
    if not lt:
        return None
    out = {"date": _touch_date(lt["at_ts"]), "at": lt["at"], "channel": lt["channel"], "subject": lt["subject"],
           "source": lt["source"]}
    if lt.get("person_id"):
        out["person"] = person_ref(conn, lt["person_id"])
    return out


def _touches(conn, where: str, params: tuple, limit: int, *, group_events: bool) -> list[dict]:
    sql = f"SELECT * FROM crm_touches WHERE {where} ORDER BY at_ts DESC, id DESC"
    out, seen = [], {}
    for r in conn.execute(sql, params):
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
        out.append(item)
    return out


def touch_counts_by_quarter(conn, *, org_id: int | None = None, person_id: int | None = None,
                            quarters: int = 4, as_of=None) -> dict[str, int]:
    as_of = _as_of(as_of)
    labels = []
    y, q = as_of.year, (as_of.month - 1) // 3 + 1
    for _ in range(quarters):
        labels.append(f"{y}-Q{q}")
        q -= 1
        if q == 0:
            y, q = y - 1, 4
    marks = ",".join("?" for _ in NON_COUNTING_SOURCES)
    if org_id is not None:
        rows = conn.execute(f"SELECT event_key, MIN(at_ts) AS ts FROM crm_touches WHERE org_id = ? "
                            f"AND source NOT IN ({marks}) GROUP BY event_key", (org_id, *NON_COUNTING_SOURCES))
    else:
        rows = conn.execute(f"SELECT event_key, MIN(at_ts) AS ts FROM crm_touches WHERE person_id = ? "
                            f"AND source NOT IN ({marks}) GROUP BY event_key", (person_id, *NON_COUNTING_SOURCES))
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


def _relationship_view(conn, rel: dict | None, lt: dict | None, as_of: date) -> dict | None:
    if not rel:
        return None
    days = timeutil.days_since(lt["at_ts"], as_of) if lt else None
    cadence = rel["cadence_days"]
    out = {
        "type": rel["type"], "tier": rel["tier"], "stage": rel["stage"], "cadence_days": cadence,
        "next_step": rel["next_step"], "next_step_due": rel["next_step_due"],
        "owner": org_ref(conn, rel["owner_org_id"]), "qb_customer_ids": rel["qb_customer_ids"],
        "notes": rel["notes"], "days_since_last_touch": days,
        "due": bool(cadence) and (days is None or days > cadence),
    }
    if cadence and days is not None:
        out["overdue_by_days"] = max(0, days - cadence)
    return out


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


def get_org(conn: sqlite3.Connection, *, org_id=None, name: str | None = None, domain: str | None = None,
            touches: int = 10, as_of=None, entities=None) -> dict:
    oid = resolve_org_id(conn, org_id=org_id, name=name, domain=domain)
    as_of = _as_of(as_of)
    org = row_to_dict(conn.execute("SELECT * FROM crm_orgs WHERE id = ?", (oid,)).fetchone())
    rel = row_to_dict(conn.execute("SELECT * FROM crm_relationships WHERE org_id = ?", (oid,)).fetchone())
    lt = last_touch_by_org(conn).get(oid)
    person_last = last_touch_by_person(conn)

    people, former = [], []
    for a in conn.execute("SELECT * FROM crm_affiliations WHERE org_id = ? ORDER BY is_primary DESC, id", (oid,)):
        p = conn.execute("SELECT * FROM crm_people WHERE id = ?", (a["person_id"],)).fetchone()
        if p is None or p["merged_into_id"] is not None:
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

    portfolio = [{"org": org_ref(conn, r["org_id"]), "type": r["type"]} for r in conn.execute(
        "SELECT r.org_id, r.type FROM crm_relationships r JOIN crm_orgs o ON o.id = r.org_id "
        "WHERE r.owner_org_id = ? AND o.merged_into_id IS NULL", (oid,))]
    links = []
    for r in conn.execute("SELECT * FROM crm_org_links WHERE from_org_id = ? OR to_org_id = ?", (oid, oid)):
        if r["from_org_id"] == oid:
            links.append({"direction": "out", "label": r["label"], "org": org_ref(conn, r["to_org_id"])})
        else:
            links.append({"direction": "in", "label": r["label"], "org": org_ref(conn, r["from_org_id"])})

    view = {k: org[k] for k in ("id", "name", "kind", "suggested_kind", "website", "segment", "hq", "aliases",
                                "tags", "billing_emails", "entity_id", "notes", "created_at", "updated_at")}
    view["domains"] = org_domains(conn, oid)
    view["conflict_flag"] = bool(org["conflict_flag"])
    view["conflict_note"] = org["conflict_note"]
    if entities is not None and org["entity_id"] is not None:
        view["entity_name"] = entities.entity_name(org["entity_id"])
    return {
        "org": view,
        "relationship": _relationship_view(conn, rel, lt, as_of),
        "last_touch": _last_touch_view(conn, lt),
        "days_since_last_touch": timeutil.days_since(lt["at_ts"], as_of) if lt else None,
        "touch_counts_by_quarter": touch_counts_by_quarter(conn, org_id=oid, as_of=as_of),
        "people": people,
        "former_people": former,
        "recent_touches": _touches(conn, "org_id = ?", (oid,), touches, group_events=True),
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
               touches: int = 10, as_of=None) -> dict:
    pid = resolve_person_id(conn, person_id=person_id, email=email, name=name)
    as_of = _as_of(as_of)
    p = row_to_dict(conn.execute("SELECT * FROM crm_people WHERE id = ?", (pid,)).fetchone())
    lt = last_touch_by_person(conn).get(pid)
    affiliations = []
    for a in conn.execute("SELECT * FROM crm_affiliations WHERE person_id = ? ORDER BY end_date IS NOT NULL, "
                          "is_primary DESC, id", (pid,)):
        affiliations.append({"org": org_ref(conn, a["org_id"]), "role": a["role"] or None,
                             "is_primary": bool(a["is_primary"]), "start_date": a["start_date"],
                             "end_date": a["end_date"]})
    reviews = [dict(r) for r in conn.execute(
        "SELECT id, a_id, b_id, reason FROM crm_review_queue WHERE record_type = 'person' AND status = 'open' "
        "AND (a_id = ? OR b_id = ?)", (pid, pid))]
    return {
        "person": {
            "id": p["id"], "name": p["full_name"], "name_source": p["name_source"], "title": p["title"],
            "linkedin": p["linkedin"], "notes": p["notes"], "tags": p["tags"],
            "do_not_contact": bool(p["do_not_contact"]),
            "emails": person_emails(conn, pid),
            "phones": [r["phone"] for r in conn.execute(
                "SELECT phone FROM crm_person_phones WHERE person_id = ? ORDER BY id", (pid,))],
            "created_at": p["created_at"], "updated_at": p["updated_at"],
        },
        "affiliations": affiliations,
        "last_touch": _last_touch_view(conn, lt),
        "days_since_last_touch": timeutil.days_since(lt["at_ts"], as_of) if lt else None,
        "touch_counts_by_quarter": touch_counts_by_quarter(conn, person_id=pid, as_of=as_of),
        "recent_touches": _touches(conn, "person_id = ?", (pid,), touches, group_events=False),
        "open_reviews": reviews,
        "merged_from": [r["id"] for r in conn.execute("SELECT id FROM crm_people WHERE merged_into_id = ?", (pid,))],
        "sources": _sources_summary(conn, "person", pid),
    }


# --- search ---------------------------------------------------------------------------------------

def search(conn: sqlite3.Connection, *, query: str | None = None, record_type: str = "any",
           kind: str | None = None, rel_type: str | None = None, tier: str | None = None,
           stage: str | None = None, tag: str | None = None, domain: str | None = None,
           email: str | None = None, conflict: bool | None = None, limit: int = 25) -> dict:
    limit = max(1, min(int(limit or 25), 200))
    org_last = last_touch_by_org(conn)
    person_last = last_touch_by_person(conn)
    results: list[dict] = []
    org_filters = any(v is not None for v in (kind, rel_type, tier, stage, conflict))

    if record_type in ("any", "org") and not email:
        where, params = ["o.merged_into_id IS NULL"], []
        if query:
            q = f"%{query.strip()}%"
            where.append("(o.name LIKE ? OR o.aliases LIKE ? OR o.segment LIKE ? OR EXISTS "
                         "(SELECT 1 FROM crm_org_domains d WHERE d.org_id = o.id AND d.domain LIKE ?))")
            params += [q, q, q, q]
        if domain:
            where.append("EXISTS (SELECT 1 FROM crm_org_domains d WHERE d.org_id = o.id AND d.domain = ?)")
            params.append(ident.normalize_domain(domain) or domain.lower())
        if kind:
            where.append("o.kind = ?")
            params.append(kind)
        if rel_type:
            where.append("r.type = ?")
            params.append(rel_type)
        if tier:
            where.append("r.tier = ?")
            params.append("Pass" if tier.lower() == "pass" else tier.upper())
        if stage:
            where.append("r.stage = ?")
            params.append(stage)
        if tag:
            where.append("o.tags LIKE ?")
            params.append(f'%"{tag}"%')
        if conflict is not None:
            where.append("o.conflict_flag = ?")
            params.append(int(bool(conflict)))
        sql = (f"SELECT o.*, r.type AS rel_type, r.tier, r.stage FROM crm_orgs o "
               f"LEFT JOIN crm_relationships r ON r.org_id = o.id WHERE {' AND '.join(where)} "
               f"ORDER BY o.name COLLATE NOCASE LIMIT ?")
        for r in conn.execute(sql, (*params, limit)):
            lt = org_last.get(r["id"])
            item = {"type": "org", "id": r["id"], "name": r["name"], "kind": r["kind"],
                    "domains": org_domains(conn, r["id"]), "conflict_flag": bool(r["conflict_flag"]),
                    "relationship": {"type": r["rel_type"], "tier": r["tier"], "stage": r["stage"]}
                    if r["rel_type"] else None,
                    "last_touch": _touch_date(lt["at_ts"]) if lt else None}
            if r["conflict_flag"] and r["conflict_note"]:
                item["conflict_note"] = r["conflict_note"]
            results.append(item)

    if record_type in ("any", "person") and not (org_filters and record_type == "any" and not query):
        where, params = ["p.merged_into_id IS NULL"], []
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
            sub, sub_params = ["a.person_id = p.id", "a.end_date IS NULL"], []
            for col, val in (("o.kind", kind), ("r.type", rel_type), ("r.stage", stage)):
                if val:
                    sub.append(f"{col} = ?")
                    sub_params.append(val)
            if tier:
                sub.append("r.tier = ?")
                sub_params.append("Pass" if tier.lower() == "pass" else tier.upper())
            if conflict is not None:
                sub.append("o.conflict_flag = ?")
                sub_params.append(int(bool(conflict)))
            where.append("EXISTS (SELECT 1 FROM crm_affiliations a JOIN crm_orgs o ON o.id = a.org_id "
                         "LEFT JOIN crm_relationships r ON r.org_id = o.id WHERE " + " AND ".join(sub) + ")")
            params += sub_params
        sql = (f"SELECT p.* FROM crm_people p WHERE {' AND '.join(where)} "
               f"ORDER BY p.full_name COLLATE NOCASE LIMIT ?")
        for r in conn.execute(sql, (*params, limit)):
            lt = person_last.get(r["id"])
            org = conn.execute("SELECT org_id FROM crm_affiliations WHERE person_id = ? AND end_date IS NULL "
                               "ORDER BY is_primary DESC, id LIMIT 1", (r["id"],)).fetchone()
            emails = person_emails(conn, r["id"])
            item = {"type": "person", "id": r["id"], "name": r["full_name"], "title": r["title"],
                    "email": emails[0]["email"] if emails else None,
                    "org": org_ref(conn, org["org_id"]) if org else None,
                    "last_touch": _touch_date(lt["at_ts"]) if lt else None}
            if r["do_not_contact"]:
                item["do_not_contact"] = True
            results.append(item)
    return {"count": len(results), "results": results[: limit * 2]}


# --- due and pipeline -----------------------------------------------------------------------------

def _org_people(conn, oid: int, person_last: dict, n: int) -> list[dict]:
    """Up to n current people at an org, most recently touched first. Work emails only; no phones."""
    out = []
    for r in conn.execute("SELECT p.id, p.full_name, p.title, p.do_not_contact FROM crm_affiliations a "
                          "JOIN crm_people p ON p.id = a.person_id WHERE a.org_id = ? AND a.end_date IS NULL "
                          "AND p.merged_into_id IS NULL", (oid,)):
        if r["do_not_contact"]:
            continue
        lt = person_last.get(r["id"])
        out.append({"id": r["id"], "name": r["full_name"], "title": r["title"], "email": work_email(conn, r["id"]),
                    "last_touch": _touch_date(lt["at_ts"]) if lt else None})
    out.sort(key=lambda i: i["last_touch"] or "", reverse=True)
    return out[:n]


def due(conn: sqlite3.Connection, *, as_of=None, types: list[str] | None = None, people_per_org: int = 3,
        include_upcoming_days: int = 7) -> dict:
    """Orgs past their cadence, grouped by relationship type with sponsors first, plus next steps due.

    Due means days since the last touch exceed cadence_days, or no touch at all. Output carries
    work emails only and no phones, so it is safe to snapshot to the dashboard.
    """
    as_of = _as_of(as_of)
    org_last = last_touch_by_org(conn)
    person_last = last_touch_by_person(conn)
    groups: dict[str, list] = {t: [] for t in REL_TYPE_ORDER}
    next_steps, upcoming = [], []
    horizon = timeutil.add_days(as_of, include_upcoming_days).isoformat()
    rows = conn.execute("SELECT r.*, o.name, o.kind, o.conflict_flag, o.conflict_note FROM crm_relationships r "
                        "JOIN crm_orgs o ON o.id = r.org_id WHERE o.merged_into_id IS NULL").fetchall()
    for r in rows:
        if types and r["type"] not in types:
            continue
        lt = org_last.get(r["org_id"])
        days = timeutil.days_since(lt["at_ts"], as_of) if lt else None
        base = {"org_id": r["org_id"], "name": r["name"], "type": r["type"], "tier": r["tier"], "stage": r["stage"],
                "cadence_days": r["cadence_days"], "last_touch": _touch_date(lt["at_ts"]) if lt else None,
                "last_touch_channel": lt["channel"] if lt else None, "days_since_last_touch": days,
                "next_step": r["next_step"], "next_step_due": r["next_step_due"],
                "conflict_flag": bool(r["conflict_flag"])}
        if r["conflict_flag"]:
            base["conflict_note"] = r["conflict_note"]
        if r["next_step_due"]:
            if r["next_step_due"] <= as_of.isoformat():
                next_steps.append(base)
            elif r["next_step_due"] <= horizon:
                upcoming.append(base)
        cadence = r["cadence_days"]
        if not cadence:
            continue
        if days is None or days > cadence:
            item = dict(base)
            item["overdue_by_days"] = None if days is None else days - cadence
            item["people"] = _org_people(conn, r["org_id"], person_last, people_per_org)
            groups[r["type"]].append(item)
    out = []
    for t in REL_TYPE_ORDER:
        items = groups[t]
        if not items:
            continue
        items.sort(key=lambda i: (i["overdue_by_days"] is not None, -(i["overdue_by_days"] or 0), i["name"]))
        out.append({"type": t, "count": len(items), "orgs": items})
    next_steps.sort(key=lambda i: i["next_step_due"])
    upcoming.sort(key=lambda i: i["next_step_due"])
    return {"as_of": as_of.isoformat(), "total_due": sum(g["count"] for g in out), "groups": out,
            "next_steps_due": next_steps, "next_steps_upcoming": upcoming}


def pipeline(conn: sqlite3.Connection, *, rel_type: str | None = None, as_of=None) -> dict:
    """Counts by stage and tier, and the orgs in each stage."""
    as_of = _as_of(as_of)
    org_last = last_touch_by_org(conn)
    where, params = ["o.merged_into_id IS NULL"], []
    if rel_type:
        where.append("r.type = ?")
        params.append(rel_type)
    rows = conn.execute(f"SELECT r.*, o.name, o.conflict_flag FROM crm_relationships r JOIN crm_orgs o "
                        f"ON o.id = r.org_id WHERE {' AND '.join(where)} ORDER BY o.name COLLATE NOCASE",
                        params).fetchall()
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
            "conflict_flag": bool(r["conflict_flag"]),
        })
    return {"as_of": as_of.isoformat(), "type": rel_type, "total": len(rows), "by_type": by_type,
            "by_stage": by_stage, "by_tier": by_tier, "stage_by_tier": matrix, "orgs_by_stage": lists}


# --- review, history, snapshot -----------------------------------------------------------------------

def _side(conn, record_type: str, rid: int) -> dict | None:
    table = "crm_people" if record_type == "person" else "crm_orgs"
    row = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (rid,)).fetchone()
    if row is None:
        return None
    if record_type == "org":
        return {"id": rid, "name": row["name"], "kind": row["kind"], "domains": org_domains(conn, rid),
                "merged_into_id": row["merged_into_id"]}
    lt = conn.execute("SELECT MAX(at_ts) AS ts FROM crm_touches WHERE person_id = ?", (rid,)).fetchone()
    orgs = [{**(org_ref(conn, r["org_id"]) or {}), "end_date": r["end_date"]} for r in conn.execute(
        "SELECT org_id, end_date FROM crm_affiliations WHERE person_id = ? ORDER BY end_date IS NOT NULL, id", (rid,))]
    return {"id": rid, "name": row["full_name"], "title": row["title"], "emails": person_emails(conn, rid),
            "orgs": orgs, "last_touch": _touch_date(lt["ts"]) if lt and lt["ts"] else None,
            "merged_into_id": row["merged_into_id"]}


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


def recent_batches(conn: sqlite3.Connection, *, limit: int = 20) -> dict:
    rows = conn.execute(
        "SELECT root_batch AS batch_id, MIN(at) AS at, caller, tool, COUNT(*) AS changes, "
        "COUNT(undone_at) AS undone FROM crm_changes GROUP BY root_batch ORDER BY MIN(id) DESC LIMIT ?",
        (limit,)).fetchall()
    return {"batches": [dict(r) for r in rows]}


def dashboard_snapshot(conn: sqlite3.Connection, *, types: list[str] | None = None, as_of=None) -> dict:
    """Partner documents in the dashboard's data/portfolio/partners shape. No phones, no personal emails."""
    import re
    as_of = _as_of(as_of)
    types = types or ["sponsor", "client", "relationship"]
    org_last = last_touch_by_org(conn)
    person_last = last_touch_by_person(conn)
    marks = ",".join("?" for _ in types)
    rows = conn.execute(f"SELECT r.*, o.name, o.notes AS org_notes, o.conflict_flag, o.conflict_note "
                        f"FROM crm_relationships r JOIN crm_orgs o ON o.id = r.org_id "
                        f"WHERE o.merged_into_id IS NULL AND r.type IN ({marks}) ORDER BY o.name COLLATE NOCASE",
                        types).fetchall()
    docs = []
    for r in rows:
        oid = r["org_id"]
        src = conn.execute("SELECT source_ref FROM crm_sources WHERE record_type = 'org' AND record_id = ? "
                           "AND source = 'dashboard' ORDER BY id LIMIT 1", (oid,)).fetchone()
        slug = src["source_ref"] if src else re.sub(r"[^a-z0-9]+", "", r["name"].lower())
        lt = org_last.get(oid)
        people = _org_people(conn, oid, person_last, 50)
        links = [row["label"] for row in conn.execute("SELECT label FROM crm_org_links WHERE from_org_id = ?", (oid,))]
        links += [row["name"] for row in conn.execute(
            "SELECT o.name FROM crm_relationships x JOIN crm_orgs o ON o.id = x.org_id WHERE x.owner_org_id = ? "
            "AND o.merged_into_id IS NULL", (oid,)) if row["name"] not in " ".join(links)]
        data = {
            "name": r["name"], "type": r["type"], "tier": r["tier"], "stage": r["stage"],
            "status": "dormant" if r["stage"] == "dormant" else "active",
            "cadence": r["cadence_days"], "domains": ", ".join(org_domains(conn, oid)),
            "last": _touch_date(lt["at_ts"]) if lt else "", "lastWhat": (lt["subject"] or lt["channel"]) if lt else "",
            "next": r["next_step"] or "", "nextDue": r["next_step_due"] or "", "notes": r["notes"] or "",
            "linked": "; ".join(links), "contacts": ", ".join(p["name"] for p in people[:3] if p["name"]),
            "people": [{k: v for k, v in p.items() if k != "id" and v is not None} for p in people],
            "qbCustomerIds": r["qb_customer_ids"], "conflict": bool(r["conflict_flag"]),
            "asOf": as_of.isoformat(), "src": "OpenClaw CRM",
        }
        docs.append({"id": slug, "org_id": oid, "data": data})
    return {"as_of": as_of.isoformat(), "count": len(docs), "docs": docs}
