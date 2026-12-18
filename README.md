# OpenClaw CRM

A small, local, agent-first CRM: one system of record for organizations, people, affiliations,
relationships and touches. Agents read and write it through MCP tools; the daily brief, the
dashboard and chat sessions all go through those tools. There is no UI.

- **Storage:** one SQLite file (`crm.db`) next to OpenClaw's `ie.db`, backed up and rebuilt on its own.
- **Interface:** 13 MCP tools (`crm_*`), registered on the existing `openclaw-ie` server or run standalone.
- **Ingestion:** six idempotent sync jobs keyed on each source's own IDs, so a rerun never adds rows.
- **Safety:** every write is logged with its caller and can be undone; dry runs for every import.

> This repository is public. It holds code only. Keep `crm.db`, `crm.toml` and every export out of
> it (`.gitignore` already does), and keep real names out of tests and examples.

## Install (on the Mac mini)

```bash
git clone <this repo> ~/openclaw-crm && cd ~/openclaw-crm
uv venv && uv pip install -e ".[dev]"      # or: python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
cp crm.example.toml crm.toml               # set db paths, owner addresses, human caller, providers
.venv/bin/crm init                         # creates crm.db
.venv/bin/crm openclaw-describe            # check ie.db's columns against the backfill's guesses
```

Configuration comes from `crm.toml` (see `crm.example.toml`) or environment variables:
`CRM_DB_PATH`, `CRM_IE_DB_PATH`, `CRM_OWNER_EMAILS`, `CRM_INTERNAL_DOMAINS`, `CRM_HUMAN_CALLERS`,
`CRM_EXCLUDED_ACCOUNTS`, `CRM_TZ` (default `America/Los_Angeles`), `CRM_CONFIG`.

## Add the tools to openclaw-ie

```python
from openclaw_crm.tools import register

register(mcp)   # mcp is openclaw-ie's MCPServer (mcp 2.x) or FastMCP (mcp 1.x) instance
```

Or run a separate server: `crm serve` (stdio) or `crm serve --transport streamable-http`.

## Tools

| Tool | Kind | What it does |
|---|---|---|
| `crm_search` | read | Orgs or people by name, domain, email, kind, relationship type, tier, stage, tag, conflict |
| `crm_get_org` | read | One org: relationship, current and former people, last touch, recent touches, quarterly counts, PE owner, portfolio, links, OpenClaw entity |
| `crm_get_person` | read | One person: emails (work first), phones, affiliations, recent touches, open reviews |
| `crm_due` | read | Orgs past cadence, grouped by type (sponsors first), with people; next steps due and upcoming |
| `crm_pipeline` | read | Counts by stage, tier and stage-by-tier, and the orgs in each stage |
| `crm_dashboard_snapshot` | read | The partner list in the dashboard's `data/portfolio/partners` document shape; no phones or personal emails |
| `crm_upsert_org` | write | Create or update an org (matches by id, domain, then name); links the OpenClaw entity |
| `crm_upsert_person` | write | Create or update a person and affiliation; runs the identity rules first |
| `crm_log_touch` | write | A call, in-person meeting or other touch the sync jobs cannot see |
| `crm_set_relationship` | write | Type, tier, stage, cadence, next step and due date, PE owner, conflict flag, QuickBooks IDs |
| `crm_review_queue` | read/write | List and resolve merge candidates (`same`, `moved`, `different`); direct merges; merge history |
| `crm_import` | write | Bulk import from rows, CSV text or a file, with a dry-run preview by default |
| `crm_undo` | write | Reverse any write by its `batch_id`, or one merge by `merge_id`; lists recent batches |

Every write takes `caller` (who is making the change), returns the changed record and a `batch_id`,
and is recorded in `crm_changes`. Callers listed in `human_callers` count as the owner; all others are
automated and cannot change a person marked `do_not_contact`.

The CLI mirrors the tools and prints JSON: `crm search`, `crm org`, `crm person`, `crm due`,
`crm pipeline`, `crm snapshot`, `crm import`, `crm sync`, `crm review`, `crm undo`, `crm check`, `crm stats`.

## Data model

| Table | Holds |
|---|---|
| `crm_orgs` | Every organization: name, kind (`pe_firm`, `company`, `search_firm`, `bank_consultant`, `expert_network`, `other`), website, `entity_id` (OpenClaw), segment, HQ, aliases, tags, billing (AP) emails, conflict flag and note |
| `crm_org_domains` | Domain → org, one owner per domain (the brief's `domains[]`) |
| `crm_people` | Every person: name (with the source and quality it came from), title, LinkedIn, notes, tags, `do_not_contact` |
| `crm_person_emails`, `crm_person_phones` | One owner per address or phone (the brief's `emails[]`, `phones[]`), work or personal |
| `crm_affiliations` | Person ↔ org with role, primary flag, start and end dates |
| `crm_relationships` | The owner's relationship to an org: type, tier, stage, cadence, next step and due date, PE owner, QuickBooks customer IDs |
| `crm_org_links` | Free-text org-to-org links, e.g. a dashboard's "placed you" note |
| `crm_touches` | Every interaction, one row per person; `event_key` groups the rows of one interaction |
| `crm_sources` | Provenance: which source vouched for each record or field, first and last seen |
| `crm_merges` | Audit of merges, each undoable |
| `crm_review_queue` | Possible duplicates for a person to decide |
| `crm_changes` | The change log behind undo |

Derived, never stored: last touch per org and person, days since, due (days since last touch over
`cadence_days`), touch counts by quarter. Billing stays in QuickBooks, joined by customer ID.

Where this differs from the brief: array fields live in their own tables so that one email or
domain belongs to exactly one record; the conflict flag lives on the org, so it also covers
prospects with no relationship row (tier C and Pass); and three bookkeeping tables
(`crm_org_links`, `crm_review_queue`, `crm_changes`) back the link, review and undo features.

## Identity rules

In `identity.py` (pure functions) and `core.resolve_person`:

1. An exact email match (case-insensitive) is the same person. A record carrying two emails that
   belong to two people merges them, logged in `crm_merges`.
2. Same domain and same normalized name is the same person; "A. Sefaj" matches "Arsi Sefaj" only if
   no other A. Sefaj is at that domain. Otherwise both go to the review queue.
3. A phone links to a person only through an Apple Contacts card, never on its own.
4. The same full name at different domains is a review item (`moved` ends the old affiliation).
5. Names keep the best source: manual > import > signature > calendar > mail header > Fireflies >
   email local part; initials lose to a full name.
6. Unknown domains create an org of kind `other` with `engagement_orgs`' suggested type; webmail and
   the owner's own domains never create an org.
7. Role mailboxes, conference rooms and meeting bots are not people; accounts-payable mailboxes become
   billing emails on the org.

## Sync jobs

| Job | Source | Schedule |
|---|---|---|
| `mail` | Work Gmail | hourly |
| `calendar` | Work and personal Google Calendar | hourly |
| `fireflies` | Fireflies transcripts (deduped against the calendar event) | daily |
| `messages` | Apple Messages on the Mac (metadata only) + Apple Contacts | daily |
| `quickbooks` | QuickBooks customers and invoices (no amounts) | daily |
| `openclaw` | `ie.db`: entities, engagement_orgs, contacts, engagement_observations, contact_activities | after each snapshot |

`crm sync <job> [--input file] [--dry-run]`. `messages` reads `chat.db` and the AddressBook directly
(grant Full Disk Access); `openclaw` reads `ie.db` read-only. The other four take normalized records
from a provider: a JSON/JSONL file, or a function OpenClaw already has, named in `crm.toml`:

```toml
[crm.providers]
mail = "openclaw.ingest.gmail:records_for_crm"   # fn(cursor, config) -> (records, new_cursor)
```

Record formats are in [docs/SYNC_FORMATS.md](docs/SYNC_FORMATS.md). A launchd template is in `deploy/`.

## Migration runbook

Each step is a dry run first; read the diff, then apply.

1. **OpenClaw backfill.** `crm openclaw-describe`, fix any column overrides in `crm.toml`, then
   `crm sync openclaw --dry-run` and `crm sync openclaw`.
2. **Dashboard partner list.** From a claude.ai session, read the dashboard's `data/portfolio/partners`
   documents and pass them to `crm_import(format="dashboard_partners", rows=[...])`; check the preview,
   then call again with `dry_run=false`. Sponsors' `linked` companies become portfolio relationships
   owned by the sponsor; `last` dates seed last-touch dates without counting as touches.
3. **Fireflies contacts.** `crm_import(format="fireflies_contacts", rows=[{"email": ...}, ...])`.
4. **QuickBooks.** `crm_import(format="quickbooks_customers", ...)`, then the `quickbooks` job for invoices.
   "Sample Customer" is skipped; customers whose names normalize alike land on one org.
5. **Prospect sheet.** Export to CSV, then
   `crm import orgs prospects.csv --options '{"default_kind": "company"}' --mapping '{...}'`.
   Only tiers A and B get a prospect relationship; the conflict column sets the org's conflict flag.
6. **Apple Contacts.** The `messages` job adds phones for people already in the CRM; nothing else is imported.
7. **Cutover.** The brief writes `crm_dashboard_snapshot` to the dashboard and uses `crm_due` for the
   Monday list; stop writing `data/portfolio/partners`.

`crm check` runs the acceptance checks that need no outside data: every merged record has a merge
log entry, no duplicate people among the 20 most-contacted addresses, and the dashboard import count
(`--expect-dashboard-orgs 36`).

## Guardrails

- Touches store subject lines and source IDs only, never message, transcript or text bodies.
- Work addresses first; personal emails and phones only arrive from real correspondence.
- `crm_due` and `crm_dashboard_snapshot` carry work emails only and no phones.
- Conflict flags show on every org view, search result, due list and snapshot.
- The CRM never sends anything and never writes to `ie.db`.

## Development

```bash
python3 -m pytest -q
```

Tests use fictional names and domains only. See `CLAUDE.md` for conventions.
