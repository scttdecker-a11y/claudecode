# OpenClaw CRM: notes for Claude Code

An agent-first CRM module meant to run inside OpenClaw on the owner's Mac mini. SQLite, MCP tools,
sync jobs. No UI. Read README.md for the design; this file is the working rules.

## This repository is public

- Never commit data: no `crm.db`, `crm.toml`, exports, or real names, firms, emails or phone numbers.
- Tests and examples use fictional names and `.example` domains only.
- Relationship details (who is a client, diligence targets, conflicts) live in the database, never in code.

## Layout

- `src/openclaw_crm/schema.sql`: tables. Add columns with `IF NOT EXISTS`-safe migrations in `db.init_schema`.
- `db.py`: connection, `Tx` (one transaction = one change-log batch), `undo_batch`.
- `identity.py`: pure normalization and matching rules. `core.py`: every write. `queries.py`: every read.
- `importers.py`: bulk imports with savepoint dry runs. `sync/`: jobs and providers.
- `tools.py`: the MCP tools (docstrings are what agents read: keep them accurate and short).
- `cli.py`: the same operations from a shell, plus `check` and `openclaw-describe`.

## Rules the code depends on

- All writes go through a `Tx` (`crm.write(caller, tool)`) and its `insert`/`update`/`delete`, so they
  land in `crm_changes` and can be undone. Never write data tables with raw SQL.
- Touches store subject lines and source IDs only. Never read or store message, transcript or text bodies.
- Every sync job must be idempotent: a rerun adds zero rows (tests check this with `counts()`).
- Merges run in their own sub-batch and are logged in `crm_merges`; automated callers never merge or
  change a `do_not_contact` person.
- New identity heuristics belong in `identity.py` with unit tests; anything uncertain goes to the
  review queue rather than merging.

## Commands

```bash
python3 -m pytest -q                      # tests
PYTHONPATH=src python3 -m openclaw_crm --db /tmp/x.db stats
```

## Not built yet

- Provider functions for Gmail, Calendar, Fireflies and QuickBooks: they belong in OpenClaw, which
  already holds the credentials (see docs/SYNC_FORMATS.md for the record shapes).
- The `ie.db` column names are guessed; confirm with `crm openclaw-describe` on the Mac mini.
- Registering the tools on openclaw-ie, the launchd agents, and the dashboard/brief cutover.
