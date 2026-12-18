"""Bulk imports, each previewed as a dry run first.

A dry run executes the whole import inside a transaction, collects the change log and
rolls back, so the preview is exactly what a real run would write and nothing is written.

Formats:
  orgs                  CSV/JSON rows of organizations (the prospect tracker sheet, market maps)
  people                CSV/JSON rows of people
  dashboard_partners    the v2 dashboard's data/portfolio/partners documents
  dashboard_contacts    the v2 dashboard's data/portfolio/contacts documents (the relationship log)
  quickbooks_customers  QuickBooks customers
  fireflies_contacts    Fireflies' contact list
  network_map           the relationship map page's data (its saved HTML or the JSON of its window.D):
                        groups, firms, individual contacts, links, and its meeting and email counts as baselines
"""

from __future__ import annotations

import csv
import io
import json
import re
import sqlite3
from pathlib import Path
from typing import Callable

from . import core
from . import identity as ident
from .db import CRMError, Tx

FORMATS = ("orgs", "people", "dashboard_partners", "dashboard_contacts", "quickbooks_customers",
           "fireflies_contacts", "network_map")

TRUE_WORDS = {"y", "yes", "true", "1", "x", "flag", "flagged", "conflict"}
FALSE_WORDS = {"", "n", "no", "false", "0", "none", "-", "n/a", "na"}

# Default header names for CSV columns, compared case- and punctuation-insensitively.
ORG_COLUMNS = {
    "name": ("name", "company", "company name", "organization", "org", "firm"),
    "website": ("website", "url", "site", "web"),
    "domains": ("domains", "domain", "email domain"),
    "kind": ("kind", "org kind", "org type"),
    "segment": ("segment", "market", "category", "sector", "vertical", "map", "market map"),
    "hq": ("hq", "headquarters", "location", "city", "state"),
    "entity_id": ("entity_id", "openclaw", "openclaw entity", "openclaw id", "entity"),
    "tier": ("tier", "priority"),
    "stage": ("stage",),
    "type": ("type", "relationship", "relationship type"),
    "conflict": ("conflict", "conflict flag", "competitor", "conflict check"),
    "conflict_note": ("conflict note", "conflict notes", "conflict reason"),
    "next_step": ("next step", "next", "next steps"),
    "next_step_due": ("next step due", "due", "due date"),
    "owner": ("owner", "pe owner", "sponsor", "investor", "backed by"),
    "cadence_days": ("cadence", "cadence days", "cadence_days"),
    "notes": ("notes", "note", "comments"),
    "tags": ("tags", "tag"),
}
PEOPLE_COLUMNS = {
    "full_name": ("name", "full name", "full_name", "person", "contact"),
    "first_name": ("first name", "first", "given name"),
    "last_name": ("last name", "last", "surname", "family name"),
    "emails": ("email", "emails", "email address", "work email"),
    "phones": ("phone", "phones", "mobile", "cell"),
    "title": ("title", "job title", "position"),
    "org_name": ("company", "org", "organization", "firm", "employer"),
    "org_domain": ("org domain", "company domain", "domain"),
    "role": ("role",),
    "linkedin": ("linkedin", "linkedin url"),
    "notes": ("notes", "note"),
    "do_not_contact": ("do not contact", "do_not_contact", "dnc"),
}


def _key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text).lower()).strip()


def load_rows(*, rows=None, path: str | None = None, text: str | None = None) -> list[dict]:
    """Rows from a list, a CSV/JSON/JSONL file, or CSV/JSON text."""
    if rows is not None:
        if isinstance(rows, dict):
            rows = rows.get("docs") or rows.get("rows") or rows.get("data") or [rows]
        return list(rows)
    if path:
        p = Path(path).expanduser()
        text = p.read_text(encoding="utf-8-sig")
        if p.suffix.lower() == ".csv":
            return list(csv.DictReader(io.StringIO(text)))
        if p.suffix.lower() in (".html", ".htm"):
            return [map_data_from_html(text)]
    if text is None:
        raise CRMError("give rows, path or text")
    stripped = text.lstrip()
    if stripped.startswith("[") or stripped.startswith("{"):
        try:
            data = json.loads(stripped)
        except ValueError:
            return [json.loads(line) for line in stripped.splitlines() if line.strip()]
        return load_rows(rows=data)
    return list(csv.DictReader(io.StringIO(text)))


def _field_map(row: dict, defaults: dict, mapping: dict | None) -> dict:
    """{field: column} for this row's headers."""
    headers = {_key(h): h for h in row.keys() if h is not None}
    out = {}
    for field, names in defaults.items():
        if mapping and field in mapping:
            col = mapping[field]
            if col in row:
                out[field] = col
            elif _key(col) in headers:
                out[field] = headers[_key(col)]
            continue
        for n in (field, *names):
            if _key(n) in headers:
                out[field] = headers[_key(n)]
                break
    return out


def _get(row: dict, fmap: dict, field: str):
    col = fmap.get(field)
    if col is None:
        return None
    value = row.get(col)
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return value


def _split(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    return [p.strip() for p in re.split(r"[,;\n]", str(value)) if p.strip()]


def _conflict(value) -> tuple[bool | None, str | None]:
    if value is None:
        return None, None
    if isinstance(value, bool):
        return value, None
    text = str(value).strip()
    if text.lower() in FALSE_WORDS:
        return False, None
    if text.lower() in TRUE_WORDS:
        return True, None
    return True, text


def _int(value) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


# --- row importers ------------------------------------------------------------------------------

def import_org_row(tx: Tx, row: dict, *, mapping=None, options=None, source="import", ref="") -> dict:
    options = options or {}
    fmap = _field_map(row, ORG_COLUMNS, mapping)
    name = _get(row, fmap, "name")
    website = _get(row, fmap, "website")
    domains = _split(_get(row, fmap, "domains"))
    if not name and not website and not domains:
        return {"action": "skipped", "reason": "no name, website or domain"}
    kind = _get(row, fmap, "kind") or options.get("default_kind")
    kind = kind if kind in core.ORG_KINDS else (ident.map_org_kind(kind) or options.get("default_kind"))
    flag, note = _conflict(_get(row, fmap, "conflict"))
    note = _get(row, fmap, "conflict_note") or note
    entity_id = _int(_get(row, fmap, "entity_id"))
    res = core.upsert_org(tx, name=name, kind=kind, website=website, domains=domains,
                          segment=_get(row, fmap, "segment"), hq=_get(row, fmap, "hq"), entity_id=entity_id,
                          tags=_split(_get(row, fmap, "tags")) or options.get("tags"),
                          notes=_get(row, fmap, "notes"), conflict_flag=flag or None, conflict_note=note,
                          source=source, source_ref=ref or (name or website or ""))
    out = {"action": "created" if res["created"] else "updated", "org_id": res["org_id"], "name": name}
    if res["domain_conflicts"]:
        out["domain_conflicts"] = res["domain_conflicts"]

    tier = core._norm_tier(_get(row, fmap, "tier"))
    if tier and tier not in core.TIERS:
        out["warning"] = f"tier {tier!r} ignored"
        tier = None
    rel_type = _get(row, fmap, "type")
    rel_type = rel_type.lower() if isinstance(rel_type, str) else None
    if rel_type and rel_type not in core.REL_TYPES:
        out["warning"] = f"relationship type {rel_type!r} ignored"
        rel_type = None
    rel_tiers = options.get("relationship_tiers", ["A", "B"])
    if not rel_type and tier in rel_tiers:
        rel_type = options.get("relationship_type", "prospect")
    if rel_type:
        owner_id = None
        owner = _get(row, fmap, "owner")
        if owner:
            ids = core.find_orgs_by_name(tx, owner)
            if len(ids) == 1:
                owner_id = ids[0]
            else:
                out["warning"] = f"PE owner {owner!r} not found" if not ids else f"PE owner {owner!r} is ambiguous"
        stage = _get(row, fmap, "stage")
        rel = core.set_relationship(
            tx, res["org_id"], type=rel_type, tier=tier, stage=stage if stage in core.STAGES else None,
            cadence_days=_int(_get(row, fmap, "cadence_days")), next_step=_get(row, fmap, "next_step"),
            next_step_due=_get(row, fmap, "next_step_due"), owner_org_id=owner_id, source=source,
            source_ref=ref or (name or ""))
        out["relationship"] = {"type": rel_type, "tier": tier, "created": rel["created"]}
    elif tier:
        out["tier_not_imported"] = tier
    return out


def import_person_row(tx: Tx, row: dict, *, mapping=None, options=None, source="import", ref="") -> dict:
    fmap = _field_map(row, PEOPLE_COLUMNS, mapping)
    name = _get(row, fmap, "full_name")
    if not name and (_get(row, fmap, "first_name") or _get(row, fmap, "last_name")):
        name = " ".join(p for p in (_get(row, fmap, "first_name"), _get(row, fmap, "last_name")) if p)
    emails = _split(_get(row, fmap, "emails"))
    if not name and not emails:
        return {"action": "skipped", "reason": "no name or email"}
    dnc, _ = _conflict(_get(row, fmap, "do_not_contact"))
    res = core.upsert_person(tx, full_name=name, emails=emails, phones=_split(_get(row, fmap, "phones")),
                             title=_get(row, fmap, "title"), linkedin=_get(row, fmap, "linkedin"),
                             notes=_get(row, fmap, "notes"), do_not_contact=dnc or None,
                             org_name=_get(row, fmap, "org_name"), org_domain=_get(row, fmap, "org_domain"),
                             role=_get(row, fmap, "role"), name_source="import", source=source,
                             source_ref=ref or (emails[0] if emails else name))
    return {"action": "created" if res["created"] else "matched", "person_id": res["person_id"],
            "matched_by": res["matched_by"], "name": name}


def import_dashboard_partner(tx: Tx, doc: dict, *, mapping=None, options=None, source="dashboard", ref="") -> dict:
    """One document of the v2 dashboard's data/portfolio/partners collection."""
    options = options or {}
    data = doc.get("data", doc)
    slug = str(doc.get("id") or data.get("id") or data.get("name"))
    name = (data.get("name") or "").strip()
    if not name:
        return {"action": "skipped", "reason": "no name"}
    qb_name = (data.get("qbName") or "").strip()
    res = core.upsert_org(tx, name=name, kind=options.get("kind", "pe_firm"), domains=_split(data.get("domains")),
                          aliases=[qb_name] if qb_name and qb_name != name else None, source=source, source_ref=slug)
    oid = res["org_id"]
    out = {"action": "created" if res["created"] else "updated", "org_id": oid, "name": name, "people": 0}
    if res["domain_conflicts"]:
        out["domain_conflicts"] = res["domain_conflicts"]

    rel_type = (data.get("type") or "relationship").strip().lower()
    if rel_type not in core.REL_TYPES:
        out["warning"] = f"type {rel_type!r} read as 'relationship'"
        rel_type = "relationship"
    status = (data.get("status") or "").strip().lower()
    core.set_relationship(tx, oid, type=rel_type, cadence_days=_int(data.get("cadence")),
                          next_step=(data.get("next") or "").strip() or None,
                          stage="dormant" if status in ("dormant", "inactive", "paused") else None,
                          notes=(data.get("notes") or "").strip() or None, source=source, source_ref=slug)

    seed = options.get("seed_last_touch", True)
    last_what = (data.get("lastWhat") or "").strip() or None
    org_last = (data.get("last") or "").strip() or None
    seeded_dates = set()
    named = []
    for p in data.get("people") or []:
        email = ident.normalize_email(p.get("email"))
        pname = (p.get("name") or "").strip() or None
        if not email and not pname:
            continue
        r = core.resolve_person(tx, emails=[email] if email else [], name=pname, name_source="import",
                                org_id=oid, title=(p.get("title") or "").strip() or None,
                                source=source, source_ref=slug)
        if r["person_id"] is None:
            continue
        out["people"] += 1
        named.append(pname)
        plast = (p.get("last") or "").strip()
        if seed and plast:
            core.record_touch(tx, person_id=r["person_id"], org_id=oid, channel="other", at=plast,
                              subject=last_what if plast == org_last else None, source=source,
                              source_ref=f"{slug}:{email or pname}:{plast}", event_key=f"dashboard:{slug}:{plast}")
            seeded_dates.add(plast)
    for cname in _split(data.get("contacts")):
        if any(ident.names_match(cname, n) for n in named if n):
            continue
        r = core.resolve_person(tx, name=cname, name_source="import", org_id=oid, source=source, source_ref=slug)
        if r["person_id"]:
            out["people"] += 1
    if seed and org_last and org_last not in seeded_dates:
        core.record_touch(tx, org_id=oid, channel="other", at=org_last, subject=last_what, source=source,
                          source_ref=f"{slug}:{org_last}", event_key=f"dashboard:{slug}:{org_last}")

    for label in _split(data.get("linked")):
        target_name = re.sub(r"\(.*?\)", "", label).strip()
        target = None
        if target_name:
            ids = core.find_orgs_by_name(tx, target_name)
            target = ids[0] if len(ids) == 1 else None
            if target is None and rel_type == "sponsor" and not ids:
                target = core.upsert_org(tx, name=target_name, kind="company", source=source,
                                         source_ref=slug)["org_id"]
        if target is not None and rel_type == "sponsor":
            existing = tx.one("SELECT type FROM crm_relationships WHERE org_id = ?", (target,))
            core.set_relationship(tx, target, type=None if existing else "portfolio", owner_org_id=oid,
                                  source=source, source_ref=slug)
        core.add_org_link(tx, oid, target, kind=_link_kind(label, rel_type), label=label, source=source)
    return out


def _link_kind(label: str, rel_type: str) -> str:
    """The kind of the dashboard's free-text 'linked' entries: '(placed you)' is a placement, a sponsor's
    company is owned by it."""
    text = label.lower()
    if "placed" in text:
        return "placed_owner"
    if "co-invest" in text or "coinvest" in text:
        return "co_invests"
    if "refer" in text:
        return "refers"
    if "compet" in text:
        return "competes_with"
    return "owns" if rel_type == "sponsor" else "other"


# The relationship log's "lastWhat" values, as (channel, direction).
LAST_WHAT = {"their email": ("email", "in"), "your email": ("email", "out"), "intro email": ("email", "both"),
             "email": ("email", None), "meeting": ("meeting", "both"), "call": ("call", "both"),
             "text": ("text", None), "their text": ("text", "in"), "your text": ("text", "out")}
CONTACT_ORG_KINDS = {"ceo": "company", "recruiter": "search_firm"}


def import_dashboard_contact(tx: Tx, doc: dict, *, mapping=None, options=None, source="dashboard", ref="") -> dict:
    """One document of the v2 dashboard's data/portfolio/contacts collection (the relationship log).

    Each becomes a person with an affiliation and a person-level relationship that keeps the log's type,
    cadence, next step and follow-up date. The open follow-up to-do stays on the dashboard; its ID is kept
    as the next step's source so the snapshot can hand it back."""
    options = options or {}
    cfg = tx.crm.config
    data = doc.get("data", doc)
    name = (data.get("name") or "").strip() or None
    email = ident.normalize_email(data.get("email"))
    slug_id = str(doc.get("id") or data.get("id") or re.sub(r"[^a-z0-9]+", "-", (name or email or "").lower()))
    sref = f"contacts/{slug_id.strip('-')}"
    if not name and not email:
        return {"action": "skipped", "reason": "no name or email"}
    rel_type = core.slug(data.get("type")) or "relationship"
    out = {"name": name, "type": rel_type}
    if rel_type not in core.REL_TYPES:
        out["warning"] = f"type {rel_type!r} read as 'relationship'"
        rel_type = "relationship"

    domains = [d for d in (ident.normalize_domain(x) for x in _split(data.get("domains")))
               if d and not ident.is_webmail(d, cfg.extra_webmail_domains)]
    org_name = (data.get("org") or "").strip() or None
    oid = None
    for d in domains:
        oid = core.find_org_by_domain(tx, d)
        if oid:
            break
    if oid is None and org_name:
        ids = core.find_orgs_by_name(tx, org_name)
        oid = ids[0] if len(ids) == 1 else None
    if oid is None and (org_name or domains):
        oid = core.upsert_org(tx, name=org_name, domains=domains, kind=CONTACT_ORG_KINDS.get(rel_type),
                              source=source, source_ref=sref)["org_id"]
    role = (data.get("role") or "").strip() or None
    res = core.resolve_person(tx, emails=[email] if email else [], name=name, name_source="import", org_id=oid,
                              role=role, title=role, source=source, source_ref=sref)
    pid = res["person_id"]
    if pid is None:
        return {"action": "skipped", "reason": "not a person", "email": email}
    status = (data.get("status") or "").strip().lower()
    rel = core.set_relationship(
        tx, person_id=pid, type=rel_type, cadence_days=_int(data.get("cadence")),
        next_step=(data.get("next") or "").strip() or None,
        next_step_due=(data.get("followUp") or "").strip() or None,
        stage="dormant" if status in ("dormant", "inactive", "paused") else None,
        notes=(data.get("context") or "").strip() or None, source=source, source_ref=sref)
    todo = (data.get("todo") or "").strip()
    if todo and rel["relationship_id"]:
        tx.add_source("relationship", rel["relationship_id"], "dashboard_todo", todo, field="next_step")
    last = (data.get("last") or "").strip()
    if last and options.get("seed_last_touch", True):
        channel, direction = LAST_WHAT.get((data.get("lastWhat") or "").strip().lower(), ("other", None))
        core.record_touch(tx, person_id=pid, org_id=oid, channel=channel, direction=direction, at=last,
                          source=source, source_ref=f"{sref}:{last}", event_key=f"dashboard:{sref}:{last}")
    out.update(action="created" if res["created"] else "updated", person_id=pid, org_id=oid,
               relationship_id=rel["relationship_id"])
    return out


def import_quickbooks_customer(tx: Tx, row: dict, *, mapping=None, options=None, source="quickbooks", ref="") -> dict:
    """A QuickBooks customer: link it to an org (by email domain, then name), keep its ID on the relationship.

    Amounts stay in QuickBooks. An accounts-payable address becomes a billing email on the org; a named
    payer becomes a person with a billing role.
    """
    cfg = tx.crm.config
    cid = str(row.get("id") or row.get("Id") or row.get("customer_id") or "").strip()
    display = (row.get("display_name") or row.get("DisplayName") or row.get("name") or "").strip()
    company = (row.get("company_name") or row.get("CompanyName") or "").strip()
    if not cid or not (display or company):
        return {"action": "skipped", "reason": "no customer id or name"}
    if any(n.lower() in (display.lower(), company.lower()) for n in cfg.quickbooks_skip_customers):
        return {"action": "skipped", "reason": "skipped customer", "name": display}
    email = row.get("email") or row.get("primary_email") or row.get("PrimaryEmailAddr")
    if isinstance(email, dict):
        email = email.get("Address")
    emails = [ident.normalize_email(e) for e in _split(email)]
    emails = [e for e in emails if e]
    domains = [ident.split_email(e)[1] for e in emails
               if not ident.is_webmail(ident.split_email(e)[1], cfg.extra_webmail_domains)]
    name = company or display
    oid = None
    for d in domains:
        oid = core.find_org_by_domain(tx, d)
        if oid:
            break
    if oid is None:
        for n in (company, display):
            ids = core.find_orgs_by_name(tx, n) if n else []
            if len(ids) == 1:
                oid = ids[0]
                break
    aliases = [n for n in {display, company} if n]
    if oid is None:
        oid = core.upsert_org(tx, name=name, aliases=aliases, domains=domains, source=source,
                              source_ref=f"customer:{cid}")["org_id"]
        action = "created"
    else:
        core.upsert_org(tx, org_id=oid, aliases=aliases, source=source, source_ref=f"customer:{cid}")
        action = "linked"
    existing = tx.one("SELECT id FROM crm_relationships WHERE org_id = ?", (oid,))
    core.set_relationship(tx, oid, type=None if existing else "client", qb_customer_ids=[cid],
                          source=source, source_ref=f"customer:{cid}")
    contact_name = " ".join(p for p in (row.get("given_name") or row.get("GivenName"),
                                        row.get("family_name") or row.get("FamilyName")) if p) or None
    for e in emails:
        kind = ident.classify_address(e, contact_name, extra_role_localparts=cfg.extra_role_localparts)
        if kind == "ap":
            core.upsert_org(tx, org_id=oid, billing_emails=[e], source=source, source_ref=f"customer:{cid}")
        elif kind == "person":
            core.resolve_person(tx, emails=[e], name=contact_name, name_source="quickbooks", org_id=oid,
                                role="billing", source=source, source_ref=f"customer:{cid}")
    return {"action": action, "org_id": oid, "name": name, "customer_id": cid}


def import_fireflies_contact(tx: Tx, row: dict, *, mapping=None, options=None, source="fireflies", ref="") -> dict:
    email = ident.normalize_email(row.get("email"))
    if not email:
        return {"action": "skipped", "reason": "no email"}
    name = row.get("name") or row.get("displayName")
    res = core.resolve_person(tx, emails=[email], name=name, name_source="fireflies", source=source,
                              source_ref="contacts")
    if res["person_id"] is None:
        return {"action": "skipped", "reason": "not a person", "email": email,
                "kind": (res["ignored_addresses"] or [{}])[0].get("kind")}
    return {"action": "created" if res["created"] else "matched", "person_id": res["person_id"],
            "matched_by": res["matched_by"], "email": email}


# --- the network map ------------------------------------------------------------------------------
# The relationship map page holds one object, {orgs, edges, cats, meta}. It is expanded into rows: its
# groups, then its nodes (firms, and individual contacts drawn as nodes of their own), then its links.

# The map's link codes as org link kinds. "backs" is read as invests: the map does not say who owns what.
MAP_LINK_KINDS = {"backs": "invests", "dd": "diligence", "svc": "service", "partner": "partner",
                  "customer": "customer", "board": "board", "deal": "deal_interest", "comp": "competes_with"}
# Defaults for options.relationship_types: the relationship a group's firms get when they have none yet.
MAP_RELATIONSHIP_TYPES = {"cpe": "client", "cadv": "client", "port": "portfolio"}
# Defaults for options.org_kinds: the kind of a firm the CRM does not have yet, by group (else "other").
MAP_ORG_KINDS = {"cpe": "pe_firm", "inv": "pe_firm", "port": "company", "tgt": "company", "co": "company",
                 "eco": "company", "ops": "company"}


def map_data_from_html(text: str) -> dict:
    """The map's data object from the page's saved HTML (the JSON assigned to window.D)."""
    m = re.search(r"window\.D\s*=\s*", text)
    if not m:
        raise CRMError("this page has no window.D: save the relationship map page itself, or export its data")
    try:
        data, _ = json.JSONDecoder().raw_decode(text, m.end())
    except ValueError as exc:
        raise CRMError(f"window.D is not plain JSON: {exc}") from exc
    if not isinstance(data, dict) or "orgs" not in data:
        raise CRMError("window.D has no orgs")
    return data


def network_map_rows(rows: list, options: dict | None = None) -> list[dict]:
    """The map's data object, expanded into category, node and link rows. Rows already expanded pass through."""
    if not (len(rows) == 1 and isinstance(rows[0], dict) and "orgs" in rows[0]):
        return rows
    data, options = rows[0], options or {}
    nodes = [n for n in data.get("orgs") or [] if isinstance(n, dict) and n.get("id")]
    lasts = [str(n["last"]) for n in nodes if n.get("last")]
    through = options.get("through") or (data.get("meta") or {}).get("through") or (max(lasts) if lasts else None)
    if not through:
        raise CRMError("give options.through: the date the map's counts run to")
    out: list[dict] = []
    for i, (key, label) in enumerate((data.get("cats") or {}).items()):
        if isinstance(label, dict):
            label = label.get("label")
        out.append({"part": "category", "key": key, "label": label or key, "sort": i})
    by_id = {}
    for n in nodes:
        by_id[n["id"]] = {"id": n["id"], "label": n.get("label"), "dom": n.get("dom"), "person": bool(n.get("person"))}
        out.append({"part": "node", "through": through,
                    **{k: v for k, v in n.items() if k not in ("logo", "mono", "w", "recency", "cats")}})
    for e in data.get("edges") or []:
        out.append({"part": "link", "a": by_id.get(e.get("a")) or {"id": e.get("a")},
                    "b": by_id.get(e.get("b")) or {"id": e.get("b")}, "k": e.get("k"), "l": e.get("l")})
    return out


def import_network_map(tx: Tx, row: dict, *, mapping=None, options=None, source="network_map", ref="") -> dict:
    """One row of the expanded map: a category, a node or a link."""
    part = row.get("part")
    if part == "category":
        core.set_category(tx, row.get("key"), row.get("label"), sort=row.get("sort"))
        return {"action": "category", "key": row.get("key")}
    if part == "node":
        return _import_map_node(tx, row, options or {}, source)
    if part == "link":
        return _import_map_link(tx, row, source)
    return {"action": "skipped", "reason": f"unknown part {part!r}"}


def _map_org(tx: Tx, ref: dict, source: str) -> int | None:
    """The CRM org of a map node: the one this source created or matched before, else by domain and name."""
    row = tx.one("SELECT record_id FROM crm_sources WHERE record_type = 'org' AND source = ? AND source_ref = ? "
                 "ORDER BY id LIMIT 1", (source, str(ref.get("id"))))
    if row:
        return core.canonical_org(tx, row["record_id"])
    return core.find_org(tx, name=ref.get("label"), domain=ref.get("dom"))


def _map_person(tx: Tx, ref: dict, source: str) -> int | None:
    row = tx.one("SELECT record_id FROM crm_sources WHERE record_type = 'person' AND source = ? AND source_ref = ? "
                 "ORDER BY id LIMIT 1", (source, str(ref.get("id"))))
    return core.canonical_person(tx, row["record_id"]) if row else None


def _baseline(row: dict, source: str) -> dict:
    return {"source": source, "source_ref": str(row.get("id")), "through": row["through"],
            "meetings": _int(row.get("n")) or 0,
            "emails": _int(row.get("e")) or 0, "first_at": row.get("first") or None,
            "last_at": row.get("last") or None, "recent": row.get("recent") or [], "note": row.get("note") or None}


def _set_map_category(tx: Tx, table: str, rid: int, cat: str | None) -> str | None:
    """The map's group, unless the record already has another one (an edit in the CRM wins)."""
    current = tx.get(table, rid)["category"]
    if cat and not current:
        tx.update(table, rid, {"category": core.check_category(tx, cat)})
    return current if current and current != cat else None


def _import_map_node(tx: Tx, row: dict, options: dict, source: str) -> dict:
    label = (row.get("label") or "").strip()
    nid = str(row.get("id"))
    cat = (row.get("cat") or "").strip() or None
    if not label:
        return {"action": "skipped", "reason": "no label", "node": nid}
    if row.get("person"):
        pid = _map_person(tx, row, source)
        created = False
        if pid is None:
            if not ident.name_parts(label):
                return {"action": "skipped", "reason": "an individual's node needs a full name", "node": nid}
            r = core.resolve_person(tx, name=label, name_source="import", source=source, source_ref=nid)
            pid, created = r["person_id"], r["created"]
        tx.add_source("person", pid, source, nid)
        kept = _set_map_category(tx, "crm_people", pid, cat)
        core.set_baseline(tx, "person", pid, **_baseline(row, source))
        out = {"action": "created" if created else "matched", "person_id": pid, "node": nid}
        if kept:
            out["category_kept"] = kept
        return out

    dom = (row.get("dom") or "").strip() or None
    existing = _map_org(tx, row, source)
    kinds = {**MAP_ORG_KINDS, **(options.get("org_kinds") or {})}
    if existing:
        oid, created = existing, False
        if core.find_org(tx, name=label, domain=dom) == oid:
            # Matching again by domain and name names a placeholder org (one named after its domain) and
            # keeps the map's label as an alias of a differently named one; it never renames a real name.
            core.upsert_org(tx, name=label, domains=[dom] if dom else None, source=source, source_ref=nid)
        elif dom:
            core.upsert_org(tx, org_id=oid, domains=[dom], source=source, source_ref=nid)
    else:
        res = core.upsert_org(tx, name=label, domains=[dom] if dom else None, kind=kinds.get(cat, "other"),
                              source=source, source_ref=nid)
        oid, created = res["org_id"], res["created"]
    tx.add_source("org", oid, source, nid)
    out: dict = {"action": "created" if created else "matched", "org_id": oid, "node": nid}
    kept = _set_map_category(tx, "crm_orgs", oid, cat)
    if kept:
        out["category_kept"] = kept
    core.set_baseline(tx, "org", oid, **_baseline(row, source))

    rel_types = options.get("relationship_types", MAP_RELATIONSHIP_TYPES) or {}
    if cat in rel_types and not tx.one("SELECT 1 FROM crm_relationships WHERE org_id = ?", (oid,)):
        core.set_relationship(tx, oid, type=rel_types[cat], source=source, source_ref=nid)
        out["relationship"] = rel_types[cat]

    seen: dict[int, tuple[int, list[str]]] = {}
    skipped: dict[str, int] = {}
    for p in row.get("ppl") or []:
        pname = str(p.get("name") or "").strip()
        if "@" in pname:
            email = ident.normalize_email(pname)
            domain = ident.split_email(email)[1] if email else ""
            if not email or "." not in (domain or "") or "*" in email or "…" in email:
                skipped["partial_email"] = skipped.get("partial_email", 0) + 1
                continue
            r = core.resolve_person(tx, emails=[email], org_id=oid, name_source="import", source=source,
                                    source_ref=nid)
        elif ident.name_parts(pname):
            r = core.resolve_person(tx, name=pname, name_source="import", org_id=oid, source=source,
                                    source_ref=nid)
        else:
            skipped["first_name_only"] = skipped.get("first_name_only", 0) + 1
            continue
        if not r["person_id"]:
            skipped["not_a_person"] = skipped.get("not_a_person", 0) + 1
            continue
        # One person can be listed twice on a node (by name and by address): their counts add up.
        meetings, notes = seen.get(r["person_id"], (0, []))
        note = str(p.get("r") or "").strip()
        seen[r["person_id"]] = (meetings + (_int(p.get("n")) or 0), notes + [note] if note and note not in notes
                                else notes)
    for pid, (meetings, notes) in seen.items():
        core.set_baseline(tx, "person", pid, source=source, source_ref=nid, through=row["through"],
                          meetings=meetings, note="; ".join(notes) or None)
    out["people"] = len(seen)
    if skipped:
        out["people_skipped"] = skipped
    return out


def _import_map_link(tx: Tx, row: dict, source: str) -> dict:
    a, b = row.get("a") or {}, row.get("b") or {}
    if a.get("person") or b.get("person"):
        return {"action": "skipped", "reason": "a link to an individual's node is not an org link",
                "link": f"{a.get('id')}->{b.get('id')}"}
    from_id, to_id = _map_org(tx, a, source), _map_org(tx, b, source)
    if from_id is None or to_id is None:
        return {"action": "skipped", "reason": "a node of this link was not imported",
                "link": f"{a.get('id')}->{b.get('id')}"}
    if from_id == to_id:
        return {"action": "skipped", "reason": "both ends are one org in the CRM",
                "link": f"{a.get('id')}->{b.get('id')}"}
    kind = MAP_LINK_KINDS.get(str(row.get("k") or ""), "other")
    lid = core.add_org_link(tx, from_id, to_id, kind=kind, label=(row.get("l") or "").strip() or None,
                            source=source)
    return {"action": "linked", "link_id": lid, "kind": kind}


IMPORTERS: dict[str, tuple[Callable, str]] = {
    "orgs": (import_org_row, "import"),
    "people": (import_person_row, "import"),
    "dashboard_partners": (import_dashboard_partner, "dashboard"),
    "dashboard_contacts": (import_dashboard_contact, "dashboard"),
    "quickbooks_customers": (import_quickbooks_customer, "quickbooks"),
    "fireflies_contacts": (import_fireflies_contact, "fireflies"),
    "network_map": (import_network_map, "network_map"),
}
# Formats whose input is one document, expanded into rows before the import.
EXPANDERS: dict[str, Callable] = {"network_map": network_map_rows}


def run_import(crm, fmt: str, rows: list[dict], *, caller: str, dry_run: bool = True, mapping: dict | None = None,
               options: dict | None = None, source: str | None = None, show_rows: int = 25) -> dict:
    if fmt not in IMPORTERS:
        raise CRMError(f"format must be one of {list(IMPORTERS)}")
    fn, default_source = IMPORTERS[fmt]
    source = source or default_source
    if fmt in EXPANDERS:
        rows = EXPANDERS[fmt](rows, options)
    results, errors = [], []
    with crm.write(caller, f"crm_import:{fmt}", dry_run=dry_run) as tx:
        for i, row in enumerate(rows):
            try:
                with tx.savepoint():
                    res = fn(tx, row, mapping=mapping, options=options, source=source)
            except (CRMError, sqlite3.IntegrityError) as exc:
                errors.append({"row": i, "error": getattr(exc, "code", "integrity"), "message": str(exc)})
                continue
            res["row"] = i
            results.append(res)
        changes = tx.changes()
        batch_id = tx.root_batch_id
    summary: dict[str, dict[str, int]] = {}
    for c in changes:
        if c["table"] in ("crm_sources", "crm_changes"):
            continue
        summary.setdefault(c["table"], {}).setdefault(c["op"], 0)
        summary[c["table"]][c["op"]] += 1
    actions: dict[str, int] = {}
    skipped: dict[str, int] = {}
    for r in results:
        actions[r["action"]] = actions.get(r["action"], 0) + 1
        for why, n in (r.get("people_skipped") or {}).items():
            skipped[why] = skipped.get(why, 0) + n
    out = {
        "dry_run": dry_run, "format": fmt, "rows": len(rows), "actions": actions, "errors": errors,
        "changes_by_table": summary, "row_results": results[:show_rows],
    }
    if skipped:
        out["people_skipped"] = skipped
    if dry_run:
        out["note"] = "Nothing was written. Run again with dry_run=false to apply."
    else:
        out["batch_id"] = batch_id
        out["note"] = f"Applied. Undo with crm_undo(batch_id='{batch_id}')."
    return out
