# OpenClaw CRM: notes for Claude Code

An agent-first CRM module that runs wherever OpenClaw runs (the Mac mini, then a second host). SQLite, MCP tools,
sync jobs, and a local web app (`crm ui`). Read README.md for the design; this file is the working rules.

## This repository is public

- Never commit data: no `crm.db`, `crm.toml`, exports, or real names, firms, emails or phone numbers.
- Tests and examples use fictional names and `.example` domains only.
- Relationship details (who is a client, diligence targets, conflicts) live in the database, never in code.

## Layout

- `src/openclaw_crm/schema.sql`: tables, written for the current `SCHEMA_VERSION` (in `db.py`). A schema
  change bumps the version and adds a step to `db.MIGRATIONS` that brings the previous version up to it.
- `db.py`: connection, `Tx` (one transaction = one change-log batch), `undo_batch`.
- `identity.py`: pure normalization and matching rules. `core.py`: every write. `queries.py`: every read.
- `outreach.py`: `can_contact`, warm `paths` and `attribution`. `access.py`: the caller registry and data zones.
- `importers.py`: bulk imports with savepoint dry runs. `sync/`: jobs and providers.
- `tools.py`: the MCP tools (docstrings are what agents read: keep them accurate and short).
- `cli.py`: the same operations from a shell, plus `check`, `openclaw-describe`, `export-messages`, and
  `export-page`/`map-logos` for the CRM page (deploy/page-refresh-task.md refreshes it).
- `ui/`: `crm ui`, the owner's local web app. `server.py` (stdlib HTTP, JSON API over `tools.build_tools`)
  and `static/` (plain ES modules and CSS, no build step, no CDN).

## Rules the code depends on

- All writes go through a `Tx` (`crm.write(caller, tool)`) and its `insert`/`update`/`delete`, so they
  land in `crm_changes` and can be undone. Never write data tables with raw SQL.
- Touches store subject lines and source IDs only. Never read or store message, transcript or text bodies.
- Every sync job must be idempotent: a rerun adds zero rows (tests check this with `counts()`).
- Merges run in their own sub-batch and are logged in `crm_merges`; automated callers never merge or
  change a `do_not_contact` person.
- New identity heuristics belong in `identity.py` with unit tests; anything uncertain goes to the
  review queue rather than merging.
- Every read takes the caller's `Access` and filters with `queries.zone_sql`; tools pass their output
  through `access.redact`. A client-zone record must never reach a caller not registered for that client.
- Caller names starting with `sync` belong to the sync jobs; tools refuse them.
- Stage changes on relationships and opportunities go through `core.record_stage_change`.
- The drafting log carries note bodies and assessments: only the subject before " — " is ever kept.
- `put_off_until` on a relationship keeps it off every due count until that date (`queries.is_put_off`, passed to
  `due_state`); never log a touch to quiet the due list.
- The network map: an org or person with a `category` is a node. `crm_baselines` hold counts a source
  gave as totals (one row per record, source and source_ref); reads add touches after `through`, and a
  baseline's `last_at` counts as a touch. Baselines and categories follow merges.
- The web app binds 127.0.0.1 only and needs the token cookie and the `X-CRM-UI` header; its writes go
  through the tool functions (never `core` directly). In `static/`, data goes into the page with
  `textContent`/`h()` only, never `innerHTML`; keep the CSP free of `unsafe-inline`.
- The web app's branding (the firm's name, logo, colours) comes from crm.toml `[ui]`; never put it in code.
- Page files (`crm export-page`) carry no phones and no emails except as a nameless person's name;
  the page's link lives in crm.toml (`[page] artifact`), never in the repo.

## Commands

```bash
python3 -m pytest -q                      # tests
PYTHONPATH=src python3 -m openclaw_crm --db /tmp/x.db stats
```

## Not built yet

- Provider functions for Gmail (mail and drafts), Calendar, Fireflies and QuickBooks: they belong in OpenClaw, which
  already holds the credentials (see docs/SYNC_FORMATS.md for the record shapes).
- The dashboard/brief cutover.
- The page's daily refresh task (deploy/page-refresh-task.md) on the Mac mini.

On the Mac mini the tools run as their own `crm serve` server (not on openclaw-ie), and launchd runs `crm ui` and
the nightly `openclaw` sync. The code's `ie.db` column names are guesses; the host's crm.toml overrides the ones that differ.
