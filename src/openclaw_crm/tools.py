"""The CRM's tools, for agents. Register them on the openclaw-ie MCP server with ``register(server, crm)``,
or run ``crm serve`` for a standalone server.

Reads return JSON. Writes take a ``caller`` (who is making the change), return the changed
record and a ``batch_id``, and can be reversed with ``crm_undo``. Automated callers cannot
change a person marked do_not_contact.
"""

from __future__ import annotations

import functools
import sqlite3
from typing import Any, Callable

from . import core, importers, queries
from .db import CRMError, Invalid
from .service import CRM

INSTRUCTIONS = """OpenClaw CRM: the system of record for organizations, people, affiliations, relationships
(type, tier, stage, cadence, next step) and touches (email, meeting, call, text, invoice).
Look things up with crm_search, crm_get_org and crm_get_person instead of querying other lists.
crm_due gives who is past their touch cadence; crm_pipeline gives counts by stage and tier.
Every write needs caller: who you are ('daily-brief', 'maya', 'claude-chat'...), or '{human}' when the
owner asked for this change themselves. Each write returns a batch_id that crm_undo reverses.
Respect conflict_flag (no prospect outreach) and do_not_contact (no outreach; only '{human}' may edit).
Touches hold subject lines only; never put message bodies in the CRM. Outreach stays as drafts."""


def instructions(crm: CRM) -> str:
    return INSTRUCTIONS.format(human=(crm.config.human_callers or ["owner"])[0])


try:  # mcp 2.x shows a ToolError's message to the model; other exceptions are masked as crashes
    from mcp.server.mcpserver.exceptions import ToolError as _ToolError
except ImportError:  # pragma: no cover
    try:
        from mcp.server.fastmcp.exceptions import ToolError as _ToolError
    except ImportError:
        _ToolError = ValueError


def _err(exc: Exception) -> Exception:
    code = getattr(exc, "code", "database_error")
    return _ToolError(f"{code}: {exc}")


def _safe(fn: Callable) -> Callable:
    """Turn database errors into tool errors the agent can read (CRMErrors are converted in each tool)."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except sqlite3.Error as exc:
            raise _err(exc) from exc
    return wrapper


def build_tools(crm: CRM) -> list[tuple[Callable, bool]]:
    """The tool functions bound to a CRM, each with whether it is read-only."""

    def _read(fn, **kw):
        try:
            with crm.read() as conn:
                return fn(conn, **kw)
        except CRMError as exc:
            raise _err(exc) from exc

    def _org_id(tx_or_conn, org_id=None, org_name=None, org_domain=None) -> int:
        return queries.resolve_org_id(tx_or_conn.conn if hasattr(tx_or_conn, "conn") else tx_or_conn,
                                      org_id=org_id, name=org_name, domain=org_domain)

    def crm_search(query: str | None = None, record_type: str = "any", kind: str | None = None,
                   relationship_type: str | None = None, tier: str | None = None, stage: str | None = None,
                   tag: str | None = None, domain: str | None = None, email: str | None = None,
                   conflict: bool | None = None, limit: int = 25) -> dict:
        """Find orgs or people by name, domain, email, org kind, relationship type, tier, stage or tag.

        record_type: 'any', 'org' or 'person'. kind: pe_firm, company, search_firm, bank_consultant,
        expert_network, other. relationship_type: sponsor, client, portfolio, prospect, relationship,
        vendor, channel. tier: A, B, C, Pass. stage: target, contacted, meeting, proposal, engaged, dormant.
        Filters on kind/type/tier/stage also find the people at matching orgs.
        """
        return _read(queries.search, query=query, record_type=record_type, kind=kind, rel_type=relationship_type,
                     tier=tier, stage=stage, tag=tag, domain=domain, email=email, conflict=conflict, limit=limit)

    def crm_get_org(org_id: int | None = None, name: str | None = None, domain: str | None = None,
                    recent_touches: int = 10) -> dict:
        """One org with its relationship, people (current and former), last touch, recent touches,
        touch counts by quarter, PE owner, portfolio companies, links and the linked OpenClaw entity.
        Give org_id, or a name or domain."""
        return _read(queries.get_org, org_id=org_id, name=name, domain=domain, touches=recent_touches,
                     entities=crm.entities)

    def crm_get_person(person_id: int | None = None, email: str | None = None, name: str | None = None,
                       recent_touches: int = 10) -> dict:
        """One person with emails (work first), phones, affiliations, last touch and recent touches.
        Give person_id, or an email or name."""
        return _read(queries.get_person, person_id=person_id, email=email, name=name, touches=recent_touches)

    def crm_due(as_of: str | None = None, types: list[str] | None = None, people_per_org: int = 3) -> dict:
        """Orgs past their touch cadence (days since last touch over cadence_days), grouped by relationship
        type with sponsors first, each with its people most recently touched; plus next steps due.
        Safe to snapshot: work emails only, no phones. as_of is YYYY-MM-DD (default today, Pacific)."""
        return _read(queries.due, as_of=as_of, types=types, people_per_org=people_per_org)

    def crm_pipeline(relationship_type: str | None = None) -> dict:
        """Counts by stage and tier (and stage by tier), and the orgs in each stage, for the dashboard.
        relationship_type narrows it, e.g. 'prospect'."""
        return _read(queries.pipeline, rel_type=relationship_type)

    def crm_dashboard_snapshot(types: list[str] | None = None) -> dict:
        """The partner list in the dashboard's data/portfolio/partners document shape, built from the CRM:
        one document per org with a relationship of the given types (default sponsor, client,
        relationship). No phones and no personal emails. The daily brief writes this to the dashboard."""
        return _read(queries.dashboard_snapshot, types=types)

    def crm_upsert_org(caller: str, org_id: int | None = None, name: str | None = None, kind: str | None = None,
                       domains: list[str] | None = None, website: str | None = None, entity_id: int | None = None,
                       segment: str | None = None, hq: str | None = None, aliases: list[str] | None = None,
                       tags: list[str] | None = None, notes: str | None = None, conflict_flag: bool | None = None,
                       conflict_note: str | None = None, billing_emails: list[str] | None = None,
                       clear: list[str] | None = None) -> dict:
        """Create or update an org. Without org_id it matches by domain, then name, before creating.
        Links to the OpenClaw entity with the same domain or name. Lists (domains, aliases, tags,
        billing_emails) are added to; clear names fields to empty. A domain owned by another org is
        reported in domain_conflicts, not moved: merge the orgs with crm_review_queue action 'merge'."""
        try:
            with crm.write(caller, "crm_upsert_org") as tx:
                res = core.upsert_org(tx, org_id=org_id, name=name, kind=kind, domains=domains, website=website,
                                      entity_id=entity_id, segment=segment, hq=hq, aliases=aliases, tags=tags,
                                      notes=notes, conflict_flag=conflict_flag, conflict_note=conflict_note,
                                      billing_emails=billing_emails, clear=clear or (),
                                      source="manual" if tx.is_human else "agent", source_ref=caller)
                batch = tx.root_batch_id
            with crm.read() as conn:
                record = queries.get_org(conn, org_id=res["org_id"], touches=3, entities=crm.entities)
        except CRMError as exc:
            raise _err(exc) from exc
        return {"batch_id": batch, **res, "record": record}

    def crm_upsert_person(caller: str, person_id: int | None = None, full_name: str | None = None,
                          emails: list[str] | None = None, phones: list[str] | None = None,
                          title: str | None = None, linkedin: str | None = None, notes: str | None = None,
                          tags: list[str] | None = None, do_not_contact: bool | None = None,
                          org_id: int | None = None, org_domain: str | None = None, org_name: str | None = None,
                          role: str | None = None, is_primary: bool | None = None, start_date: str | None = None,
                          end_date: str | None = None, clear: list[str] | None = None) -> dict:
        """Create or update a person and, with org_id/org_domain/org_name, their affiliation (role such as
        partner, principal, CEO, board; end_date when they leave). Without person_id the identity rules
        run first: exact email match, then same domain and name; a same name elsewhere is queued for
        review, never merged. Role, conference-room and accounts-payable mailboxes are refused."""
        try:
            with crm.write(caller, "crm_upsert_person") as tx:
                res = core.upsert_person(tx, person_id=person_id, full_name=full_name, emails=emails, phones=phones,
                                         title=title, linkedin=linkedin, notes=notes, tags=tags,
                                         do_not_contact=do_not_contact, org_id=org_id, org_domain=org_domain,
                                         org_name=org_name, role=role, is_primary=is_primary,
                                         start_date=start_date, end_date=end_date, clear=clear or (),
                                         source_ref=caller)
                batch = tx.root_batch_id
            with crm.read() as conn:
                record = queries.get_person(conn, person_id=res["person_id"], touches=3)
        except CRMError as exc:
            raise _err(exc) from exc
        return {"batch_id": batch, **res, "record": record}

    def crm_log_touch(caller: str, channel: str = "call", at: str | None = None, subject: str | None = None,
                      person_ids: list[int] | None = None, emails: list[str] | None = None,
                      org_id: int | None = None, org_name: str | None = None,
                      direction: str = "both") -> dict:
        """Record a touch the sync jobs cannot see: a phone call, an in-person meeting, a text from
        another phone. channel: call, meeting, email, text, other. at: ISO date or time (default now).
        Give the people (person_ids or emails of known people) and/or the org. subject is a short
        label, never the content of the conversation."""
        from . import timeutil
        import uuid
        try:
            with crm.write(caller, "crm_log_touch") as tx:
                pids = [core.canonical_person(tx, p) for p in person_ids or []]
                for e in emails or []:
                    pid = core.find_person_by_email(tx, e)
                    if pid is None:
                        raise Invalid(f"no person has the email {e}; add them with crm_upsert_person first")
                    pids.append(pid)
                oid = _org_id(tx, org_id, org_name) if (org_id is not None or org_name) else None
                if not pids and oid is None:
                    raise Invalid("give person_ids, emails or an org")
                ref = uuid.uuid4().hex[:12]
                when = at or timeutil.now_iso()
                touches = []
                for pid in pids or [None]:
                    tid, status = core.record_touch(tx, person_id=pid, org_id=oid, channel=channel,
                                                    direction=direction, at=when, subject=subject,
                                                    source="manual", source_ref=f"{ref}:{pid}",
                                                    event_key=f"manual:{ref}")
                    touches.append({"touch_id": tid, "person_id": pid, "status": status})
                batch = tx.root_batch_id
        except CRMError as exc:
            raise _err(exc) from exc
        return {"batch_id": batch, "touches": touches}

    def crm_set_relationship(caller: str, org_id: int | None = None, org_name: str | None = None,
                             org_domain: str | None = None, type: str | None = None, tier: str | None = None,
                             stage: str | None = None, cadence_days: int | None = None,
                             next_step: str | None = None, next_step_due: str | None = None,
                             owner_org_id: int | None = None, owner_org_name: str | None = None,
                             conflict_flag: bool | None = None, conflict_note: str | None = None,
                             qb_customer_ids: list[str] | None = None, notes: str | None = None,
                             clear: list[str] | None = None) -> dict:
        """Set the relationship to an org: type (sponsor, client, portfolio, prospect, relationship, vendor,
        channel), tier (A, B, C, Pass), stage (target, contacted, meeting, proposal, engaged, dormant),
        cadence_days, next_step and next_step_due (YYYY-MM-DD), PE owner, conflict flag and note,
        QuickBooks customer IDs. Creating a relationship needs a type; cadence defaults by type
        (sponsor 14, client 60, relationship 90, prospect none until tier A or B, then 90).
        clear lists fields to empty, e.g. ['next_step', 'next_step_due'] once a step is done."""
        try:
            with crm.write(caller, "crm_set_relationship") as tx:
                oid = _org_id(tx, org_id, org_name, org_domain)
                owner = _org_id(tx, owner_org_id, owner_org_name) if (owner_org_id is not None or owner_org_name) \
                    else None
                res = core.set_relationship(tx, oid, type=type, tier=tier, stage=stage, cadence_days=cadence_days,
                                            next_step=next_step, next_step_due=next_step_due, owner_org_id=owner,
                                            conflict_flag=conflict_flag, conflict_note=conflict_note,
                                            qb_customer_ids=qb_customer_ids, notes=notes, clear=clear or (),
                                            source="manual" if tx.is_human else "agent", source_ref=caller)
                batch = tx.root_batch_id
            with crm.read() as conn:
                record = queries.get_org(conn, org_id=res["org_id"], touches=3, entities=crm.entities)
        except CRMError as exc:
            raise _err(exc) from exc
        return {"batch_id": batch, **res, "record": {k: record[k] for k in ("org", "relationship", "last_touch")}}

    def crm_review_queue(action: str = "list", caller: str | None = None, review_id: int | None = None,
                         resolution: str | None = None, keep: str | None = None, record_type: str = "person",
                         keep_id: int | None = None, merge_id: int | None = None, limit: int = 20) -> dict:
        """Merge candidates and merges.

        action 'list': open review items (people or orgs that may be the same), both sides summarized.
        action 'resolve': review_id plus resolution 'same' (merge), 'moved' (merge and end the older
          affiliation: the person changed firms) or 'different' (never suggest again); keep 'a' or 'b'.
        action 'merge': merge two records directly: record_type ('person' or 'org'), keep_id, merge_id.
        action 'history': recent merges; undo one with crm_undo(merge_id=...).
        resolve and merge need caller."""
        try:
            if action == "list":
                with crm.read() as conn:
                    return queries.review_items(conn, limit=limit)
            if action == "history":
                with crm.read() as conn:
                    return queries.merge_history(conn, limit=limit)
            if not caller:
                raise Invalid("caller is required for resolve and merge")
            if action == "resolve":
                if review_id is None or not resolution:
                    raise Invalid("resolve needs review_id and resolution")
                with crm.write(caller, "crm_review_queue") as tx:
                    res = core.resolve_review(tx, review_id, resolution, keep=keep)
                    batch = tx.root_batch_id
                return {"batch_id": batch, **res}
            if action == "merge":
                if keep_id is None or merge_id is None:
                    raise Invalid("merge needs keep_id and merge_id")
                with crm.write(caller, "crm_review_queue") as tx:
                    fn = core.merge_people if record_type == "person" else core.merge_orgs
                    mid = fn(tx, keep_id, merge_id, reason="manual", by=caller)
                    batch = tx.root_batch_id
                return {"batch_id": batch, "merge_id": mid, "kept_id": keep_id, "merged_id": merge_id}
            raise Invalid("action must be list, resolve, merge or history")
        except CRMError as exc:
            raise _err(exc) from exc

    def crm_import(caller: str, format: str, rows: list[dict[str, Any]] | None = None, csv_text: str | None = None,
                   path: str | None = None, mapping: dict[str, str] | None = None,
                   options: dict[str, Any] | None = None, dry_run: bool = True) -> dict:
        """Bulk import with a dry-run preview first (the default): the preview runs the whole import and
        rolls it back, so it shows exactly what would change and writes nothing.

        format: 'orgs' (prospect sheet, market maps), 'people', 'dashboard_partners' (the dashboard's
        data/portfolio/partners documents), 'quickbooks_customers', 'fireflies_contacts'.
        Give rows (a list of objects), csv_text, or a path on the CRM's machine.
        mapping: {field: column} when headers differ, e.g. {"name": "Company", "tier": "Owner tier"}.
        options for 'orgs': default_kind (e.g. 'company'), relationship_tiers (default ['A','B']: only
        those tiers get a relationship), relationship_type (default 'prospect'), tags.
        options for 'dashboard_partners': seed_last_touch (default true)."""
        try:
            data = importers.load_rows(rows=rows, path=path, text=csv_text)
            return importers.run_import(crm, format, data, caller=caller, dry_run=dry_run, mapping=mapping,
                                        options=options)
        except CRMError as exc:
            raise _err(exc) from exc

    def crm_undo(caller: str | None = None, batch_id: str | None = None, merge_id: int | None = None,
                 force: bool = False, limit: int = 20) -> dict:
        """Reverse a write. batch_id is what every write returned; merge_id undoes one merge (see
        crm_review_queue action 'history'). Refuses if the records changed since, unless force.
        With neither, lists recent write batches."""
        try:
            if batch_id is None and merge_id is None:
                with crm.read() as conn:
                    return queries.recent_batches(conn, limit=limit)
            if not caller:
                raise Invalid("caller is required to undo")
            if merge_id is not None:
                with crm.read() as conn:
                    row = conn.execute("SELECT batch_id, undone_at FROM crm_merges WHERE id = ?", (merge_id,)).fetchone()
                if row is None:
                    raise Invalid(f"merge {merge_id} not found")
                batch_id = row["batch_id"]
            return crm.undo(batch_id, caller, force=force)
        except CRMError as exc:
            raise _err(exc) from exc

    return [
        (crm_search, True), (crm_get_org, True), (crm_get_person, True), (crm_due, True), (crm_pipeline, True),
        (crm_dashboard_snapshot, True), (crm_upsert_org, False), (crm_upsert_person, False),
        (crm_log_touch, False), (crm_set_relationship, False), (crm_review_queue, False), (crm_import, False),
        (crm_undo, False),
    ]


def register(server, crm: CRM | None = None) -> CRM:
    """Add the CRM tools to an MCP server (MCPServer in mcp 2.x, FastMCP in 1.x)."""
    crm = crm or CRM()
    try:
        from mcp.types import ToolAnnotations
    except ImportError:  # pragma: no cover
        ToolAnnotations = None
    for fn, read_only in build_tools(crm):
        fn = _safe(fn)
        kwargs = {}
        if ToolAnnotations is not None:
            kwargs["annotations"] = ToolAnnotations(readOnlyHint=read_only, destructiveHint=False,
                                                    idempotentHint=read_only, openWorldHint=False)
        try:
            server.tool(name=fn.__name__, **kwargs)(fn)
        except TypeError:
            server.tool(name=fn.__name__)(fn)
    return crm


__all__ = ["INSTRUCTIONS", "build_tools", "instructions", "register"]
