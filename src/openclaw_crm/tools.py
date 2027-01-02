"""The CRM's tools, for agents. Register them on the openclaw-ie MCP server with ``register(server, crm)``,
or run ``crm serve`` for a standalone server.

Reads return JSON. Writes take a ``caller`` (who is making the change), return the changed
record and a ``batch_id``, and can be reversed with ``crm_undo``. Automated callers cannot
change a person marked do_not_contact. Every tool checks the caller against the registry in
crm.toml (see access.py): which tools it may use and which data zones it may see.
"""

from __future__ import annotations

import functools
import sqlite3
from typing import Any, Callable

from . import core, importers, outreach, queries
from .access import Access, is_system, redact
from .db import CRMError, Invalid, NotFound, PermissionDenied
from .service import CRM

INSTRUCTIONS = """OpenClaw CRM: the system of record for organizations, people, affiliations, relationships
(with orgs or with people: type, tier, stage, cadence, next step), touches, opportunities and the notes
agents prepare. Look things up with crm_search, crm_get_org and crm_get_person instead of other lists.
crm_due gives who is past their touch cadence; crm_pipeline gives stages, tiers and open opportunities.
Before preparing any note, call crm_can_contact; after, call crm_log_outbound.
Pass caller on every call: who you are ('daily-brief', 'comms-desk', 'assistant'...), or '{human}' when the
owner asked for this change themselves. Client-zone records are returned only to callers registered for
that client. Each write returns a batch_id that crm_undo reverses.
Respect conflicts (no prospect outreach) and do_not_contact (no outreach; only '{human}' may edit).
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
    """Turn CRM and database errors into tool errors the agent can read."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (CRMError, sqlite3.Error) as exc:
            raise _err(exc) from exc
    return wrapper


def build_tools(crm: CRM) -> list[tuple[Callable, bool]]:
    """The tool functions bound to a CRM, each with whether it is read-only. They raise CRMError on bad input."""

    def who(caller: str | None, tool: str, *, required: bool) -> tuple[str | None, Access]:
        pinned = getattr(crm, "pinned_caller", None)
        if pinned:
            if caller and caller.strip() != pinned:
                raise PermissionDenied(f"this server runs as {pinned!r}; it cannot act as {caller!r}")
            caller = pinned
        if caller and is_system(caller):
            raise PermissionDenied(f"caller names starting with {caller.split(':')[0]!r} are reserved for sync jobs")
        if required and not (caller and caller.strip()):
            raise Invalid("caller is required: say who you are, e.g. 'daily-brief', 'comms-desk' or 'assistant'")
        access = crm.access_for(caller)
        access.check_tool(tool)
        return caller, access

    def read(tool: str, caller: str | None, fn, **kw):
        _, access = who(caller, tool, required=False)
        with crm.read() as conn:
            return redact(fn(conn, access=access, **kw), access)

    def org_id_of(conn, org_id=None, org_name=None, org_domain=None) -> int:
        return queries.resolve_org_id(conn, org_id=org_id, name=org_name, domain=org_domain)

    def maybe_org(conn, org_id=None, org_name=None, org_domain=None) -> int | None:
        if org_id is None and not org_name and not org_domain:
            return None
        return org_id_of(conn, org_id, org_name, org_domain)

    def person_id_of(conn, person_id=None, email=None, name=None) -> int:
        return queries.resolve_person_id(conn, person_id=person_id, email=email, name=name)

    def maybe_person(conn, person_id=None, email=None) -> int | None:
        if person_id is None and not email:
            return None
        return person_id_of(conn, person_id, email)

    def source_of(tx) -> str:
        return "manual" if tx.is_human else "agent"

    def zone_org(conn, zone_client) -> int | None:
        """The client org named by zone_client (an org id or name)."""
        if zone_client is None or zone_client == "":
            return None
        if isinstance(zone_client, int) or str(zone_client).isdigit():
            return int(zone_client)
        return org_id_of(conn, org_name=str(zone_client))

    # --- reads -------------------------------------------------------------------------------------

    def crm_search(query: str | None = None, record_type: str = "any", kind: str | None = None,
                   relationship_type: str | None = None, tier: str | None = None, stage: str | None = None,
                   tag: str | None = None, domain: str | None = None, email: str | None = None,
                   conflict: bool | None = None, limit: int = 25, caller: str | None = None) -> dict:
        """Find orgs or people by name, domain, email, org kind, relationship type, tier, stage or tag.

        record_type: 'any', 'org' or 'person'. kind: pe_firm, company, search_firm, bank_consultant,
        expert_network, other. relationship_type: sponsor, client, portfolio, prospect, relationship,
        vendor, channel, or for people ceo, recruiter, advisor, referral. tier: A, B, C, Pass.
        stage: target, contacted, meeting, proposal, engaged, dormant. Filters on kind/type/tier/stage
        also find the people at matching orgs. caller: who is asking (decides the data zones you see).
        """
        return read("crm_search", caller, queries.search, query=query, record_type=record_type, kind=kind,
                    rel_type=relationship_type, tier=tier, stage=stage, tag=tag, domain=domain, email=email,
                    conflict=conflict, limit=limit)

    def crm_get_org(org_id: int | None = None, name: str | None = None, domain: str | None = None,
                    recent_touches: int = 10, caller: str | None = None) -> dict:
        """One org with its relationship (and stage history), people (current and former), conflicts,
        opportunities, last touch, recent touches, touch counts by quarter, PE owner, portfolio companies,
        links to other orgs and the linked OpenClaw entity. Give org_id, or a name or domain."""
        return read("crm_get_org", caller, queries.get_org, org_id=org_id, name=name, domain=domain,
                    touches=recent_touches, entities=crm.entities)

    def crm_get_person(person_id: int | None = None, email: str | None = None, name: str | None = None,
                       recent_touches: int = 10, caller: str | None = None) -> dict:
        """One person with emails (work first), phones, affiliations, their own relationship (an advised
        CEO, a referral source), last touch, recent touches, opportunities, recent notes agents prepared,
        and whom they referred. Give person_id, or an email or name."""
        return read("crm_get_person", caller, queries.get_person, person_id=person_id, email=email, name=name,
                    touches=recent_touches)

    def crm_due(as_of: str | None = None, types: list[str] | None = None, people_per_org: int = 3,
                caller: str | None = None) -> dict:
        """Orgs and people past their touch cadence (days since last touch over cadence_days), grouped by
        relationship type with sponsors first; each org with its people most recently touched; plus next
        steps due, upcoming, and past (the text names only dates gone by); plus put_off, the ones the owner
        put off until a later date (not due before it: leave them be). Safe to snapshot: work emails only, no phones. as_of is YYYY-MM-DD (default today, Pacific)."""
        return read("crm_due", caller, queries.due, as_of=as_of, types=types, people_per_org=people_per_org)

    def crm_pipeline(relationship_type: str | None = None, caller: str | None = None) -> dict:
        """Counts by stage and tier (and stage by tier), the orgs in each stage, person relationships by type,
        and opportunities (open count and value, by stage and offer). relationship_type narrows the
        relationship part, e.g. 'prospect'."""
        return read("crm_pipeline", caller, queries.pipeline, rel_type=relationship_type)

    def crm_dashboard_snapshot(collection: str = "partners", types: list[str] | None = None,
                               caller: str | None = None) -> dict:
        """Documents for the dashboard, built from the CRM. collection 'partners': the
        data/portfolio/partners shape, one per org relationship of the given types (default sponsor,
        client, relationship). collection 'contacts': the data/portfolio/contacts shape (the relationship
        log), one per person-level relationship. No phones and no personal emails."""
        return read("crm_dashboard_snapshot", caller, queries.dashboard_snapshot, collection=collection,
                    types=types)

    def crm_can_contact(person_id: int | None = None, email: str | None = None, trigger: str = "event",
                        topic: str | None = None, caller: str | None = None) -> dict:
        """Whether you may prepare a note to this person today. Call it before preparing any note.

        trigger: 'cadence' (a scheduled note), 'event' (a reply or a note prompted by news) or 'request'
        (the owner asked for this note; exempt from the frequency cap). topic: a few words on what the note
        is about, checked against the never-draft topics. Answers allowed, and when not, every reason:
        do_not_contact, never-draft rules (boards and sponsors, tagged people and orgs, topics), open
        conflicts, the cap of one unrequested note per person in 14 days across all agents, and for
        scheduled notes the audience cadence. next_allowed says when a cap or cadence lifts."""
        caller, access = who(caller, "crm_can_contact", required=False)
        with crm.read() as conn:
            pid = person_id_of(conn, person_id, email)
            return redact(outreach.can_contact(conn, crm.config, person_id=pid, agent=caller, trigger=trigger,
                                               topic=topic, access=access), access)

    def crm_paths(person_id: int | None = None, email: str | None = None, org_id: int | None = None,
                  org_name: str | None = None, org_domain: str | None = None, limit: int = 20,
                  caller: str | None = None) -> dict:
        """Warm paths to a person or an org: who the owner knows there and who can introduce them
        (colleagues, former colleagues, people at linked orgs such as the PE owner, people met in the same
        meetings or threads, the referrer), warmest first, with the last touch on each link."""
        caller, access = who(caller, "crm_paths", required=False)
        with crm.read() as conn:
            pid = maybe_person(conn, person_id, email)
            oid = None if pid is not None else org_id_of(conn, org_id, org_name, org_domain)
            return redact(outreach.paths(conn, person_id=pid, org_id=oid, limit=limit, access=access), access)

    def crm_attribution(start: str | None = None, end: str | None = None, agent: str | None = None,
                        format: str | None = None, detail: bool = False, caller: str | None = None) -> dict:
        """What notes led to, for notes prepared between start and end (YYYY-MM-DD; default the last 30 days):
        by format and agent, notes prepared, edited, sent and not sent, replies, and the meetings and
        opportunities that followed a sent note within the attribution window. detail lists each note
        with its reply, the meeting after it and any opportunities."""
        _, access = who(caller, "crm_attribution", required=False)
        with crm.read() as conn:
            return redact(outreach.attribution(conn, crm.config, start=start, end=end, agent=agent, format=format,
                                               detail=detail, access=access), access)

    # --- writes ------------------------------------------------------------------------------------

    def crm_upsert_org(caller: str, org_id: int | None = None, name: str | None = None, kind: str | None = None,
                       domains: list[str] | None = None, website: str | None = None, entity_id: int | None = None,
                       segment: str | None = None, hq: str | None = None, aliases: list[str] | None = None,
                       tags: list[str] | None = None, notes: str | None = None, conflict_flag: bool | None = None,
                       conflict_note: str | None = None, billing_emails: list[str] | None = None,
                       links: list[dict[str, Any]] | None = None, zone: str | None = None,
                       zone_client: str | None = None, clear: list[str] | None = None) -> dict:
        """Create or update an org. Without org_id it matches by domain, then name, before creating.
        Links to the OpenClaw entity with the same domain or name. Lists (domains, aliases, tags,
        billing_emails) are added to; clear names fields to empty. A domain owned by another org is
        reported in domain_conflicts, not moved: merge the orgs with crm_review_queue action 'merge'.
        links: facts to other orgs, each {to_org_id or to_org_name, kind: owns | placed_owner | co_invests |
        competes_with | refers, start_date?, end_date?, remove?}. zone: 'yours' (default), 'client' (with
        zone_client, the client org's name or id) or 'public'."""
        caller, access = who(caller, "crm_upsert_org", required=True)
        with crm.write(caller, "crm_upsert_org", access=access) as tx:
            resolved_links = []
            for link in links or []:
                link = dict(link)
                if link.get("to_org_id") is None and link.get("to_org_name"):
                    link["to_org_id"] = org_id_of(tx.conn, org_name=link.pop("to_org_name"))
                resolved_links.append(link)
            res = core.upsert_org(tx, org_id=org_id, name=name, kind=kind, domains=domains, website=website,
                                  entity_id=entity_id, segment=segment, hq=hq, aliases=aliases, tags=tags,
                                  notes=notes, conflict_flag=conflict_flag, conflict_note=conflict_note,
                                  billing_emails=billing_emails, clear=clear or (), links=resolved_links,
                                  zone=zone, zone_org_id=zone_org(tx.conn, zone_client),
                                  source=source_of(tx), source_ref=caller)
            batch = tx.root_batch_id
        with crm.read() as conn:
            record = queries.get_org(conn, org_id=res["org_id"], touches=3, entities=crm.entities, access=access)
        return redact({"batch_id": batch, **res, "record": record}, access)

    def crm_upsert_person(caller: str, person_id: int | None = None, full_name: str | None = None,
                          emails: list[str] | None = None, phones: list[str] | None = None,
                          title: str | None = None, linkedin: str | None = None, notes: str | None = None,
                          tags: list[str] | None = None, do_not_contact: bool | None = None,
                          org_id: int | None = None, org_domain: str | None = None, org_name: str | None = None,
                          role: str | None = None, is_primary: bool | None = None, start_date: str | None = None,
                          end_date: str | None = None, zone: str | None = None, zone_client: str | None = None,
                          clear: list[str] | None = None) -> dict:
        """Create or update a person and, with org_id/org_domain/org_name, their affiliation (role such as
        partner, principal, CEO, board; end_date when they leave). Without person_id the identity rules
        run first: exact email match, then same domain and name; a same name elsewhere is queued for
        review, never merged. Role, conference-room and accounts-payable mailboxes are refused.
        zone: 'yours' (default), 'client' (with zone_client) or 'public'."""
        caller, access = who(caller, "crm_upsert_person", required=True)
        with crm.write(caller, "crm_upsert_person", access=access) as tx:
            res = core.upsert_person(tx, person_id=person_id, full_name=full_name, emails=emails, phones=phones,
                                     title=title, linkedin=linkedin, notes=notes, tags=tags,
                                     do_not_contact=do_not_contact, org_id=org_id, org_domain=org_domain,
                                     org_name=org_name, role=role, is_primary=is_primary,
                                     start_date=start_date, end_date=end_date, clear=clear or (),
                                     zone=zone, zone_org_id=zone_org(tx.conn, zone_client), source_ref=caller)
            batch = tx.root_batch_id
        with crm.read() as conn:
            record = queries.get_person(conn, person_id=res["person_id"], touches=3, access=access)
        return redact({"batch_id": batch, **res, "record": record}, access)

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
        caller, access = who(caller, "crm_log_touch", required=True)
        with crm.write(caller, "crm_log_touch", access=access) as tx:
            pids = [core.canonical_person(tx, p) for p in person_ids or []]
            for e in emails or []:
                pid = core.find_person_by_email(tx, e)
                if pid is None:
                    raise Invalid(f"no person has the email {e}; add them with crm_upsert_person first")
                pids.append(pid)
            oid = maybe_org(tx.conn, org_id, org_name)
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
        return {"batch_id": batch, "touches": touches}

    def crm_set_relationship(caller: str, org_id: int | None = None, org_name: str | None = None,
                             org_domain: str | None = None, person_id: int | None = None,
                             person_email: str | None = None, type: str | None = None, tier: str | None = None,
                             stage: str | None = None, cadence_days: int | None = None,
                             next_step: str | None = None, next_step_due: str | None = None,
                             put_off_until: str | None = None,
                             owner_org_id: int | None = None, owner_org_name: str | None = None,
                             audience: str | None = None, referred_by_person_id: int | None = None,
                             referred_by_email: str | None = None, conflict_flag: bool | None = None,
                             conflict_note: str | None = None, qb_customer_ids: list[str] | None = None,
                             notes: str | None = None, cause_touch_id: int | None = None,
                             clear: list[str] | None = None) -> dict:
        """Set the relationship to an org (org_id, org_name or org_domain) or to a person (person_id or
        person_email: an advised CEO, a recruiter, a referral source, a fellow advisor).
        type: sponsor, client, portfolio, prospect, relationship, vendor, channel; for people also ceo,
        recruiter, advisor, referral. tier (A, B, C, Pass), stage (target, contacted, meeting, proposal,
        engaged, dormant; each change is logged with cause_touch_id, the touch that moved it), cadence_days,
        next_step and next_step_due (YYYY-MM-DD), put_off_until (YYYY-MM-DD, after today: keeps it off the due
        list until then, without logging a touch), PE owner, audience (board, sponsor, ceo, network),
        referred_by, conflict flag and note, QuickBooks customer IDs. Creating one needs a type; cadence
        defaults by type (sponsor 14, client 60, relationship 90, prospect none until tier A or B, then 90).
        clear lists fields to empty, e.g. ['next_step', 'next_step_due'] once a step is done,
        or ['put_off_until'] to bring a put-off one back."""
        caller, access = who(caller, "crm_set_relationship", required=True)
        with crm.write(caller, "crm_set_relationship", access=access) as tx:
            pid = maybe_person(tx.conn, person_id, person_email)
            oid = None if pid is not None else org_id_of(tx.conn, org_id, org_name, org_domain)
            owner = maybe_org(tx.conn, owner_org_id, owner_org_name)
            referrer = maybe_person(tx.conn, referred_by_person_id, referred_by_email)
            res = core.set_relationship(tx, oid, person_id=pid, type=type, tier=tier, stage=stage,
                                        cadence_days=cadence_days, next_step=next_step, next_step_due=next_step_due,
                                        put_off_until=put_off_until,
                                        owner_org_id=owner, audience=audience, referred_by_person_id=referrer,
                                        conflict_flag=conflict_flag, conflict_note=conflict_note,
                                        qb_customer_ids=qb_customer_ids, notes=notes, cause_touch_id=cause_touch_id,
                                        clear=clear or (), source=source_of(tx), source_ref=caller)
            batch = tx.root_batch_id
        with crm.read() as conn:
            if pid is not None:
                record = queries.get_person(conn, person_id=pid, touches=3, access=access)
                record = {k: record[k] for k in ("person", "relationship", "last_touch")}
            else:
                record = queries.get_org(conn, org_id=res["org_id"], touches=3, entities=crm.entities, access=access)
                record = {k: record[k] for k in ("org", "relationship", "conflicts", "last_touch")}
        return redact({"batch_id": batch, **res, "record": record}, access)

    def crm_set_opportunity(caller: str, opportunity_id: int | None = None, org_id: int | None = None,
                            org_name: str | None = None, org_domain: str | None = None, offer: str | None = None,
                            stage: str | None = None, person_id: int | None = None,
                            person_email: str | None = None, value: float | None = None,
                            source: str | None = None, origin_touch_id: int | None = None,
                            cause_touch_id: int | None = None, notes: str | None = None,
                            zone: str | None = None, zone_client: str | None = None,
                            clear: list[str] | None = None) -> dict:
        """Open, move or close a sale of one offer to one org. An org can hold several at once.
        offer: diligence, retainer, diagnostic, packaged_offering, deployed_agents, intelligence_subscription,
        operators_bench, affiliate (as configured). stage: identified, qualified, proposal, won, lost (won and
        lost close it). source: inbound, warm_intro, sponsor_note, thesis_match, referral. origin_touch_id:
        the touch that started it; cause_touch_id: the touch behind this stage change. Without
        opportunity_id, the org's open opportunity for the same offer is updated, else one is opened."""
        caller, access = who(caller, "crm_set_opportunity", required=True)
        with crm.write(caller, "crm_set_opportunity", access=access) as tx:
            oid = maybe_org(tx.conn, org_id, org_name, org_domain)
            pid = maybe_person(tx.conn, person_id, person_email)
            res = core.set_opportunity(tx, opportunity_id=opportunity_id, org_id=oid, offer=offer, stage=stage,
                                       person_id=pid, value=value, source=source, origin_touch_id=origin_touch_id,
                                       cause_touch_id=cause_touch_id, notes=notes, zone=zone,
                                       zone_org_id=zone_org(tx.conn, zone_client),
                                       clear=clear or ())
            batch = tx.root_batch_id
        with crm.read() as conn:
            row = conn.execute("SELECT * FROM crm_opportunities WHERE id = ?", (res["opportunity_id"],)).fetchone()
            record = queries.opportunity_view(conn, row)
        return redact({"batch_id": batch, **res, "record": record}, access)

    def crm_log_outbound(caller: str, person_id: int | None = None, email: str | None = None,
                         format: str | None = None, trigger: str | None = None, agent: str | None = None,
                         status: str | None = None, subject: str | None = None, gmail_draft_id: str | None = None,
                         gmail_thread_id: str | None = None, trigger_ref: str | None = None,
                         outbound_id: int | None = None) -> dict:
        """Record a note you prepared, right after preparing it: the person (person_id or email), format
        (your template or note type), trigger ('cadence', 'event' or 'request'), the Gmail draft ID and
        thread, and the subject line (never the body). agent defaults to caller. Later calls with
        outbound_id or gmail_draft_id move it along: status 'edited', 'sent' or 'not_sent'; sync_drafts
        also does this from Gmail. Logging is never refused, but a note crm_can_contact would have refused
        comes back with can_contact_warning."""
        caller, access = who(caller, "crm_log_outbound", required=True)
        with crm.write(caller, "crm_log_outbound", access=access) as tx:
            pid = maybe_person(tx.conn, person_id, email)
            warning = None
            is_new = outbound_id is None and (not gmail_draft_id or core._find_outbound(
                tx, gmail_draft_id=gmail_draft_id) is None)
            if is_new and pid is not None:  # checked before the note is recorded, so it does not count itself
                check = outreach.can_contact(tx.conn, crm.config, person_id=pid, agent=agent or caller,
                                             trigger=trigger or "event", access=access)
                if not check["allowed"]:
                    warning = check["reasons"]
            res = core.log_outbound(tx, outbound_id=outbound_id, person_id=pid, format=format, trigger=trigger,
                                    trigger_ref=trigger_ref, agent=agent or caller, status=status, subject=subject,
                                    gmail_draft_id=gmail_draft_id, gmail_thread_id=gmail_thread_id)
            batch = tx.root_batch_id
        with crm.read() as conn:
            record = queries.outbound_view(conn, conn.execute("SELECT * FROM crm_outbound WHERE id = ?",
                                                              (res["outbound_id"],)).fetchone())
        out = {"batch_id": batch, **res, "record": record}
        if warning:
            out["can_contact_warning"] = warning
        return redact(out, access)

    def crm_set_conflict(caller: str, kind: str, org_id: int | None = None, org_name: str | None = None,
                         org_domain: str | None = None, against_org_id: int | None = None,
                         against_org_name: str | None = None, blocks: str | None = None, until: str | None = None,
                         note: str | None = None, remove: bool = False) -> dict:
        """Keep the conflicts register: add, change or remove a conflict on an org. kind: diligence_target,
        past_diligence_subject, portfolio_competitor (with against_org: the portfolio company it competes
        with), sponsor_exclusivity, other. blocks: outreach (default), offers or all. until: YYYY-MM-DD, open-
        ended when omitted. Conflicts show on every view and crm_can_contact refuses notes they block."""
        caller, access = who(caller, "crm_set_conflict", required=True)
        with crm.write(caller, "crm_set_conflict", access=access) as tx:
            oid = org_id_of(tx.conn, org_id, org_name, org_domain)
            against = maybe_org(tx.conn, against_org_id, against_org_name)
            res = core.set_conflict(tx, oid, kind=kind, against_org_id=against, blocks=blocks, until=until,
                                    note=note, remove=remove, source=caller)
            batch = tx.root_batch_id
        with crm.read() as conn:
            out = {"batch_id": batch, **res, "org": queries.org_ref(conn, oid),
                   "conflicts": queries.active_conflicts(conn, oid)}
        return redact(out, access)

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
        if action in ("list", "history"):
            _, access = who(caller, "crm_review_queue", required=False)
            with crm.read() as conn:
                fn = queries.review_items if action == "list" else queries.merge_history
                return redact(fn(conn, limit=limit), access)
        caller, access = who(caller, "crm_review_queue", required=True)
        if action == "resolve":
            if review_id is None or not resolution:
                raise Invalid("resolve needs review_id and resolution")
            with crm.write(caller, "crm_review_queue", access=access) as tx:
                res = core.resolve_review(tx, review_id, resolution, keep=keep)
                batch = tx.root_batch_id
            return {"batch_id": batch, **res}
        if action == "merge":
            if keep_id is None or merge_id is None:
                raise Invalid("merge needs keep_id and merge_id")
            with crm.write(caller, "crm_review_queue", access=access) as tx:
                fn = core.merge_people if record_type == "person" else core.merge_orgs
                mid = fn(tx, keep_id, merge_id, reason="manual", by=caller)
                batch = tx.root_batch_id
            return {"batch_id": batch, "merge_id": mid, "kept_id": keep_id, "merged_id": merge_id}
        raise Invalid("action must be list, resolve, merge or history")

    def crm_import(caller: str, format: str, rows: list[dict[str, Any]] | None = None, csv_text: str | None = None,
                   path: str | None = None, mapping: dict[str, str] | None = None,
                   options: dict[str, Any] | None = None, dry_run: bool = True) -> dict:
        """Bulk import with a dry-run preview first (the default): the preview runs the whole import and
        rolls it back, so it shows exactly what would change and writes nothing.

        format: 'orgs' (prospect sheet, market maps), 'people', 'dashboard_partners' (the dashboard's
        data/portfolio/partners documents), 'dashboard_contacts' (its data/portfolio/contacts relationship
        log), 'quickbooks_customers', 'fireflies_contacts', 'network_map' (the relationship map page's data:
        its saved HTML as path, or rows=[its window.D object]; options.through is the date its counts run to).
        Give rows (a list of objects), csv_text, or a path on the CRM's machine.
        mapping: {field: column} when headers differ, e.g. {"name": "Company", "tier": "Owner tier"}.
        options for 'orgs': default_kind (e.g. 'company'), relationship_tiers (default ['A','B']: only
        those tiers get a relationship), relationship_type (default 'prospect'), tags.
        options for 'dashboard_partners' and 'dashboard_contacts': seed_last_touch (default true)."""
        caller, access = who(caller, "crm_import", required=True)
        data = importers.load_rows(rows=rows, path=path, text=csv_text)
        return importers.run_import(crm, format, data, caller=caller, dry_run=dry_run, mapping=mapping,
                                    options=options)

    def crm_undo(caller: str | None = None, batch_id: str | None = None, merge_id: int | None = None,
                 force: bool = False, limit: int = 20) -> dict:
        """Reverse a write. batch_id is what every write returned; merge_id undoes one merge (see
        crm_review_queue action 'history'). Refuses if the records changed since, unless force. An agent
        can undo only its own batches. With neither, lists your recent write batches."""
        if batch_id is None and merge_id is None:
            caller, access = who(caller, "crm_undo", required=False)
            with crm.read() as conn:
                mine = None if access.unrestricted else (caller or "")
                return queries.recent_batches(conn, limit=limit, caller=mine)
        caller, access = who(caller, "crm_undo", required=True)
        if merge_id is not None:
            with crm.read() as conn:
                row = conn.execute("SELECT batch_id FROM crm_merges WHERE id = ?", (merge_id,)).fetchone()
            if row is None:
                raise NotFound(f"merge {merge_id} not found")
            batch_id = row["batch_id"]
        return crm.undo(batch_id, caller, force=force)

    return [
        (crm_search, True), (crm_get_org, True), (crm_get_person, True), (crm_due, True), (crm_pipeline, True),
        (crm_dashboard_snapshot, True), (crm_can_contact, True), (crm_paths, True), (crm_attribution, True),
        (crm_upsert_org, False), (crm_upsert_person, False), (crm_log_touch, False), (crm_set_relationship, False),
        (crm_set_opportunity, False), (crm_log_outbound, False), (crm_set_conflict, False),
        (crm_review_queue, False), (crm_import, False), (crm_undo, False),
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
