"""Writes: orgs, people, affiliations, relationships, touches, merges and the review queue.

Every function takes a ``Tx`` so its changes land in the change log under one batch.
"""

from __future__ import annotations

import sqlite3
import uuid
from typing import Iterable

from . import identity as ident
from . import timeutil
from .db import Conflict, Invalid, NotFound, PermissionDenied, Tx, row_to_dict

ORG_KINDS = ("pe_firm", "company", "search_firm", "bank_consultant", "expert_network", "other")
# Relationship types. The last four are for relationships with a person rather than a firm.
PERSON_REL_TYPES = ("ceo", "recruiter", "advisor", "referral")
REL_TYPES = ("sponsor", "client", "portfolio", "prospect", "relationship", "vendor", "channel", *PERSON_REL_TYPES)
REL_TYPE_ORDER = ("sponsor", "client", "portfolio", "ceo", "relationship", "advisor", "referral", "recruiter",
                  "prospect", "channel", "vendor")
AUDIENCES = ("board", "sponsor", "ceo", "network")
TIERS = ("A", "B", "C", "Pass")
STAGES = ("target", "contacted", "meeting", "proposal", "engaged", "dormant")
CHANNELS = ("email", "meeting", "call", "text", "invoice", "other")
DIRECTIONS = ("in", "out", "both")
OPP_STAGES = ("identified", "qualified", "proposal", "won", "lost")
OPP_CLOSED = ("won", "lost")
LINK_KINDS = ("owns", "placed_owner", "co_invests", "invests", "board", "customer", "partner", "service", "diligence",
              "deal_interest", "competes_with", "refers", "other")
CONFLICT_KINDS = ("diligence_target", "past_diligence_subject", "portfolio_competitor", "sponsor_exclusivity", "other")
CONFLICT_BLOCKS = ("outreach", "offers", "all")
OUTBOUND_STATUSES = ("prepared", "edited", "sent", "not_sent")
TRIGGERS = ("cadence", "event", "request")
ZONES = ("yours", "client", "public")
_ZONE_RANK = {"public": 0, "yours": 1, "client": 2}

_UNSET = object()


def slug(value) -> str | None:
    """'Warm intro' -> 'warm_intro', "operator's bench" -> 'operators_bench'."""
    if value is None:
        return None
    import re
    text = re.sub(r"['’]", "", str(value).strip().lower())
    return re.sub(r"[^a-z0-9]+", "_", text).strip("_") or None


def zone_values(x, zone: str | None, zone_org_id=None) -> dict:
    """The zone columns for a write, or {} when neither is given. A client zone needs its client org."""
    if zone is None and zone_org_id is None:
        return {}
    zone = zone or ("client" if zone_org_id is not None else "yours")
    _check(zone, ZONES, "zone")
    if zone == "client":
        if zone_org_id is None:
            raise Invalid("a client-zone record needs zone_client: the client org it belongs to")
        return {"zone": "client", "zone_org_id": canonical_org(x, zone_org_id)}
    return {"zone": zone, "zone_org_id": None}


def _stricter_zone(a: dict, b: dict) -> dict:
    """The zone of a merged record: the more restricted of the two."""
    za, zb = a.get("zone") or "yours", b.get("zone") or "yours"
    if _ZONE_RANK[zb] > _ZONE_RANK[za]:
        return {"zone": zb, "zone_org_id": b.get("zone_org_id")}
    return {}


def _c(x) -> sqlite3.Connection:
    return x.conn if isinstance(x, Tx) else x


def _uniq(values: Iterable) -> list:
    out = []
    for v in values:
        if v is not None and v != "" and v not in out:
            out.append(v)
    return out


def _check(value, allowed: tuple, what: str):
    if value is not None and value not in allowed:
        raise Invalid(f"{what} must be one of {list(allowed)}, not {value!r}")
    return value


def _norm_tier(value):
    if value is None:
        return None
    text = str(value).strip()
    if text.lower() == "pass":
        return "Pass"
    return text.upper()


def _cfg(tx: Tx):
    return tx.crm.config


# --- canonical ids and lookups -----------------------------------------------------------

def canonical(x, table: str, rid) -> int:
    conn = _c(x)
    try:
        rid = int(rid)
    except (TypeError, ValueError):
        raise Invalid(f"{table} id must be a number, not {rid!r}")
    for _ in range(50):
        row = conn.execute(f"SELECT id, merged_into_id FROM {table} WHERE id = ?", (rid,)).fetchone()
        if row is None:
            raise NotFound(f"{'person' if table == 'crm_people' else 'org'} {rid} not found")
        if row["merged_into_id"] is None:
            return row["id"]
        rid = row["merged_into_id"]
    raise Conflict(f"merge chain too long at {table} {rid}")


def canonical_person(x, pid) -> int:
    return canonical(x, "crm_people", pid)


def canonical_org(x, oid) -> int:
    return canonical(x, "crm_orgs", oid)


def find_person_by_email(x, email: str | None) -> int | None:
    email = ident.normalize_email(email)
    if not email:
        return None
    row = _c(x).execute("SELECT person_id FROM crm_person_emails WHERE email = ?", (email,)).fetchone()
    return canonical_person(x, row["person_id"]) if row else None


def find_person_by_phone(x, phone: str | None) -> int | None:
    phone = ident.normalize_phone(phone)
    if not phone:
        return None
    row = _c(x).execute("SELECT person_id FROM crm_person_phones WHERE phone = ?", (phone,)).fetchone()
    return canonical_person(x, row["person_id"]) if row else None


def find_org_by_domain(x, domain: str | None) -> int | None:
    domain = ident.normalize_domain(domain)
    if not domain:
        return None
    # The exact domain first (an org given a subdomain on purpose), then the main domain it belongs to.
    for d in _uniq([domain, ident.org_domain(domain)]):
        row = _c(x).execute("SELECT org_id FROM crm_org_domains WHERE domain = ?", (d,)).fetchone()
        if row:
            return canonical_org(x, row["org_id"])
    return None


def find_orgs_by_name(x, name: str | None) -> list[int]:
    key = ident.org_name_key(name)
    if not key:
        return []
    import json
    out = []
    for row in _c(x).execute("SELECT id, name, aliases FROM crm_orgs WHERE merged_into_id IS NULL"):
        names = [row["name"]]
        try:
            names += json.loads(row["aliases"] or "[]")
        except ValueError:
            pass
        if any(ident.org_name_key(n) == key for n in names):
            out.append(row["id"])
    return out


def find_org(x, *, org_id=None, name: str | None = None, domain: str | None = None) -> int | None:
    if org_id is not None:
        return canonical_org(x, org_id)
    if domain:
        oid = find_org_by_domain(x, domain)
        if oid:
            return oid
    if name:
        ids = find_orgs_by_name(x, name)
        if len(ids) == 1:
            return ids[0]
        if len(ids) > 1:
            raise Conflict(f"{len(ids)} orgs are named {name!r} (ids {ids}); pass org_id")
    return None


def org_domains(x, oid: int) -> list[str]:
    return [r["domain"] for r in _c(x).execute(
        "SELECT domain FROM crm_org_domains WHERE org_id = ? ORDER BY id", (oid,))]


def person_org_for_email(x, email: str | None) -> int | None:
    domain = ident.email_domain(email)
    return find_org_by_domain(x, domain) if domain else None


def primary_org(x, pid: int) -> int | None:
    row = _c(x).execute(
        "SELECT org_id FROM crm_affiliations WHERE person_id = ? AND end_date IS NULL "
        "ORDER BY is_primary DESC, id LIMIT 1", (pid,)).fetchone()
    return canonical_org(x, row["org_id"]) if row else None


def _skip_domain(tx: Tx, domain: str | None) -> bool:
    cfg = _cfg(tx)
    return (not domain or ident.is_webmail(domain, cfg.extra_webmail_domains)
            or domain in cfg.internal_domains or ident.domain_in(domain, cfg.ignored_domains))


# --- orgs ------------------------------------------------------------------------------------

def ensure_org_for_domain(tx: Tx, domain: str | None, *, source: str, source_ref: str = "") -> int | None:
    """The org that owns a domain, created as kind 'other' when the domain is new.

    A new org gets the main domain (emails.vendor.com gives vendor.com). Webmail, the owner's internal
    domains and ignored domains never create an org.
    """
    domain = ident.normalize_domain(domain)
    if _skip_domain(tx, domain):
        return None
    existing = find_org_by_domain(tx, domain)
    if existing:
        return existing
    main = ident.org_domain(domain)
    ents = tx.crm.entities
    info = ents.engagement_info(domain) or ents.engagement_info(main) or {}
    entity_id = info.get("entity_id") or ents.match(domains=_uniq([domain, main]))
    if entity_id:
        row = tx.one("SELECT id FROM crm_orgs WHERE entity_id = ? AND merged_into_id IS NULL", (entity_id,))
        if row:
            _add_domain(tx, row["id"], main)
            return row["id"]
    kind = ident.map_org_kind(ents.entity_kind(entity_id)) if entity_id else None
    oid = tx.insert("crm_orgs", {
        "name": info.get("name") or ents.entity_name(entity_id) or ident.org_name_from_domain(main),
        "kind": kind or "other",
        "suggested_kind": info.get("suggested_type"),
        "entity_id": entity_id,
    })
    _add_domain(tx, oid, main)
    tx.add_source("org", oid, source, source_ref)
    return oid


def _add_domain(tx: Tx, oid: int, domain: str) -> None:
    tx.insert("crm_org_domains", {"domain": domain, "org_id": oid})
    # Touches recorded before the domain had an org pick it up now, its subdomains' included.
    for row in tx.all("SELECT id FROM crm_touches WHERE org_id IS NULL AND (via LIKE ? OR via LIKE ?)",
                      (f"%@{domain}", f"%@%.{domain}")):
        tx.update("crm_touches", row["id"], {"org_id": oid})


def _looks_like_placeholder(org: dict, domains: list[str]) -> bool:
    name = (org.get("name") or "").strip().lower()
    return name in domains or (" " not in name and "." in name)


def upsert_org(tx: Tx, *, org_id=None, name: str | None = None, kind: str | None = None,
               domains: list[str] | None = None, website: str | None = None, entity_id=None,
               segment: str | None = None, hq: str | None = None, aliases: list[str] | None = None,
               tags: list[str] | None = None, notes: str | None = None, conflict_flag: bool | None = None,
               conflict_note: str | None = None, billing_emails: list[str] | None = None,
               suggested_kind: str | None = None, category: str | None = None, clear: Iterable[str] = (),
               create: bool = True, zone: str | None = None, zone_org_id=None, links: list[dict] | None = None,
               source: str = "manual", source_ref: str = "") -> dict:
    """Create or update an org. Matches an existing org by id, then domain, then name.

    category: a crm_categories key, which puts the org on the network map.
    links: facts to other orgs, each {to_org_id, kind, label?, start_date?, end_date?, remove?}."""
    _check(kind, ORG_KINDS, "kind")
    category = check_category(tx, category)
    zv = zone_values(tx, zone, zone_org_id)
    clear = set(clear or ())
    doms = _uniq(ident.normalize_domain(d) for d in (domains or []))
    if website and ident.normalize_domain(website):
        doms = _uniq([*doms, ident.normalize_domain(website)])
    doms = [d for d in doms if not _skip_domain(tx, d)]

    oid, matched_by = None, None
    if org_id is not None:
        oid, matched_by = canonical_org(tx, org_id), "id"
    else:
        for d in doms:
            oid = find_org_by_domain(tx, d)
            if oid:
                matched_by = "domain"
                break
        if not oid and name:
            ids = find_orgs_by_name(tx, name)
            if len(ids) > 1:
                raise Conflict(f"{len(ids)} orgs match the name {name!r} (ids {ids}); pass org_id")
            if ids:
                oid, matched_by = ids[0], "name"
        if not oid and entity_id is not None:
            row = tx.one("SELECT id FROM crm_orgs WHERE entity_id = ? AND merged_into_id IS NULL", (entity_id,))
            if row:
                oid, matched_by = row["id"], "entity"

    created = False
    if not oid:
        if not create:
            raise NotFound(f"no org matches {name or doms}")
        if not name and not doms:
            raise Invalid("an org needs a name or a domain")
        oid = tx.insert("crm_orgs", {"name": (name or doms[0]).strip(), "kind": kind or "other", **zv})
        created = True

    org = tx.get("crm_orgs", oid)
    updates: dict = {}
    if name and name.strip() != org["name"]:
        if created or matched_by == "id" or _looks_like_placeholder(org, doms + org_domains(tx, oid)):
            updates["name"] = name.strip()
            if not _looks_like_placeholder(org, doms + org_domains(tx, oid)) and not created:
                updates["aliases"] = _uniq([*org["aliases"], org["name"]])
        elif ident.org_name_key(name) != ident.org_name_key(org["name"]):
            updates["aliases"] = _uniq([*org["aliases"], name.strip()])
    if kind and kind != org["kind"]:
        updates["kind"] = kind
    for key, value in (("website", website), ("segment", segment), ("hq", hq), ("notes", notes),
                       ("suggested_kind", suggested_kind), ("category", category)):
        if value is not None and value != org[key]:
            updates[key] = value
    if entity_id is not None:
        updates["entity_id"] = int(entity_id)
    if aliases:
        updates["aliases"] = _uniq([*(updates.get("aliases") or org["aliases"]), *aliases])
    if tags:
        updates["tags"] = _uniq([*org["tags"], *tags])
    if billing_emails:
        updates["billing_emails"] = _uniq([*org["billing_emails"],
                                           *(ident.normalize_email(e) for e in billing_emails)])
    if conflict_note is not None:
        updates["conflict_note"] = conflict_note
        if conflict_flag is None:
            conflict_flag = True
    if conflict_flag is not None:
        updates["conflict_flag"] = int(bool(conflict_flag))
    for field in clear:
        if field in ("aliases", "tags", "billing_emails"):
            updates[field] = []
        elif field in ("website", "segment", "hq", "notes", "conflict_note", "entity_id", "suggested_kind",
                       "category"):
            updates[field] = None
        elif field == "conflict_flag":
            updates[field] = 0
        else:
            raise Invalid(f"cannot clear {field!r} on an org")
    if zv and not created:
        if zv.get("zone_org_id") == oid:
            raise Invalid("an org cannot be its own client zone")
        updates.update(zv)
    if updates:
        tx.update("crm_orgs", oid, updates)

    domain_conflicts = []
    for d in doms:
        owner = find_org_by_domain(tx, d)
        if owner is None:
            _add_domain(tx, oid, d)
        elif owner != oid:
            other = tx.get("crm_orgs", owner)
            domain_conflicts.append({"domain": d, "org_id": owner, "org_name": other["name"]})

    org = tx.get("crm_orgs", oid)
    if org["entity_id"] is None and "entity_id" not in clear:
        match = tx.crm.entities.match(org["name"], org_domains(tx, oid))
        if match is not None:
            tx.update("crm_orgs", oid, {"entity_id": match})
    for link in links or []:
        if not isinstance(link, dict) or (link.get("to_org_id") is None and not link.get("label")):
            raise Invalid("each link needs to_org_id (or a label) and a kind")
        if link.get("remove"):
            remove_org_link(tx, oid, link.get("to_org_id"), kind=link.get("kind") or "other", label=link.get("label"))
        else:
            add_org_link(tx, oid, link.get("to_org_id"), kind=link.get("kind") or "other", label=link.get("label"),
                         start_date=link.get("start_date"), end_date=link.get("end_date"), source=source)
    tx.add_source("org", oid, source, source_ref)
    return {"org_id": oid, "created": created, "matched_by": matched_by, "domain_conflicts": domain_conflicts}


# --- people ------------------------------------------------------------------------------------

def _guard_dnc(tx: Tx, person: dict, strict: bool) -> bool:
    """True when the caller may change this person. Automated callers may not change do_not_contact people."""
    if not person["do_not_contact"] or tx.is_human:
        return True
    if strict:
        raise PermissionDenied(
            f"person {person['id']} is marked do_not_contact; only a human caller can change it")
    return False


def _set_name(tx: Tx, person: dict, name: str | None, source: str) -> bool:
    name = ident.clean_display_name(name)
    if not name:
        return False
    quality = ident.name_quality(name, source)
    current = person.get("full_name")
    if current == name:
        return False
    if quality > person["name_quality"] or (source == "manual" and tx.is_human) or not current:
        tx.update("crm_people", person["id"], {"full_name": name, "name_quality": quality, "name_source": source})
        person.update(full_name=name, name_quality=quality, name_source=source)
        return True
    return False


def add_email(tx: Tx, pid: int, email: str, *, source: str, source_ref: str = "") -> str:
    email = ident.normalize_email(email)
    if not email:
        return "invalid"
    owner = find_person_by_email(tx, email)
    if owner == pid:
        return "exists"
    if owner is not None:
        return "conflict"
    domain = ident.split_email(email)[1]
    kind = "personal" if ident.is_webmail(domain, _cfg(tx).extra_webmail_domains) else "work"
    row_id = tx.insert("crm_person_emails", {"email": email, "person_id": pid, "kind": kind})
    tx.add_source("person", pid, source, source_ref, field=f"email:{email}")
    return "added" if row_id else "exists"


def add_phone(tx: Tx, pid: int, phone: str, *, source: str, source_ref: str = "", kind: str = "mobile") -> str:
    phone = ident.normalize_phone(phone)
    if not phone:
        return "invalid"
    owner = find_person_by_phone(tx, phone)
    if owner == pid:
        return "exists"
    if owner is not None:
        queue_review(tx, "person", owner, pid, "phone_shared", {"phone": phone})
        return "conflict"
    tx.insert("crm_person_phones", {"phone": phone, "person_id": pid, "kind": kind or "mobile"})
    tx.add_source("person", pid, source, source_ref, field=f"phone:{phone}")
    return "added"


def ensure_affiliation(tx: Tx, pid: int, oid: int, *, role: str | None = None, is_primary: bool | None = None,
                       start_date: str | None = None, end_date: str | None = None,
                       source: str, source_ref: str = "") -> int:
    pid, oid = canonical_person(tx, pid), canonical_org(tx, oid)
    role = (role or "").strip()
    rows = [row_to_dict(r) for r in tx.all(
        "SELECT * FROM crm_affiliations WHERE person_id = ? AND org_id = ? ORDER BY id", (pid, oid))]
    target = next((r for r in rows if r["role"] == role), None)
    if target is None and role:
        target = next((r for r in rows if r["role"] == "" and r["end_date"] is None), None)
    if target is None and not role:
        target = next((r for r in rows if r["end_date"] is None), None) or (rows[-1] if rows else None)
    has_primary = tx.one(
        "SELECT id FROM crm_affiliations WHERE person_id = ? AND is_primary = 1 AND end_date IS NULL", (pid,))
    if target:
        aid = target["id"]
        updates = {}
        if role and target["role"] != role:
            updates["role"] = role
        if is_primary is not None:
            updates["is_primary"] = int(is_primary)
        if start_date is not None:
            updates["start_date"] = start_date
        if end_date is not None:
            updates["end_date"] = end_date or None
        if updates:
            tx.update("crm_affiliations", aid, updates)
    else:
        aid = tx.insert("crm_affiliations", {
            "person_id": pid, "org_id": oid, "role": role,
            "is_primary": int(is_primary if is_primary is not None else (has_primary is None and not end_date)),
            "start_date": start_date, "end_date": end_date,
        })
    if is_primary:
        for r in tx.all("SELECT id FROM crm_affiliations WHERE person_id = ? AND is_primary = 1 AND id != ?",
                        (pid, aid)):
            tx.update("crm_affiliations", r["id"], {"is_primary": 0})
    tx.add_source("affiliation", aid, source, source_ref)
    return aid


def _people_at(tx: Tx, domains: list[str], org_ids: list[int]) -> dict[int, str | None]:
    """People with an email at one of the domains, or an active affiliation to one of the orgs."""
    found: dict[int, str | None] = {}
    for d in domains:
        for r in tx.all("SELECT DISTINCT person_id FROM crm_person_emails WHERE email LIKE ?", (f"%@{d}",)):
            found[canonical_person(tx, r["person_id"])] = None
        oid = find_org_by_domain(tx, d)
        if oid:
            org_ids = [*org_ids, oid]
    for oid in _uniq(org_ids):
        for r in tx.all("SELECT person_id FROM crm_affiliations WHERE org_id = ? AND end_date IS NULL", (oid,)):
            found[canonical_person(tx, r["person_id"])] = None
    for pid in found:
        row = tx.one("SELECT full_name FROM crm_people WHERE id = ?", (pid,))
        found[pid] = row["full_name"] if row else None
    return found


def resolve_person(tx: Tx, *, emails: Iterable[str] = (), name: str | None = None, name_source: str = "mail",
                   phones: Iterable[str] = (), org_id=None, title: str | None = None, role: str | None = None,
                   create: bool = True, strict_dnc: bool = False, source: str, source_ref: str = "") -> dict:
    """Find or create the person behind some emails and a name, applying the identity rules.

    Returns person_id (None when not found and create is False), whether it was created, how it
    was matched, merges made, review items queued, and whether do_not_contact blocked changes.
    """
    cfg = _cfg(tx)
    result = {"person_id": None, "created": False, "matched_by": None, "merged": [], "review": [],
              "dnc_blocked": False, "ignored_addresses": []}
    clean_emails = []
    for raw in emails or ():
        e = ident.normalize_email(raw)
        if not e or e in cfg.owner_emails:
            continue
        kind = ident.classify_address(e, name, extra_role_localparts=cfg.extra_role_localparts)
        if kind != "person":
            result["ignored_addresses"].append({"email": e, "kind": kind})
            continue
        clean_emails.append(e)
    clean_emails = _uniq(clean_emails)
    name = ident.clean_display_name(name)
    if not name and clean_emails:
        guess = ident.name_from_local_part(clean_emails[0])
        if guess:
            name, name_source = guess, "local_part"
    org_hint = canonical_org(tx, org_id) if org_id is not None else None
    work_domains = _uniq(ident.split_email(e)[1] for e in clean_emails
                         if not ident.is_webmail(ident.split_email(e)[1], cfg.extra_webmail_domains))

    pid = None
    # Rule 1: exact email match. Several matches mean one person: merge them.
    found = _uniq(find_person_by_email(tx, e) for e in clean_emails)
    if found:
        found.sort()
        pid = found[0]
        result["matched_by"] = "email"
        for other in found[1:]:
            pa, pb = tx.get("crm_people", pid), tx.get("crm_people", other)
            if (pa["do_not_contact"] or pb["do_not_contact"]) and not tx.is_human:
                rid = queue_review(tx, "person", pid, other, "exact_email_dnc", {"emails": clean_emails})
                if rid:
                    result["review"].append(rid)
                continue
            merge_people(tx, pid, other, reason="exact_email", by="rule:exact_email")
            result["merged"].append(other)

    # Rule 2: same domain and same normalized name.
    if pid is None and name and ident.name_parts(name) and (work_domains or org_hint):
        cands = _people_at(tx, work_domains, [org_hint] if org_hint else [])
        matches = {p: ident.names_match(name, n) for p, n in cands.items()}
        matches = {p: m for p, m in matches.items() if m}
        exact = [p for p, m in matches.items() if m == "exact"]
        if len(matches) == 1:
            pid = next(iter(matches))
            result["matched_by"] = "domain_name" if matches[pid] == "exact" else "domain_initial"
        elif len(exact) == 1:
            pid = exact[0]
            result["matched_by"] = "domain_name"
        elif len(matches) > 1:
            result["ambiguous"] = sorted(matches)

    if pid is None:
        if not create:
            return result
        if not clean_emails and not name:
            if result["ignored_addresses"]:
                return result
            raise Invalid("a person needs an email or a name")
        pid = tx.insert("crm_people", {
            "full_name": name, "name_quality": ident.name_quality(name, name_source) if name else 0,
            "name_source": name_source if name else None,
        })
        result["created"] = True
        # Rule 4: the same full name elsewhere is a review item, never a merge.
        others = {p: "ambiguous_name_at_domain" for p in result.pop("ambiguous", [])}
        parts = ident.name_parts(name) if name and name_source != "local_part" else None
        if parts and len(parts[0]) > 1:
            for r in tx.all("SELECT id, full_name FROM crm_people WHERE merged_into_id IS NULL AND id != ? "
                            "AND full_name LIKE ?", (pid, f"%{parts[1][:20]}%")):
                if ident.names_match(name, r["full_name"]) == "exact":
                    others.setdefault(r["id"], "same_name_different_domain")
        for other, why in sorted(others.items()):
            rid = queue_review(tx, "person", other, pid, why, {"name": name, "emails": clean_emails})
            if rid:
                result["review"].append(rid)
    result.pop("ambiguous", None)
    result["person_id"] = pid

    person = tx.get("crm_people", pid)
    if not _guard_dnc(tx, person, strict_dnc):
        result["dnc_blocked"] = True
        tx.add_source("person", pid, source, source_ref)
        return result
    for e in clean_emails:
        status = add_email(tx, pid, e, source=source, source_ref=source_ref)
        if status == "conflict":
            other = find_person_by_email(tx, e)
            rid = queue_review(tx, "person", other, pid, "email_owned_by_other", {"email": e})
            if rid:
                result["review"].append(rid)
    if name and not result["created"]:
        _set_name(tx, person, name, name_source)
    if title and (tx.is_human or not person["title"]):
        tx.update("crm_people", pid, {"title": title})
    for ph in phones or ():
        add_phone(tx, pid, ph, source=source, source_ref=source_ref)
    for d in work_domains:
        oid = ensure_org_for_domain(tx, d, source=source, source_ref=source_ref)
        if oid and oid != org_hint:
            ensure_affiliation(tx, pid, oid, source=source, source_ref=source_ref)
    if org_hint:
        ensure_affiliation(tx, pid, org_hint, role=role, source=source, source_ref=source_ref)
    tx.add_source("person", pid, source, source_ref)
    return result


def upsert_person(tx: Tx, *, person_id=None, full_name: str | None = None, emails: list[str] | None = None,
                  phones: list[str] | None = None, title: str | None = None, linkedin: str | None = None,
                  notes: str | None = None, tags: list[str] | None = None, do_not_contact: bool | None = None,
                  org_id=None, org_domain: str | None = None, org_name: str | None = None,
                  role: str | None = None, is_primary: bool | None = None, start_date: str | None = None,
                  end_date: str | None = None, clear: Iterable[str] = (), name_source: str | None = None,
                  category: str | None = None, zone: str | None = None, zone_org_id=None,
                  source: str | None = None, source_ref: str = "") -> dict:
    """Create or update a person and, optionally, an affiliation. Runs the identity rules first.

    category: a crm_categories key, for a person shown on the network map as a node of their own."""
    zv = zone_values(tx, zone, zone_org_id)
    category = check_category(tx, category)
    source = source or ("manual" if tx.is_human else "agent")
    name_source = name_source or ("manual" if tx.is_human else "agent")
    clear = set(clear or ())
    oid = None
    if org_id is not None or org_domain or org_name:
        oid = find_org(tx, org_id=org_id, domain=org_domain, name=org_name)
        if oid is None and org_domain:
            oid = ensure_org_for_domain(tx, org_domain, source=source, source_ref=source_ref)
        if oid is None and org_name:
            oid = upsert_org(tx, name=org_name, source=source, source_ref=source_ref)["org_id"]
        if oid is None:
            raise NotFound(f"no org matches {org_id or org_domain or org_name}")

    for e in emails or ():
        e2 = ident.normalize_email(e)
        if not e2:
            raise Invalid(f"{e!r} is not an email address")
        kind = ident.classify_address(e2, full_name, extra_role_localparts=_cfg(tx).extra_role_localparts)
        if kind == "ap":
            raise Invalid(f"{e2} is an accounts-payable mailbox: add it to the org's billing_emails instead")
        if kind in ("role", "bot"):
            raise Invalid(f"{e2} looks like a {kind} mailbox, not a person")

    if person_id is not None:
        pid = canonical_person(tx, person_id)
        res = {"person_id": pid, "created": False, "matched_by": "id", "merged": [], "review": [],
               "dnc_blocked": False}
        person = tx.get("crm_people", pid)
        _guard_dnc(tx, person, strict=True)
        for e in emails or ():
            if add_email(tx, pid, e, source=source, source_ref=source_ref) == "conflict":
                raise Conflict(f"{e} belongs to person {find_person_by_email(tx, e)}; merge the two with "
                               f"crm_review_queue action 'merge' if they are the same person")
        if full_name:
            _set_name(tx, person, full_name, name_source)
        for ph in phones or ():
            add_phone(tx, pid, ph, source=source, source_ref=source_ref)
    else:
        res = resolve_person(tx, emails=emails or (), name=full_name, name_source=name_source,
                             phones=phones or (), org_id=oid, role=role, strict_dnc=True,
                             source=source, source_ref=source_ref)
        pid = res["person_id"]
        if pid is None:
            raise Invalid(f"no person created: {res['ignored_addresses']}")
        person = tx.get("crm_people", pid)
        if full_name and not res["created"]:
            _set_name(tx, person, full_name, name_source)

    person = tx.get("crm_people", pid)
    updates = {}
    if title is not None:
        updates["title"] = title
    if linkedin is not None:
        updates["linkedin"] = linkedin
    if notes is not None:
        updates["notes"] = notes
    if category is not None:
        updates["category"] = category
    if tags:
        updates["tags"] = _uniq([*person["tags"], *tags])
    if do_not_contact is not None:
        if not tx.is_human and person["do_not_contact"] and not do_not_contact:
            raise PermissionDenied("only a human caller can lift do_not_contact")
        updates["do_not_contact"] = int(bool(do_not_contact))
    for field in clear:
        if field == "tags":
            updates["tags"] = []
        elif field in ("title", "linkedin", "notes", "category"):
            updates[field] = None
        else:
            raise Invalid(f"cannot clear {field!r} on a person")
    updates.update(zv)
    if updates:
        _guard_dnc(tx, person, strict=True)
        tx.update("crm_people", pid, updates)
    if oid is not None and (role is not None or is_primary is not None or start_date or end_date
                            or person_id is not None):
        ensure_affiliation(tx, pid, oid, role=role, is_primary=is_primary, start_date=start_date,
                           end_date=end_date, source=source, source_ref=source_ref)
    tx.add_source("person", pid, source, source_ref)
    return res


# --- relationships ---------------------------------------------------------------------------

def default_cadence(tx: Tx, rel_type: str, tier: str | None) -> int | None:
    cfg = _cfg(tx)
    if rel_type == "prospect":
        return cfg.prospect_ab_cadence_days if tier in ("A", "B") else None
    if rel_type in PERSON_REL_TYPES:
        return cfg.cadence_days.get(rel_type, cfg.cadence_days.get("relationship"))
    return cfg.cadence_days.get(rel_type)


def default_audience(rel_type: str, *, person: bool) -> str | None:
    if rel_type in ("sponsor", "ceo"):
        return rel_type
    return "network" if person else None


def _touch_id(tx: Tx, touch_id) -> int | None:
    if touch_id is None:
        return None
    row = tx.one("SELECT id FROM crm_touches WHERE id = ?", (int(touch_id),))
    if row is None:
        raise NotFound(f"touch {touch_id} not found")
    return row["id"]


def record_stage_change(tx: Tx, record_type: str, record_id: int, old: str | None, new: str | None,
                        cause_touch_id=None) -> int | None:
    """One row of crm_stage_history: who moved a relationship or opportunity, when, and the touch that did it."""
    if old == new:
        return None
    return tx.insert("crm_stage_history", {
        "record_type": record_type, "record_id": record_id, "from_stage": old, "to_stage": new,
        "at": timeutil.now_iso(), "by": tx.caller, "cause_touch_id": _touch_id(tx, cause_touch_id)})


def _relationship_row(tx: Tx, *, org_id: int | None = None, person_id: int | None = None) -> dict | None:
    if org_id is not None:
        return row_to_dict(tx.one("SELECT * FROM crm_relationships WHERE org_id = ?", (org_id,)))
    return row_to_dict(tx.one("SELECT * FROM crm_relationships WHERE person_id = ?", (person_id,)))


def set_relationship(tx: Tx, org_id=None, *, person_id=None, type: str | None = None, tier: str | None = None,
                     stage: str | None = None, cadence_days: int | None = None, next_step: str | None = None,
                     next_step_due: str | None = None, put_off_until: str | None = None, owner_org_id=None,
                     audience: str | None = None,
                     referred_by_person_id=None, conflict_flag: bool | None = None,
                     conflict_note: str | None = None, qb_customer_ids: list[str] | None = None,
                     notes: str | None = None, cause_touch_id=None, clear: Iterable[str] = (),
                     source: str = "manual", source_ref: str = "") -> dict:
    """Create or update the owner's relationship to an org, or to a person (an advised CEO, a referral
    source). Creating one needs a type. Every stage change is written to crm_stage_history."""
    if (org_id is None) == (person_id is None):
        raise Invalid("give org_id or person_id: a relationship is with an org or with a person")
    oid = canonical_org(tx, org_id) if org_id is not None else None
    pid = canonical_person(tx, person_id) if person_id is not None else None
    tier = _norm_tier(tier)
    type = slug(type) if type else None
    audience = slug(audience) if audience else None
    _check(type, REL_TYPES, "type")
    _check(tier, TIERS, "tier")
    _check(stage, STAGES, "stage")
    _check(audience, AUDIENCES, "audience")
    clear = set(clear or ())
    if pid is not None:
        if owner_org_id is not None or qb_customer_ids or conflict_flag is not None or conflict_note is not None:
            raise Invalid("owner_org_id, qb_customer_ids and conflicts belong on org relationships, not people")
        _guard_dnc(tx, tx.get("crm_people", pid), strict=True)
    elif type in PERSON_REL_TYPES:
        raise Invalid(f"type {type!r} is for a relationship with a person: pass person_id")
    if cadence_days is not None:
        cadence_days = int(cadence_days)
        if cadence_days <= 0:
            raise Invalid("cadence_days must be positive; use clear=['cadence_days'] for none")
    if next_step_due is not None:
        next_step_due = timeutil.parse_date(next_step_due).isoformat()
    if put_off_until is not None:
        put_off_until = timeutil.parse_date(put_off_until).isoformat()
        if put_off_until <= timeutil.today().isoformat():
            raise Invalid("put_off_until must be after today; use clear=['put_off_until'] to bring it back")
    owner = None
    if owner_org_id is not None:
        owner = canonical_org(tx, owner_org_id)
        if owner == oid:
            raise Invalid("an org cannot own itself")
    referrer = None
    if referred_by_person_id is not None:
        referrer = canonical_person(tx, referred_by_person_id)
        if referrer == pid:
            raise Invalid("a person cannot refer themselves")

    if oid is not None and (conflict_flag is not None or conflict_note is not None):
        upsert_org(tx, org_id=oid, conflict_flag=conflict_flag, conflict_note=conflict_note,
                   source=source, source_ref=source_ref)

    rel = _relationship_row(tx, org_id=oid, person_id=pid)
    key = {"org_id": oid} if oid is not None else {"person_id": pid}
    if rel is None:
        if type is None:
            if conflict_flag is not None or conflict_note is not None:
                return {**key, "relationship_id": None, "created": False}
            raise Invalid("type is required to create a relationship")
        values = {
            "org_id": oid, "person_id": pid, "type": type, "tier": tier, "stage": stage,
            "cadence_days": cadence_days if cadence_days is not None or "cadence_days" in clear
            else default_cadence(tx, type, tier),
            "next_step": next_step, "next_step_due": next_step_due, "put_off_until": put_off_until,
            "owner_org_id": owner,
            "audience": audience or default_audience(type, person=pid is not None),
            "referred_by_person_id": referrer,
            "qb_customer_ids": _uniq(str(q) for q in (qb_customer_ids or [])), "notes": notes,
        }
        rid = tx.insert("crm_relationships", values)
        if stage:
            record_stage_change(tx, "relationship", rid, None, stage, cause_touch_id)
        if owner is not None:
            add_org_link(tx, owner, oid, kind="owns", source=source)
        tx.add_source("relationship", rid, source, source_ref)
        return {**key, "relationship_id": rid, "created": True}

    updates: dict = {}
    for k, value in (("type", type), ("tier", tier), ("stage", stage), ("cadence_days", cadence_days),
                     ("next_step", next_step), ("next_step_due", next_step_due),
                     ("put_off_until", put_off_until), ("owner_org_id", owner),
                     ("audience", audience), ("referred_by_person_id", referrer), ("notes", notes)):
        if value is not None:
            updates[k] = value
    new_type = updates.get("type", rel["type"])
    new_tier = updates.get("tier", rel["tier"])
    if cadence_days is None and "cadence_days" not in clear:
        old_default = default_cadence(tx, rel["type"], rel["tier"])
        if rel["cadence_days"] == old_default and (new_type, new_tier) != (rel["type"], rel["tier"]):
            updates["cadence_days"] = default_cadence(tx, new_type, new_tier)
    if qb_customer_ids:
        updates["qb_customer_ids"] = _uniq([*rel["qb_customer_ids"], *(str(q) for q in qb_customer_ids)])
    for field in clear:
        if field == "qb_customer_ids":
            updates[field] = []
        elif field in ("tier", "stage", "cadence_days", "next_step", "next_step_due", "put_off_until", "owner_org_id",
                       "notes", "audience", "referred_by_person_id"):
            updates[field] = None
        elif field in ("conflict_flag", "conflict_note") and oid is not None:
            upsert_org(tx, org_id=oid, clear=[field], source=source, source_ref=source_ref)
        else:
            raise Invalid(f"cannot clear {field!r} on a relationship")
    if updates:
        tx.update("crm_relationships", rel["id"], updates)
    if "stage" in updates:
        record_stage_change(tx, "relationship", rel["id"], rel["stage"], updates["stage"], cause_touch_id)
    if "owner_org_id" in updates and updates["owner_org_id"] != rel["owner_org_id"]:
        if rel["owner_org_id"] is not None:
            end_org_link(tx, rel["owner_org_id"], oid, kind="owns")
        if updates["owner_org_id"] is not None:
            add_org_link(tx, updates["owner_org_id"], oid, kind="owns", source=source)
    tx.add_source("relationship", rel["id"], source, source_ref)
    return {**key, "relationship_id": rel["id"], "created": False}


# --- org links ---------------------------------------------------------------------------------

def _find_link(tx: Tx, from_org_id: int, to_org_id: int | None, kind: str, label: str | None) -> dict | None:
    if to_org_id is not None:
        row = tx.one("SELECT * FROM crm_org_links WHERE from_org_id = ? AND to_org_id = ? AND kind = ?",
                     (from_org_id, to_org_id, kind))
    else:
        row = tx.one("SELECT * FROM crm_org_links WHERE from_org_id = ? AND to_org_id IS NULL AND kind = ? "
                     "AND label = ?", (from_org_id, kind, label))
    return row_to_dict(row)


def add_org_link(tx: Tx, from_org_id, to_org_id=None, *, kind: str = "other", label: str | None = None,
                 start_date: str | None = None, end_date: str | None = None, source: str = "manual") -> int:
    """A fact between two orgs: owns, placed_owner (placed the owner in a role there), co_invests, invests,
    board, customer, partner, service, diligence, deal_interest, competes_with, refers. Without a known target
    org, the label alone records it."""
    kind = slug(kind) or "other"
    _check(kind, LINK_KINDS, "kind")
    from_org_id = canonical_org(tx, from_org_id)
    to_org_id = canonical_org(tx, to_org_id) if to_org_id is not None else None
    if to_org_id == from_org_id:
        raise Invalid("an org cannot link to itself")
    label = (label or "").strip() or None
    if to_org_id is None and not label:
        raise Invalid("a link needs a target org or a label")
    start_date = timeutil.parse_date(start_date).isoformat() if start_date else None
    end_date = timeutil.parse_date(end_date).isoformat() if end_date else None
    row = _find_link(tx, from_org_id, to_org_id, kind, label)
    if row:
        updates = {k: v for k, v in (("label", label), ("start_date", start_date), ("end_date", end_date))
                   if v is not None and v != row[k]}
        if row["end_date"] and end_date is None and start_date is None:
            updates["end_date"] = None  # seen again: the fact holds again
        if updates:
            tx.update("crm_org_links", row["id"], updates)
        return row["id"]
    return tx.insert("crm_org_links", {"from_org_id": from_org_id, "to_org_id": to_org_id, "kind": kind,
                                       "label": label, "start_date": start_date, "end_date": end_date,
                                       "source": source})


def end_org_link(tx: Tx, from_org_id: int, to_org_id: int | None, *, kind: str, label: str | None = None) -> None:
    row = _find_link(tx, canonical_org(tx, from_org_id), canonical_org(tx, to_org_id) if to_org_id else None,
                     kind, label)
    if row and not row["end_date"]:
        tx.update("crm_org_links", row["id"], {"end_date": timeutil.today().isoformat()})


def remove_org_link(tx: Tx, from_org_id, to_org_id=None, *, kind: str = "other", label: str | None = None) -> bool:
    row = _find_link(tx, canonical_org(tx, from_org_id), canonical_org(tx, to_org_id) if to_org_id else None,
                     slug(kind) or "other", label)
    if row:
        tx.delete("crm_org_links", row["id"])
    return bool(row)


# --- network map: categories and baselines -----------------------------------------------------

def check_category(x, key: str | None) -> str | None:
    """A crm_categories key, or None. Refuses a key the categories table does not hold."""
    if key is None:
        return None
    key = str(key).strip()
    if not key:
        return None
    if not _c(x).execute("SELECT 1 FROM crm_categories WHERE key = ?", (key,)).fetchone():
        keys = [r[0] for r in _c(x).execute("SELECT key FROM crm_categories ORDER BY sort, key")]
        raise Invalid(f"unknown category {key!r}; known: {keys or 'none yet (import the network map first)'}")
    return key


def set_category(tx: Tx, key: str, label: str, sort: int | None = None) -> int:
    """Create or rename one group of the network map."""
    key, label = str(key or "").strip(), str(label or "").strip()
    if not key or not label:
        raise Invalid("a category needs a key and a label")
    row = row_to_dict(tx.one("SELECT * FROM crm_categories WHERE key = ?", (key,)))
    values = {"label": label, **({"sort": int(sort)} if sort is not None else {})}
    if row:
        tx.update("crm_categories", row["id"], values)
        return row["id"]
    return tx.insert("crm_categories", {"key": key, "sort": 0, **values})


def set_baseline(tx: Tx, record_type: str, record_id: int, *, source: str, source_ref: str = "", through,
                 meetings: int = 0, emails: int = 0, first_at=None, last_at=None, recent: list[str] | None = None,
                 note: str | None = None) -> int:
    """Record contact counted through a date by a source that gave totals (the network map).

    One row per record, source and source_ref (a map node); a second call replaces its counts, and reads
    add a record's rows together. Subject lines only."""
    _check(record_type, ("person", "org"), "record_type")
    record_id = canonical(tx, "crm_people" if record_type == "person" else "crm_orgs", record_id)
    values = {"through": timeutil.parse_date(through).isoformat(),
              "meetings": max(0, int(meetings or 0)), "emails": max(0, int(emails or 0)),
              "first_at": timeutil.parse_date(first_at).isoformat() if first_at else None,
              "last_at": timeutil.parse_date(last_at).isoformat() if last_at else None,
              "recent": [str(s).strip() for s in (recent or []) if str(s).strip()][:5],
              "note": (note or "").strip() or None}
    source_ref = str(source_ref or "")
    row = tx.one("SELECT id FROM crm_baselines WHERE record_type = ? AND record_id = ? AND source = ? "
                 "AND source_ref = ?", (record_type, record_id, source, source_ref))
    if row:
        tx.update("crm_baselines", row["id"], values)
        return row["id"]
    return tx.insert("crm_baselines", {"record_type": record_type, "record_id": record_id, "source": source,
                                       "source_ref": source_ref, **values})


def _merge_baselines(tx: Tx, record_type: str, keep: int, gone: int) -> None:
    """Move the merged record's baselines to the kept one; two for the same source and ref are added together."""
    for b in tx.all("SELECT * FROM crm_baselines WHERE record_type = ? AND record_id = ?", (record_type, gone)):
        b = row_to_dict(b)
        dup = row_to_dict(tx.one("SELECT * FROM crm_baselines WHERE record_type = ? AND record_id = ? "
                                 "AND source = ? AND source_ref = ?",
                                 (record_type, keep, b["source"], b["source_ref"])))
        if not dup:
            tx.update("crm_baselines", b["id"], {"record_id": keep})
            continue
        firsts = [d for d in (dup["first_at"], b["first_at"]) if d]
        lasts = [d for d in (dup["last_at"], b["last_at"]) if d]
        newer = b if (b["last_at"] or "") > (dup["last_at"] or "") else dup
        older = dup if newer is b else b
        tx.update("crm_baselines", dup["id"], {
            "meetings": dup["meetings"] + b["meetings"], "emails": dup["emails"] + b["emails"],
            "through": max(dup["through"], b["through"]),
            "first_at": min(firsts) if firsts else None, "last_at": max(lasts) if lasts else None,
            "recent": _uniq([*newer["recent"], *older["recent"]])[:5],
            "note": _join_text(dup["note"], b["note"])})
        tx.delete("crm_baselines", b["id"])


# --- conflicts register --------------------------------------------------------------------------

def set_conflict(tx: Tx, org_id, *, kind: str, against_org_id=None, blocks: str | None = None,
                 until: str | None = None, note: str | None = None, remove: bool = False,
                 clear: Iterable[str] = (), source: str = "manual") -> dict:
    """Add, change or remove one entry of the conflicts register. A conflict blocks outreach, offers or
    both for the org until its end date (open-ended when none)."""
    oid = canonical_org(tx, org_id)
    kind = slug(kind)
    _check(kind, CONFLICT_KINDS, "kind")
    blocks = slug(blocks) if blocks else None
    _check(blocks, CONFLICT_BLOCKS, "blocks")
    against = canonical_org(tx, against_org_id) if against_org_id is not None else None
    if against == oid:
        raise Invalid("an org cannot conflict with itself")
    until = timeutil.parse_date(until).isoformat() if until else None
    row = row_to_dict(tx.one("SELECT * FROM crm_conflicts WHERE org_id = ? AND kind = ? AND against_org_id IS ?",
                             (oid, kind, against)))
    if remove:
        if row:
            tx.delete("crm_conflicts", row["id"])
        return {"org_id": oid, "conflict_id": row["id"] if row else None, "action": "removed" if row else "none"}
    if row is None:
        cid = tx.insert("crm_conflicts", {"org_id": oid, "kind": kind, "against_org_id": against,
                                          "blocks": blocks or "outreach", "until": until, "note": note,
                                          "source": source})
        return {"org_id": oid, "conflict_id": cid, "action": "added"}
    updates = {k: v for k, v in (("blocks", blocks), ("until", until), ("note", note)) if v is not None}
    for field in clear or ():
        if field in ("until", "note"):
            updates[field] = None
        else:
            raise Invalid(f"cannot clear {field!r} on a conflict")
    changed = tx.update("crm_conflicts", row["id"], updates) if updates else False
    return {"org_id": oid, "conflict_id": row["id"], "action": "updated" if changed else "unchanged"}


# --- opportunities -------------------------------------------------------------------------------

def _choice(value, allowed: list[str], what: str) -> str | None:
    if value is None:
        return None
    v = slug(value)
    allowed_slugs = [slug(a) for a in allowed]
    if v not in allowed_slugs:
        raise Invalid(f"{what} must be one of {allowed_slugs}, not {value!r}")
    return v


def set_opportunity(tx: Tx, *, opportunity_id=None, org_id=None, offer: str | None = None,
                    stage: str | None = None, person_id=None, value=None, source: str | None = None,
                    origin_touch_id=None, cause_touch_id=None, opened: str | None = None,
                    closed: str | None = None, notes: str | None = None, zone: str | None = None,
                    zone_org_id=None, clear: Iterable[str] = ()) -> dict:
    """Open, move or close one sale of one offer to one org. Without opportunity_id, the org's open
    opportunity for the same offer is updated, else a new one is opened (stage 'identified' by default).
    Won and lost close it. Every stage change is written to crm_stage_history."""
    cfg = _cfg(tx)
    offer = _choice(offer, cfg.offers, "offer")
    source = _choice(source, cfg.opportunity_sources, "source")
    stage = slug(stage) if stage else None
    _check(stage, OPP_STAGES, "stage")
    clear = set(clear or ())
    zv = zone_values(tx, zone, zone_org_id)
    pid = canonical_person(tx, person_id) if person_id is not None else None
    origin = _touch_id(tx, origin_touch_id)
    if value is not None:
        try:
            value = float(str(value).replace("$", "").replace(",", ""))
        except ValueError:
            raise Invalid(f"value must be a number, not {value!r}")
    opened = timeutil.parse_date(opened).isoformat() if opened else None
    closed = timeutil.parse_date(closed).isoformat() if closed else None

    opp = None
    if opportunity_id is not None:
        opp = tx.get("crm_opportunities", int(opportunity_id))
        if opp is None:
            raise NotFound(f"opportunity {opportunity_id} not found")
    else:
        if org_id is None or offer is None:
            raise Invalid("give opportunity_id, or an org and an offer")
        oid = canonical_org(tx, org_id)
        opp = row_to_dict(tx.one(
            "SELECT * FROM crm_opportunities WHERE org_id = ? AND offer = ? AND stage NOT IN ('won', 'lost') "
            "ORDER BY id DESC LIMIT 1", (oid, offer)))
    if opp is None:
        org = tx.get("crm_orgs", oid)
        if not zv and org["zone"] == "client":
            zv = {"zone": "client", "zone_org_id": org["zone_org_id"]}
        stage = stage or "identified"
        values = {"org_id": oid, "person_id": pid, "offer": offer, "stage": stage, "value": value,
                  "source": source, "origin_touch_id": origin, "notes": notes,
                  "opened": opened or timeutil.today().isoformat(),
                  "closed": closed or (timeutil.today().isoformat() if stage in OPP_CLOSED else None), **zv}
        new_id = tx.insert("crm_opportunities", values)
        record_stage_change(tx, "opportunity", new_id, None, stage, cause_touch_id or origin)
        return {"opportunity_id": new_id, "org_id": oid, "created": True, "stage": stage}

    updates = {k: v for k, v in (("person_id", pid), ("offer", offer), ("stage", stage), ("value", value),
                                 ("source", source), ("origin_touch_id", origin), ("notes", notes),
                                 ("opened", opened), ("closed", closed)) if v is not None}
    updates.update(zv)
    if org_id is not None and opportunity_id is not None:
        updates["org_id"] = canonical_org(tx, org_id)
    if stage and stage != opp["stage"]:
        if stage in OPP_CLOSED and not opp["closed"] and closed is None:
            updates["closed"] = timeutil.today().isoformat()
        if stage not in OPP_CLOSED and opp["closed"]:
            updates["closed"] = None
    for field in clear:
        if field in ("person_id", "value", "source", "origin_touch_id", "notes", "closed"):
            updates[field] = None
        else:
            raise Invalid(f"cannot clear {field!r} on an opportunity")
    if updates:
        tx.update("crm_opportunities", opp["id"], updates)
    if stage and stage != opp["stage"]:
        record_stage_change(tx, "opportunity", opp["id"], opp["stage"], stage, cause_touch_id)
    return {"opportunity_id": opp["id"], "org_id": updates.get("org_id", opp["org_id"]), "created": False,
            "stage": updates.get("stage", opp["stage"])}


# --- outbound notes ------------------------------------------------------------------------------

def _find_outbound(tx: Tx, *, outbound_id=None, source_ref=None, gmail_draft_id=None,
                   gmail_message_id=None) -> dict | None:
    if outbound_id is not None:
        row = tx.get("crm_outbound", int(outbound_id))
        if row is None:
            raise NotFound(f"outbound note {outbound_id} not found")
        return row
    for col, val in (("source_ref", source_ref), ("gmail_draft_id", gmail_draft_id),
                     ("gmail_message_id", gmail_message_id)):
        if val:
            row = tx.one(f"SELECT * FROM crm_outbound WHERE {col} = ? ORDER BY id DESC LIMIT 1", (str(val),))
            if row:
                return row_to_dict(row)
    return None


def log_outbound(tx: Tx, *, outbound_id=None, person_id=None, org_id=None, format: str | None = None,
                 trigger: str | None = None, trigger_ref: str | None = None, agent: str | None = None,
                 status: str | None = None, subject: str | None = None, gmail_draft_id: str | None = None,
                 gmail_message_id: str | None = None, gmail_thread_id: str | None = None,
                 prepared_at=None, sent_at=None, sent_touch_id=None, reply_touch_id=None,
                 source_ref: str | None = None) -> dict:
    """Record a note an agent prepared (format, trigger, agent), or move one along: edited, sent, not_sent.
    Matched by outbound_id, then source_ref, Gmail draft ID or draft message ID."""
    status = slug(status) if status else None
    _check(status, OUTBOUND_STATUSES, "status")
    trigger = slug(trigger) if trigger else None
    _check(trigger, TRIGGERS, "trigger")
    pid = canonical_person(tx, person_id) if person_id is not None else None
    oid = canonical_org(tx, org_id) if org_id is not None else None
    if pid is not None and tx.access is not None:
        tx.access.check_row("crm_people", tx.get("crm_people", pid))
    row = _find_outbound(tx, outbound_id=outbound_id, source_ref=source_ref, gmail_draft_id=gmail_draft_id,
                         gmail_message_id=gmail_message_id)
    sent_iso = timeutil.to_store(sent_at)[0] if sent_at else None
    if row is None:
        if pid is None and oid is None:
            raise Invalid("a new note needs the person (or org) it is to")
        if not format or not trigger:
            raise Invalid("a new note needs its format and trigger (cadence, event or request)")
        if oid is None and pid is not None:
            oid = primary_org(tx, pid)
        status = status or "prepared"
        new_id = tx.insert("crm_outbound", {
            "person_id": pid, "org_id": oid, "format": str(format).strip(), "trigger": trigger,
            "trigger_ref": trigger_ref, "agent": (agent or tx.caller).strip(), "status": status,
            "edited": 1 if status == "edited" else 0,
            "subject": (subject or "").strip()[:300] or None, "gmail_draft_id": gmail_draft_id,
            "gmail_message_id": gmail_message_id, "gmail_thread_id": gmail_thread_id,
            "source_ref": source_ref, "sent_touch_id": _touch_id(tx, sent_touch_id),
            "reply_touch_id": _touch_id(tx, reply_touch_id),
            "prepared_at": timeutil.to_store(prepared_at)[0] if prepared_at else timeutil.now_iso(),
            "sent_at": sent_iso or (timeutil.now_iso() if status == "sent" else None)})
        return {"outbound_id": new_id, "created": True, "status": status}
    updates = {k: v for k, v in (
        ("person_id", pid), ("org_id", oid), ("format", format), ("trigger", trigger), ("trigger_ref", trigger_ref),
        ("status", status), ("subject", (subject or "").strip()[:300] or None), ("gmail_draft_id", gmail_draft_id),
        ("gmail_message_id", gmail_message_id), ("gmail_thread_id", gmail_thread_id),
        ("sent_touch_id", _touch_id(tx, sent_touch_id)), ("reply_touch_id", _touch_id(tx, reply_touch_id)),
        ("sent_at", sent_iso)) if v is not None}
    if status == "edited" and not row["edited"]:
        updates["edited"] = 1
    if status == "sent" and not row["sent_at"] and "sent_at" not in updates:
        updates["sent_at"] = timeutil.now_iso()
    changed = tx.update("crm_outbound", row["id"], updates) if updates else False
    return {"outbound_id": row["id"], "created": False, "status": updates.get("status", row["status"]),
            "changed": changed}


# --- touches ------------------------------------------------------------------------------------

def record_touch(tx: Tx, *, person_id=None, org_id=None, channel: str, direction: str | None = None,
                 at, subject: str | None = None, source: str, source_ref: str | None = None,
                 event_key: str | None = None, via: str | None = None,
                 dedupe_minutes: int | None = None, zone: str | None = None, zone_org_id=None) -> tuple[int, str]:
    """Record one interaction with one person (or with an org when no person is known).

    Idempotent: a touch already recorded from the same source and reference, or for the same
    event, is not added again. With dedupe_minutes, a meeting from a second source (a Fireflies
    transcript of a calendar event) within that many minutes counts as the same touch.
    Returns (touch id, 'added' | 'exists' | 'attached'). A touch with a client-zone person or org
    is in that client's zone unless a zone is given.
    """
    _check(channel, CHANNELS, "channel")
    _check(direction, DIRECTIONS, "direction")
    pid = canonical_person(tx, person_id) if person_id is not None else None
    oid = canonical_org(tx, org_id) if org_id is not None else None
    if pid is not None and oid is None:
        oid = person_org_for_email(tx, via) if via and "@" in via else None
        if oid is None:
            oid = primary_org(tx, pid)
    if pid is None and oid is None:
        raise Invalid("a touch needs a person or an org")
    at_iso, at_ts = timeutil.to_store(at)
    source_ref = None if source_ref is None else str(source_ref)
    if not event_key:
        event_key = f"{source}:{source_ref}" if source_ref else f"{source}:{uuid.uuid4().hex}"
    who_sql = "t.person_id = ?" if pid is not None else "t.person_id IS NULL AND t.org_id = ?"
    who = pid if pid is not None else oid

    if source_ref:
        row = tx.one(f"SELECT t.id FROM crm_touches t JOIN crm_sources s ON s.record_type = 'touch' "
                     f"AND s.record_id = t.id WHERE s.source = ? AND s.source_ref = ? AND {who_sql}",
                     (source, source_ref, who))
        if row:
            tx.add_source("touch", row["id"], source, source_ref)
            return row["id"], "exists"
    row = tx.one(f"SELECT t.id, t.source FROM crm_touches t WHERE t.event_key = ? AND {who_sql}", (event_key, who))
    if row:
        tx.add_source("touch", row["id"], source, source_ref or "")
        return row["id"], "exists" if row["source"] == source else "attached"
    if dedupe_minutes and channel == "meeting":
        window = int(dedupe_minutes) * 60
        row = tx.one(f"SELECT t.id FROM crm_touches t WHERE t.channel = 'meeting' AND {who_sql} "
                     f"AND t.source != ? AND ABS(t.at_ts - ?) <= ? ORDER BY ABS(t.at_ts - ?) LIMIT 1",
                     (who, source, at_ts, window, at_ts))
        if row:
            tx.add_source("touch", row["id"], source, source_ref or "")
            return row["id"], "attached"
    zv = zone_values(tx, zone, zone_org_id)
    if not zv:
        holder = tx.get("crm_people", pid) if pid is not None else tx.get("crm_orgs", oid)
        if holder and holder["zone"] == "client":
            zv = {"zone": "client", "zone_org_id": holder["zone_org_id"]}
    tid = tx.insert("crm_touches", {
        "person_id": pid, "org_id": oid, "channel": channel, "direction": direction,
        "at": at_iso, "at_ts": at_ts, "subject": (subject or "").strip()[:300] or None,
        "source": source, "source_ref": source_ref, "event_key": event_key, "via": via,
        "logged_by": tx.caller, **zv,
    })
    tx.add_source("touch", tid, source, source_ref or "")
    return tid, "added"


# --- merges --------------------------------------------------------------------------------------

def _move_sources(tx: Tx, record_type: str, from_id: int, to_id: int) -> None:
    for s in tx.all("SELECT * FROM crm_sources WHERE record_type = ? AND record_id = ?", (record_type, from_id)):
        dup = tx.one("SELECT id FROM crm_sources WHERE record_type = ? AND record_id = ? AND field = ? "
                     "AND source = ? AND source_ref = ?", (record_type, to_id, s["field"], s["source"], s["source_ref"]))
        if dup:
            tx.delete("crm_sources", s["id"])
        else:
            tx.update("crm_sources", s["id"], {"record_id": to_id})


def _join_text(a: str | None, b: str | None) -> str | None:
    if a and b and b not in a:
        return f"{a}\n{b}"
    return a or b


def _merge_relationships(tx: Tx, keep: dict, gone: dict) -> None:
    """Move the merged record's relationship to the kept one, or fold it into the kept one's."""
    col = next(iter(keep))
    rk = row_to_dict(tx.one(f"SELECT * FROM crm_relationships WHERE {col} = ?", (keep[col],)))
    rg = row_to_dict(tx.one(f"SELECT * FROM crm_relationships WHERE {col} = ?", (gone[col],)))
    if rg and not rk:
        tx.update("crm_relationships", rg["id"], keep)
    elif rg and rk:
        fill = {k: rg[k] for k in ("tier", "stage", "cadence_days", "next_step", "next_step_due", "owner_org_id",
                                   "audience", "referred_by_person_id") if rk[k] is None and rg[k] is not None}
        fill["qb_customer_ids"] = _uniq([*rk["qb_customer_ids"], *rg["qb_customer_ids"]])
        fill["notes"] = _join_text(rk["notes"], rg["notes"])
        if col == "org_id" and fill.get("owner_org_id") == keep[col]:
            fill.pop("owner_org_id")
        if col == "person_id" and fill.get("referred_by_person_id") == keep[col]:
            fill.pop("referred_by_person_id")
        _move_sources(tx, "relationship", rg["id"], rk["id"])
        for h in tx.all("SELECT id FROM crm_stage_history WHERE record_type = 'relationship' AND record_id = ?",
                        (rg["id"],)):
            tx.update("crm_stage_history", h["id"], {"record_id": rk["id"]})
        tx.delete("crm_relationships", rg["id"])
        tx.update("crm_relationships", rk["id"], fill)


def merge_people(tx: Tx, keep_id, merge_id, *, reason: str, by: str) -> int:
    """Merge one person into another. Logged in crm_merges and undoable as one batch."""
    keep, gone = canonical_person(tx, keep_id), canonical_person(tx, merge_id)
    if keep == gone:
        raise Invalid("cannot merge a person into itself")
    kp, gp = tx.get("crm_people", keep), tx.get("crm_people", gone)
    if (kp["do_not_contact"] or gp["do_not_contact"]) and not tx.is_human:
        raise PermissionDenied("an automated caller cannot merge a do_not_contact person")
    with tx.sub_batch() as batch:
        for table in ("crm_person_emails", "crm_person_phones"):
            for r in tx.all(f"SELECT id FROM {table} WHERE person_id = ?", (gone,)):
                tx.update(table, r["id"], {"person_id": keep})
        keep_primary = tx.one("SELECT id FROM crm_affiliations WHERE person_id = ? AND is_primary = 1 "
                              "AND end_date IS NULL", (keep,))
        for a in tx.all("SELECT * FROM crm_affiliations WHERE person_id = ?", (gone,)):
            dup = tx.one("SELECT * FROM crm_affiliations WHERE person_id = ? AND org_id = ? AND role = ?",
                         (keep, a["org_id"], a["role"]))
            if dup:
                if dup["end_date"] and not a["end_date"]:
                    tx.update("crm_affiliations", dup["id"], {"end_date": None})
                _move_sources(tx, "affiliation", a["id"], dup["id"])
                tx.delete("crm_affiliations", a["id"])
            else:
                tx.update("crm_affiliations", a["id"], {
                    "person_id": keep, "is_primary": 0 if keep_primary else a["is_primary"]})
        for t in tx.all("SELECT * FROM crm_touches WHERE person_id = ?", (gone,)):
            dup = tx.one("SELECT id FROM crm_touches WHERE person_id = ? AND event_key = ?", (keep, t["event_key"]))
            if dup:
                _move_sources(tx, "touch", t["id"], dup["id"])
                tx.delete("crm_touches", t["id"])
            else:
                tx.update("crm_touches", t["id"], {"person_id": keep})
        _merge_relationships(tx, {"person_id": keep}, {"person_id": gone})
        _merge_baselines(tx, "person", keep, gone)
        for r in tx.all("SELECT id, person_id FROM crm_relationships WHERE referred_by_person_id = ?", (gone,)):
            tx.update("crm_relationships", r["id"], {"referred_by_person_id": None if r["person_id"] == keep else keep})
        for table in ("crm_outbound", "crm_opportunities"):
            for r in tx.all(f"SELECT id FROM {table} WHERE person_id = ?", (gone,)):
                tx.update(table, r["id"], {"person_id": keep})
        _move_sources(tx, "person", gone, keep)
        updates = dict(_stricter_zone(kp, gp))
        if gp["full_name"] and gp["name_quality"] > kp["name_quality"]:
            updates.update(full_name=gp["full_name"], name_quality=gp["name_quality"], name_source=gp["name_source"])
        for key in ("title", "linkedin", "category"):
            if not kp[key] and gp[key]:
                updates[key] = gp[key]
        if gp["notes"]:
            updates["notes"] = _join_text(kp["notes"], gp["notes"])
        if gp["tags"]:
            updates["tags"] = _uniq([*kp["tags"], *gp["tags"]])
        if gp["do_not_contact"]:
            updates["do_not_contact"] = 1
        if updates:
            tx.update("crm_people", keep, updates)
        tx.update("crm_people", gone, {"merged_into_id": keep})
    return tx.insert("crm_merges", {"record_type": "person", "kept_id": keep, "merged_id": gone,
                                    "reason": reason, "by": by, "at": timeutil.now_iso(), "batch_id": batch})


def merge_orgs(tx: Tx, keep_id, merge_id, *, reason: str, by: str) -> int:
    """Merge one org into another. Logged in crm_merges and undoable as one batch."""
    keep, gone = canonical_org(tx, keep_id), canonical_org(tx, merge_id)
    if keep == gone:
        raise Invalid("cannot merge an org into itself")
    ko, go = tx.get("crm_orgs", keep), tx.get("crm_orgs", gone)
    with tx.sub_batch() as batch:
        for r in tx.all("SELECT id FROM crm_org_domains WHERE org_id = ?", (gone,)):
            tx.update("crm_org_domains", r["id"], {"org_id": keep})
        for a in tx.all("SELECT * FROM crm_affiliations WHERE org_id = ?", (gone,)):
            dup = tx.one("SELECT * FROM crm_affiliations WHERE person_id = ? AND org_id = ? AND role = ?",
                         (a["person_id"], keep, a["role"]))
            if dup:
                if dup["end_date"] and not a["end_date"]:
                    tx.update("crm_affiliations", dup["id"], {"end_date": None})
                _move_sources(tx, "affiliation", a["id"], dup["id"])
                tx.delete("crm_affiliations", a["id"])
            else:
                tx.update("crm_affiliations", a["id"], {"org_id": keep})
        for t in tx.all("SELECT * FROM crm_touches WHERE org_id = ?", (gone,)):
            dup = None
            if t["person_id"] is None:
                dup = tx.one("SELECT id FROM crm_touches WHERE person_id IS NULL AND org_id = ? AND event_key = ?",
                             (keep, t["event_key"]))
            if dup:
                _move_sources(tx, "touch", t["id"], dup["id"])
                tx.delete("crm_touches", t["id"])
            else:
                tx.update("crm_touches", t["id"], {"org_id": keep})
        _merge_relationships(tx, {"org_id": keep}, {"org_id": gone})
        _merge_baselines(tx, "org", keep, gone)
        for r in tx.all("SELECT id, org_id FROM crm_relationships WHERE owner_org_id = ?", (gone,)):
            tx.update("crm_relationships", r["id"], {"owner_org_id": None if r["org_id"] == keep else keep})
        for col in ("from_org_id", "to_org_id"):
            for r in tx.all(f"SELECT * FROM crm_org_links WHERE {col} = ?", (gone,)):
                moved = {**dict(r), col: keep}
                if moved["from_org_id"] == moved["to_org_id"] or _find_link(
                        tx, moved["from_org_id"], moved["to_org_id"], r["kind"], r["label"]):
                    tx.delete("crm_org_links", r["id"])
                else:
                    tx.update("crm_org_links", r["id"], {col: keep})
        for table in ("crm_opportunities", "crm_outbound"):
            for r in tx.all(f"SELECT id FROM {table} WHERE org_id = ?", (gone,)):
                tx.update(table, r["id"], {"org_id": keep})
        for col in ("org_id", "against_org_id"):
            for r in tx.all(f"SELECT * FROM crm_conflicts WHERE {col} = ?", (gone,)):
                moved = {**dict(r), col: keep}
                dup = tx.one("SELECT id FROM crm_conflicts WHERE org_id = ? AND kind = ? AND against_org_id IS ? "
                             "AND id != ?", (moved["org_id"], r["kind"], moved["against_org_id"], r["id"]))
                if dup or moved["org_id"] == moved["against_org_id"]:
                    tx.delete("crm_conflicts", r["id"])
                else:
                    tx.update("crm_conflicts", r["id"], {col: keep})
        for table in ("crm_orgs", "crm_people", "crm_touches", "crm_opportunities"):
            for r in tx.all(f"SELECT id FROM {table} WHERE zone_org_id = ?", (gone,)):
                tx.update(table, r["id"], {"zone_org_id": keep})
        _move_sources(tx, "org", gone, keep)
        alias_names = [*ko["aliases"], *go["aliases"]]
        gone_is_placeholder = "." in go["name"] and " " not in go["name"]
        if not gone_is_placeholder and ident.org_name_key(go["name"]) != ident.org_name_key(ko["name"]):
            alias_names.append(go["name"])
        updates = {"aliases": _uniq(alias_names),
                   "tags": _uniq([*ko["tags"], *go["tags"]]),
                   "billing_emails": _uniq([*ko["billing_emails"], *go["billing_emails"]]),
                   **_stricter_zone(ko, go)}
        if updates.get("zone_org_id") == keep:
            updates.update(zone="yours", zone_org_id=None)
        for key in ("website", "segment", "hq", "entity_id", "suggested_kind", "category"):
            if ko[key] is None and go[key] is not None:
                updates[key] = go[key]
        if ko["kind"] == "other" and go["kind"] != "other":
            updates["kind"] = go["kind"]
        if go["conflict_flag"]:
            updates["conflict_flag"] = 1
            updates["conflict_note"] = _join_text(ko["conflict_note"], go["conflict_note"])
        if go["notes"]:
            updates["notes"] = _join_text(ko["notes"], go["notes"])
        tx.update("crm_orgs", keep, updates)
        tx.update("crm_orgs", gone, {"merged_into_id": keep})
    return tx.insert("crm_merges", {"record_type": "org", "kept_id": keep, "merged_id": gone,
                                    "reason": reason, "by": by, "at": timeutil.now_iso(), "batch_id": batch})


# --- review queue ------------------------------------------------------------------------------

def queue_review(tx: Tx, record_type: str, a_id, b_id, reason: str, evidence: dict | None = None) -> int | None:
    """Queue two records for a human to decide whether they are the same. Never re-queues a pair."""
    if a_id is None or b_id is None or a_id == b_id:
        return None
    a, b = sorted((int(a_id), int(b_id)))
    if tx.one("SELECT id FROM crm_review_queue WHERE record_type = ? AND a_id = ? AND b_id = ?",
              (record_type, a, b)):
        return None
    return tx.insert("crm_review_queue", {"record_type": record_type, "a_id": a, "b_id": b,
                                          "reason": reason, "evidence": evidence or {}})


def resolve_review(tx: Tx, item_id: int, action: str, *, keep: str | None = None) -> dict:
    """Resolve a review item.

    same: merge the two records. moved: merge, and end the older record's affiliations at orgs
    the newer one is not at (the person changed firms). different: never suggest the pair again.
    """
    item = row_to_dict(tx.one("SELECT * FROM crm_review_queue WHERE id = ?", (item_id,)))
    if item is None:
        raise NotFound(f"review item {item_id} not found")
    if item["status"] != "open":
        raise Conflict(f"review item {item_id} is already {item['status']}")
    if action not in ("same", "moved", "different"):
        raise Invalid("action must be 'same', 'moved' or 'different'")
    table = "crm_people" if item["record_type"] == "person" else "crm_orgs"
    a, b = canonical(tx, table, item["a_id"]), canonical(tx, table, item["b_id"])
    stamp = timeutil.now_iso()
    out = {"review_id": item_id, "action": action}
    if action == "different":
        tx.update("crm_review_queue", item_id, {"status": "rejected", "resolution": action,
                                                "resolved_at": stamp, "resolved_by": tx.caller})
        return out
    # One batch for the affiliation changes, the merge and the item's status, so undoing the
    # merge (crm_undo merge_id=...) puts all of it back and reopens the item.
    with tx.sub_batch():
        _resolve_merge(tx, item, action, a, b, keep, out)
        tx.update("crm_review_queue", item_id, {"status": "merged", "resolution": action,
                                                "resolved_at": stamp, "resolved_by": tx.caller})
    return out


def _resolve_merge(tx: Tx, item: dict, action: str, a: int, b: int, keep: str | None, out: dict) -> None:
    if a != b:
        keep_id, gone_id = (b, a) if keep == "b" else (a, b)
        if action == "moved" and item["record_type"] == "person":
            newer_orgs = {r["org_id"] for r in tx.all(
                "SELECT org_id FROM crm_affiliations WHERE person_id = ? AND end_date IS NULL", (b,))}
            first = tx.one("SELECT MIN(at_ts) AS ts FROM crm_touches WHERE person_id = ?", (b,))
            end = (timeutil.local_date_of_ts(first["ts"]) if first and first["ts"] else timeutil.today()).isoformat()
            for r in tx.all("SELECT id, org_id FROM crm_affiliations WHERE person_id = ? AND end_date IS NULL", (a,)):
                if r["org_id"] not in newer_orgs:
                    tx.update("crm_affiliations", r["id"], {"end_date": end, "is_primary": 0})
            for r in tx.all("SELECT id FROM crm_affiliations WHERE person_id = ? AND end_date IS NULL", (b,)):
                tx.update("crm_affiliations", r["id"], {"is_primary": 1})
                break
        merge = merge_people if item["record_type"] == "person" else merge_orgs
        out["merge_id"] = merge(tx, keep_id, gone_id, reason=f"review:{item['reason']}", by=tx.caller)
        out["kept_id"] = keep_id
