"""Reads for the 2027 agents: whether a note may be prepared, warm paths in, and what notes led to.

can_contact   the gate the communications desk calls before it prepares any note
paths         who the owner knows at or around a person or org, with the last touch on each link
attribution   per format and agent: notes prepared and sent, replies, meetings and opportunities after them
"""

from __future__ import annotations

import re
import sqlite3
from datetime import date, timedelta

from . import timeutil
from .access import Access
from .core import canonical_org, canonical_person
from .db import Invalid, NotFound
from .queries import _as_of, _touch_date, active_conflicts, last_touch_by_person, org_ref, \
    outbound_view, person_ref, primary_org_id, touch_ref, work_email, zone_sql

BOARD_ROLE = re.compile(r"\bboard\b", re.I)


def _visible_person(conn, pid: int, access: Access | None):
    row = conn.execute("SELECT * FROM crm_people WHERE id = ?", (pid,)).fetchone()
    if row is None or (access is not None and not access.sees_row(row)):
        raise NotFound(f"no person matches {pid}")
    return row


def _tags(value) -> list[str]:
    import json
    try:
        return [str(t).lower() for t in json.loads(value or "[]")]
    except ValueError:
        return []


def audience_of(conn, pid: int) -> str:
    """The person's audience for scheduled notes: their relationship's audience, else derived."""
    rel = conn.execute("SELECT type, audience FROM crm_relationships WHERE person_id = ?", (pid,)).fetchone()
    if rel and rel["audience"]:
        return rel["audience"]
    roles = [r["role"] for r in conn.execute(
        "SELECT role FROM crm_affiliations WHERE person_id = ? AND end_date IS NULL", (pid,))]
    if any(BOARD_ROLE.search(r or "") for r in roles):
        return "board"
    if conn.execute("SELECT 1 FROM crm_affiliations a JOIN crm_relationships r ON r.org_id = a.org_id "
                    "WHERE a.person_id = ? AND a.end_date IS NULL AND r.type = 'sponsor'", (pid,)).fetchone():
        return "sponsor"
    if rel and rel["type"] == "ceo":
        return "ceo"
    return "network"


def _notes_since(conn, pid: int, since, *, unrequested_only: bool) -> list[sqlite3.Row]:
    rows = conn.execute("SELECT * FROM crm_outbound WHERE person_id = ? AND status != 'not_sent' "
                        "ORDER BY prepared_at DESC, id DESC", (pid,)).fetchall()
    out = []
    for r in rows:
        if unrequested_only and r["trigger"] == "request":
            continue
        if timeutil.parse(r["prepared_at"]) >= since:
            out.append(r)
    return out


def can_contact(conn: sqlite3.Connection, config, *, person_id, agent: str | None = None, trigger: str = "event",
                topic: str | None = None, as_of=None, access: Access | None = None) -> dict:
    """Whether an agent may prepare a note to a person today, and every reason when it may not.

    Rules: do_not_contact; the never-draft tag on the person or their org; open conflicts that block
    outreach at their current orgs; the boards-and-sponsors drafting rule; never-draft topics; at most
    one unrequested note per person in comms_cap_days across all agents (trigger 'request', a note the
    owner asked for, is exempt); and for trigger 'cadence', the audience cadence since the last note.
    """
    pid = canonical_person(conn, person_id)
    p = _visible_person(conn, pid, access)
    trigger = (trigger or "event").strip().lower()
    if trigger not in ("cadence", "event", "request"):
        raise Invalid("trigger must be 'cadence', 'event' or 'request'")
    now = timeutil.parse(as_of) if as_of else timeutil.now()
    today = now.date()
    reasons: list[dict] = []
    tag = (config.never_draft_tag or "").lower()

    if p["do_not_contact"]:
        reasons.append({"rule": "do_not_contact", "detail": "the person is marked do_not_contact"})
    if tag and tag in _tags(p["tags"]):
        reasons.append({"rule": "never_draft", "detail": f"the person is tagged {tag!r}"})

    affiliations = conn.execute("SELECT a.org_id, a.role, o.name, o.tags, o.conflict_flag, o.conflict_note "
                                "FROM crm_affiliations a JOIN crm_orgs o ON o.id = a.org_id "
                                "WHERE a.person_id = ? AND a.end_date IS NULL AND o.merged_into_id IS NULL",
                                (pid,)).fetchall()
    for a in affiliations:
        for c in active_conflicts(conn, a["org_id"], today, blocking=("outreach", "all")):
            against = f" against {c['against']['name']}" if c["against"] else ""
            until = f" until {c['until']}" if c["until"] else ""
            reasons.append({"rule": "conflict", "org": a["name"],
                            "detail": f"{a['name']}: {c['kind']}{against}{until}"})
        if a["conflict_flag"]:
            reasons.append({"rule": "conflict", "org": a["name"],
                            "detail": f"{a['name']} is conflict-flagged" + (f": {a['conflict_note']}"
                                                                           if a["conflict_note"] else "")})
        if tag and tag in _tags(a["tags"]):
            reasons.append({"rule": "never_draft", "detail": f"{a['name']} is tagged {tag!r}"})

    audience = audience_of(conn, pid)
    if config.never_draft_boards_and_sponsors and audience in ("board", "sponsor"):
        reasons.append({"rule": "never_draft_boards_and_sponsors",
                        "detail": f"the person is in the {audience} audience; the drafting rules exclude boards "
                                  f"and sponsors until the owner amends them"})
    if topic:
        for t in config.never_draft_topics or []:
            if t and t.lower() in topic.lower():
                reasons.append({"rule": "never_draft_topic", "detail": f"the topic mentions {t!r}"})

    next_allowed: date | None = None
    cap = int(config.comms_cap_days or 0)
    if trigger != "request" and cap > 0:
        recent = _notes_since(conn, pid, now - timedelta(days=cap), unrequested_only=True)
        if recent:
            last = recent[0]
            when = timeutil.parse(last["prepared_at"])
            reasons.append({"rule": "frequency_cap", "detail": f"{last['agent']} prepared a note on "
                            f"{when.date().isoformat()} ({last['status']}); at most one unrequested note per "
                            f"person every {cap} days", "outbound_id": last["id"]})
            next_allowed = (when + timedelta(days=cap)).date()
    cadence = (config.audience_cadence_days or {}).get(audience)
    if trigger == "cadence" and cadence:
        recent = _notes_since(conn, pid, now - timedelta(days=int(cadence)), unrequested_only=False)
        if recent:
            when = timeutil.parse(recent[0]["prepared_at"])
            reasons.append({"rule": "audience_cadence", "detail": f"the {audience} audience gets a scheduled note "
                            f"every {cadence} days; the last was on {when.date().isoformat()}"})
            due = (when + timedelta(days=int(cadence))).date()
            next_allowed = max(next_allowed or due, due)

    hard = {"do_not_contact", "never_draft", "conflict", "never_draft_boards_and_sponsors", "never_draft_topic"}
    blocked_for_good = any(r["rule"] in hard for r in reasons)
    return {
        "person": person_ref(conn, pid), "email": work_email(conn, pid), "allowed": not reasons,
        "reasons": reasons, "agent": agent, "trigger": trigger, "audience": audience,
        "audience_cadence_days": cadence, "cap_days": cap,
        "next_allowed": None if blocked_for_good or not next_allowed else next_allowed.isoformat(),
    }


# --- warm paths ------------------------------------------------------------------------------------

def paths(conn: sqlite3.Connection, *, person_id=None, org_id=None, limit: int = 20, as_of=None,
          access: Access | None = None) -> dict:
    """Warm paths to a person or an org: the people the owner knows there, and the people who can
    introduce them (colleagues, former colleagues, people at linked orgs, people met in the same
    meetings or threads, the referrer), each with the owner's last touch with them."""
    if (person_id is None) == (org_id is None):
        raise Invalid("give a person or an org")
    as_of = _as_of(as_of)
    person_last = last_touch_by_person(conn, access)
    zw, zp = zone_sql("p", access)
    target_pid = canonical_person(conn, person_id) if person_id is not None else None
    if target_pid is not None:
        _visible_person(conn, target_pid, access)
        target_orgs = [r["org_id"] for r in conn.execute(
            "SELECT org_id FROM crm_affiliations WHERE person_id = ? AND end_date IS NULL", (target_pid,))]
    else:
        oid = canonical_org(conn, org_id)
        row = conn.execute("SELECT * FROM crm_orgs WHERE id = ?", (oid,)).fetchone()
        if access is not None and not access.sees_row(row):
            raise NotFound(f"no org matches {org_id}")
        target_orgs = [oid]

    def visible_people(sql: str, params: tuple) -> list[int]:
        return [r["id"] for r in conn.execute(
            f"SELECT DISTINCT p.id FROM crm_people p WHERE p.merged_into_id IS NULL AND {zw} AND p.id IN ({sql})",
            (*zp, *params))]

    at_target = set(target_orgs and visible_people(
        f"SELECT person_id FROM crm_affiliations WHERE end_date IS NULL AND org_id IN "
        f"({','.join('?' for _ in target_orgs)})", tuple(target_orgs)))
    if target_pid is not None:
        at_target.discard(target_pid)

    found: dict[int, dict] = {}

    def add(pid: int, relation: str, through: int | None = None, **evidence) -> None:
        if pid == target_pid:
            return
        entry = found.setdefault(pid, {"relations": []})
        rel = {"relation": relation}
        if through is not None:
            rel["through"] = org_ref(conn, through)
        rel.update({k: v for k, v in evidence.items() if v is not None})
        if rel not in entry["relations"]:
            entry["relations"].append(rel)

    # Colleagues now, and people who used to be at the org.
    for oid in target_orgs:
        for pid in at_target:
            add(pid, "colleague" if target_pid is not None else "works_there", oid)
        for pid in visible_people("SELECT person_id FROM crm_affiliations WHERE org_id = ? AND end_date IS NOT NULL",
                                  (oid,)):
            add(pid, "former_colleague" if target_pid is not None else "used_to_work_there", oid)

    # People at orgs linked to the target org: its PE owner, its portfolio, co-investors, referrers, placements.
    for oid in target_orgs:
        linked: list[tuple[int, str]] = []
        for r in conn.execute("SELECT from_org_id, to_org_id, kind FROM crm_org_links WHERE end_date IS NULL "
                              "AND (from_org_id = ? OR to_org_id = ?) AND to_org_id IS NOT NULL", (oid, oid)):
            other = r["to_org_id"] if r["from_org_id"] == oid else r["from_org_id"]
            label = r["kind"] if r["from_org_id"] == oid else {"owns": "owned_by", "placed_owner": "placed_owner",
                                                                 "refers": "referred_by"}.get(r["kind"], r["kind"])
            linked.append((other, label))
        for r in conn.execute("SELECT owner_org_id FROM crm_relationships WHERE org_id = ? AND owner_org_id IS NOT NULL",
                              (oid,)):
            linked.append((r["owner_org_id"], "owned_by"))
        for other, label in dict.fromkeys(linked):
            for pid in visible_people("SELECT person_id FROM crm_affiliations WHERE org_id = ? AND end_date IS NULL",
                                      (other,)):
                add(pid, f"linked_org:{label}", other)

    # People met in the same meetings or threads as the target.
    targets = [target_pid] if target_pid is not None else sorted(at_target)
    if targets:
        marks = ",".join("?" for _ in targets)
        tw, tp = zone_sql("t", access)
        rows = conn.execute(
            f"SELECT o.person_id AS pid, t.channel, COUNT(DISTINCT t.event_key) AS n, MAX(t.at_ts) AS last_ts "
            f"FROM crm_touches t JOIN crm_touches o ON o.event_key = t.event_key AND o.person_id IS NOT NULL "
            f"AND o.person_id NOT IN ({marks}) WHERE t.person_id IN ({marks}) AND t.channel IN ('meeting', 'email') "
            f"AND {tw} GROUP BY o.person_id, t.channel", (*targets, *targets, *tp)).fetchall()
        allowed = set(visible_people(",".join(str(int(r["pid"])) for r in rows) or "NULL", ()))
        for r in rows:
            if r["pid"] in allowed and r["pid"] not in at_target:
                add(r["pid"], "shared_meetings" if r["channel"] == "meeting" else "shared_threads",
                    shared=r["n"], last_shared=_touch_date(r["last_ts"]))

    # Whoever referred the target.
    if target_pid is not None:
        rel = conn.execute("SELECT referred_by_person_id FROM crm_relationships WHERE person_id = ?",
                           (target_pid,)).fetchone()
    else:
        rel = conn.execute("SELECT referred_by_person_id FROM crm_relationships WHERE org_id = ?",
                           (target_orgs[0],)).fetchone()
    if rel and rel["referred_by_person_id"]:
        add(rel["referred_by_person_id"], "referred_by")

    out = []
    for pid, entry in found.items():
        ref = person_ref(conn, pid)
        if ref is None:
            continue
        lt = person_last.get(pid)
        oid = primary_org_id(conn, pid)
        out.append({"via": ref, "email": work_email(conn, pid), "org": org_ref(conn, oid) if oid else None,
                    "last_touch": _touch_date(lt["at_ts"]) if lt else None,
                    "days_since_last_touch": timeutil.days_since(lt["at_ts"], as_of) if lt else None,
                    "relations": entry["relations"]})
    # Warmest first: people the owner has been in touch with most recently, then those with more links.
    out.sort(key=lambda i: (i["days_since_last_touch"] if i["days_since_last_touch"] is not None else 10**6,
                            -len(i["relations"])))
    target = {"person": person_ref(conn, target_pid)} if target_pid is not None else {"org": org_ref(conn, target_orgs[0])}
    if target_pid is not None:
        lt = person_last.get(target_pid)
        target["last_touch"] = _touch_date(lt["at_ts"]) if lt else None
        target["orgs"] = [org_ref(conn, o) for o in target_orgs]
    return {"target": target, "count": len(out), "paths": out[: max(1, min(int(limit or 20), 200))]}


# --- attribution -----------------------------------------------------------------------------------

def attribution(conn: sqlite3.Connection, config, *, start=None, end=None, agent: str | None = None,
                format: str | None = None, detail: bool = False, window_days: int | None = None,
                access: Access | None = None) -> dict:
    """For notes prepared in a period, by format and agent: prepared, sent, not sent, replies, and the
    meetings and opportunities that followed a sent note within the attribution window."""
    end_d = timeutil.parse_date(end) if end else timeutil.today()
    start_d = timeutil.parse_date(start) if start else end_d - timedelta(days=30)
    if start_d > end_d:
        raise Invalid("start is after end")
    window = int(window_days or config.attribution_window_days or 60)
    where, params = ["1"], []
    if agent:
        where.append("agent = ?")
        params.append(agent)
    if format:
        where.append("format = ?")
        params.append(format)
    rows = conn.execute(f"SELECT * FROM crm_outbound WHERE {' AND '.join(where)} ORDER BY prepared_at, id",
                        params).fetchall()
    groups: dict[tuple[str, str], dict] = {}
    notes = []
    for r in rows:
        prepared = timeutil.parse(r["prepared_at"])
        if not (start_d <= prepared.date() <= end_d):
            continue
        if r["person_id"] is not None and access is not None:
            prow = conn.execute("SELECT * FROM crm_people WHERE id = ?", (r["person_id"],)).fetchone()
            if prow is not None and not access.sees_row(prow):
                continue
        g = groups.setdefault((r["format"], r["agent"]), {
            "format": r["format"], "agent": r["agent"], "prepared": 0, "edited": 0, "sent": 0, "not_sent": 0,
            "replies": 0, "meetings": 0, "opportunities": 0, "won": 0})
        g["prepared"] += 1
        if r["edited"]:
            g["edited"] += 1
        if r["status"] == "not_sent":
            g["not_sent"] += 1
        meeting = None
        opps = []
        sent_ts = None
        if r["status"] == "sent":
            g["sent"] += 1
            sent_touch = conn.execute("SELECT at_ts FROM crm_touches WHERE id = ?", (r["sent_touch_id"],)).fetchone() \
                if r["sent_touch_id"] else None
            sent_ts = sent_touch["at_ts"] if sent_touch else (
                int(timeutil.parse(r["sent_at"]).timestamp()) if r["sent_at"] else int(prepared.timestamp()))
            limit_ts = sent_ts + window * 86400
            if r["reply_touch_id"]:
                g["replies"] += 1
            org_id = r["org_id"] or (primary_org_id(conn, r["person_id"]) if r["person_id"] else None)
            tw, tp = zone_sql("t", access)
            m = conn.execute(f"SELECT id FROM crm_touches t WHERE channel = 'meeting' AND at_ts > ? AND at_ts <= ? "
                             f"AND (person_id = ? OR (person_id IS NULL AND org_id = ?)) AND {tw} "
                             f"ORDER BY at_ts LIMIT 1", (sent_ts, limit_ts, r["person_id"], org_id, *tp)).fetchone()
            if m:
                g["meetings"] += 1
                meeting = m["id"]
            sent_day = timeutil.local_date_of_ts(sent_ts)
            ow, op = zone_sql("x", access)
            opp_rows = conn.execute(
                f"SELECT * FROM crm_opportunities x WHERE {ow} AND ("
                f"x.origin_touch_id IN (?, ?) OR (x.org_id = ? AND x.opened >= ? AND x.opened <= ?))",
                (*op, r["sent_touch_id"] or -1, r["reply_touch_id"] or -1, org_id or -1, sent_day.isoformat(),
                 (sent_day + timedelta(days=window)).isoformat())).fetchall()
            opps = [{"id": o["id"], "offer": o["offer"], "stage": o["stage"], "opened": o["opened"],
                     "value": o["value"]} for o in opp_rows]
            if opps:
                g["opportunities"] += len(opps)
                g["won"] += sum(1 for o in opps if o["stage"] == "won")
        if detail:
            view = outbound_view(conn, r)
            view["meeting_after"] = touch_ref(conn, meeting)
            view["opportunities_after"] = opps
            notes.append(view)
    out_groups = sorted(groups.values(), key=lambda g: (-g["prepared"], g["format"], g["agent"]))
    for g in out_groups:
        g["reply_rate"] = round(g["replies"] / g["sent"], 3) if g["sent"] else None
        g["meeting_rate"] = round(g["meetings"] / g["sent"], 3) if g["sent"] else None
    totals = {k: sum(g[k] for g in out_groups) for k in ("prepared", "edited", "sent", "not_sent", "replies",
                                                          "meetings", "opportunities", "won")}
    result = {"start": start_d.isoformat(), "end": end_d.isoformat(), "window_days": window, "totals": totals,
              "by_format_and_agent": out_groups}
    if detail:
        result["notes"] = notes
    return result
