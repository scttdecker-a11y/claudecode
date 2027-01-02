# OpenClaw CRM

A small, local, agent-first CRM: one system of record for organizations, people, affiliations,
relationships (with firms, and with people directly: advised CEOs, referral sources, fellow advisors),
touches, opportunities and the notes agents prepare. Agents read and write it through MCP tools; the
daily brief, the dashboard, chat sessions and the 2027 agents all go through those tools. For the owner
there is a local web app, `crm ui`, built on the same tools.

- **Storage:** one SQLite file (`crm.db`) next to OpenClaw's `ie.db`, backed up and rebuilt on its own.
- **Interface:** 19 MCP tools (`crm_*`), registered on the existing `openclaw-ie` server or run standalone.
- **Ingestion:** seven idempotent sync jobs keyed on each source's own IDs, so a rerun never adds rows.
- **Safety:** every write is logged with its caller and can be undone; dry runs for every import; a
  caller registry decides which tools each agent may use and which data zones it sees.
- **Outreach:** `crm_can_contact` enforces one unrequested note per person per 14 days across all
  agents, the drafting exclusions and the conflicts register; `crm_attribution` shows what notes led to.

> This repository is public. It holds code only. Keep `crm.db`, `crm.toml` and every export out of
> it (`.gitignore` already does), and keep real names out of tests and examples.

## Install

Runs where OpenClaw runs (the Mac mini now, the second host from January):

```bash
git clone <this repo> ~/openclaw-crm && cd ~/openclaw-crm
uv venv && uv pip install -e ".[dev]"      # or: python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
cp crm.example.toml crm.toml               # db paths, owner addresses, human caller, providers, callers
.venv/bin/crm init                         # creates crm.db
.venv/bin/crm openclaw-describe            # check ie.db's columns against the backfill's guesses
```

Configuration comes from `crm.toml` (see `crm.example.toml`) or environment variables:
`CRM_DB_PATH`, `CRM_IE_DB_PATH`, `CRM_OWNER_EMAILS`, `CRM_INTERNAL_DOMAINS`, `CRM_HUMAN_CALLERS`,
`CRM_EXCLUDED_ACCOUNTS`, `CRM_TZ` (default `America/Los_Angeles`), `CRM_CONFIG`.

Apple Messages and Contacts exist only on the Mac. When the CRM runs elsewhere, the Mac runs
`crm export-messages <file>` daily and the CRM host runs `crm sync messages --input <file>`.

## Add the tools to openclaw-ie

```python
from openclaw_crm.tools import register

register(mcp)   # mcp is openclaw-ie's MCPServer (mcp 2.x) or FastMCP (mcp 1.x) instance
```

Or run a separate server: `crm serve` (stdio) or `crm serve --transport streamable-http`. For one
server per agent, `crm serve --caller prospect-tracker` pins every call to that caller, whatever
name a call claims, so the registry's limits cannot be talked around.

## Tools

| Tool | Kind | What it does |
|---|---|---|
| `crm_search` | read | Orgs or people by name, domain, email, kind, relationship type, tier, stage, tag, conflict |
| `crm_get_org` | read | One org: relationship and stage history, people, conflicts, opportunities, touches, PE owner, portfolio, links, OpenClaw entity |
| `crm_get_person` | read | One person: emails (work first), phones, affiliations, their own relationship, touches, opportunities, recent notes, open reviews |
| `crm_due` | read | Orgs and people past cadence, grouped by type (sponsors first); next steps due, upcoming, and already past; who is put off and until when |
| `crm_pipeline` | read | Relationship counts by stage and tier, people by type, open opportunities by stage and offer |
| `crm_dashboard_snapshot` | read | `partners` (org relationships) or `contacts` (the relationship log) in the dashboard's document shapes |
| `crm_can_contact` | read | Whether a note to this person may be prepared now, with every reason when not and when the cap lifts |
| `crm_paths` | read | Warm paths to a person or org: colleagues, former colleagues, people at linked orgs, shared meetings and threads, the referrer |
| `crm_attribution` | read | Notes prepared in a period by format and agent: sent, replies, meetings and opportunities after |
| `crm_upsert_org` | write | Create or update an org (matches by id, domain, then name), its links to other orgs and its zone |
| `crm_upsert_person` | write | Create or update a person and affiliation; runs the identity rules first |
| `crm_log_touch` | write | A call, in-person meeting or other touch the sync jobs cannot see |
| `crm_set_relationship` | write | With an org or a person: type, tier, stage, cadence, next step, audience, referrer, PE owner, QuickBooks IDs |
| `crm_set_opportunity` | write | Open, move or close one sale of one offer to one org; every stage change is kept |
| `crm_log_outbound` | write | Record a prepared note (format, trigger, agent, Gmail draft) and move it to edited, sent or not sent |
| `crm_set_conflict` | write | Add, change or remove an entry of the conflicts register |
| `crm_review_queue` | read/write | List and resolve merge candidates (`same`, `moved`, `different`); direct merges; merge history |
| `crm_import` | write | Bulk import from rows, CSV text or a file, with a dry-run preview by default |
| `crm_undo` | write | Reverse a write by its `batch_id`, or one merge by `merge_id`; lists your recent batches |

Every write takes `caller` (who is making the change), returns the changed record and a `batch_id`,
and is recorded in `crm_changes`. Callers listed in `human_callers` count as the owner; all others are
automated: they cannot change a person marked `do_not_contact`, and can undo only their own batches.
Caller names starting with `sync` are reserved for the sync jobs.

The CLI mirrors the tools and prints JSON: `crm search`, `crm org`, `crm person`, `crm due`,
`crm pipeline`, `crm snapshot [--collection contacts]`, `crm can-contact`, `crm paths`,
`crm attribution`, `crm import`, `crm sync`, `crm review`, `crm undo`, `crm check`, `crm stats`,
`crm export-page` and `crm map-logos` (the CRM page's data; see below), and `crm ui` (the web app).

## Callers and data zones

Orgs, people, touches and opportunities carry a zone: `yours` (the owner's own relationships, the
default), `client` (material that belongs to one client, named by `zone_org_id`) or `public`. A touch
or opportunity inherits its person's or org's client zone. The registry in `crm.toml` lists each
agent's tools and zones:

```toml
[crm.callers.prospect-tracker]
tools = ["crm_search", "crm_get_org", "crm_can_contact", "crm_log_outbound"]
zones = ["yours", "public"]

[crm.callers.diligence-agent]
tools = ["*"]
zones = ["yours", "public", "client"]
clients = ["Example Capital"]       # org names or ids; ["*"] for every client
```

Client-zone records go only to callers registered for that client: searches and lists leave them
out, lookups answer "not found", and writes to them are refused. The owner and the sync jobs see
everything. A caller missing from the registry gets every tool and the `yours` and `public` zones,
unless `require_registration = true`, in which case it gets nothing. The part-time agent operator
gets no client zone unless it is granted.

## Outreach rules

Agents call `crm_can_contact` before preparing a note and `crm_log_outbound` right after. A note is
refused when:

- the person is `do_not_contact`, or the person or one of their current orgs is tagged `never_draft`;
- one of their current orgs has an open conflict that blocks outreach (or the org's manual conflict flag);
- the person is in the board or sponsor audience, while `never_draft_boards_and_sponsors` is true
  (the drafting rule; scheduled board and sponsor notes wait on the owner amending it);
- the topic mentions one of `never_draft_topics`;
- any agent prepared an unrequested note to them in the last `comms_cap_days` (14); notes marked
  `not_sent` do not count, and trigger `request` (the owner asked for this note) is exempt;
- for trigger `cadence`, the person's audience cadence has not passed: boards and sponsors monthly,
  advised CEOs every two weeks, the wider network quarterly (`[crm.audience_cadence_days]`).

The audience is the relationship's `audience`, else derived: a board role, a sponsor org, an advised
CEO, otherwise the network. `crm_log_outbound` never refuses, but returns `can_contact_warning` for a
note the check would have refused. The CRM never sends anything: outreach stays as drafts.

## Data model

| Table | Holds |
|---|---|
| `crm_orgs` | Every organization: name, kind (`pe_firm`, `company`, `search_firm`, `bank_consultant`, `expert_network`, `other`), website, `entity_id` (OpenClaw), segment, HQ, aliases, tags, billing (AP) emails, manual conflict flag and note, zone |
| `crm_org_domains` | Domain → org, one owner per domain (the brief's `domains[]`) |
| `crm_people` | Every person: name (with the source and quality it came from), title, LinkedIn, notes, tags, `do_not_contact`, zone |
| `crm_person_emails`, `crm_person_phones` | One owner per address or phone (the brief's `emails[]`, `phones[]`), work or personal |
| `crm_affiliations` | Person ↔ org with role, primary flag, start and end dates |
| `crm_relationships` | The owner's relationship to an org or to a person (one of `org_id`, `person_id`): type, tier, stage, cadence, next step and due date, `put_off_until`, audience (`board`, `sponsor`, `ceo`, `network`), `referred_by_person_id`, PE owner, QuickBooks customer IDs |
| `crm_opportunities` | One sale of one offer to one org: offer, stage (`identified`, `qualified`, `proposal`, `won`, `lost`), value, source, `origin_touch_id`, opened, closed |
| `crm_stage_history` | Every stage change of a relationship or opportunity: from, to, when, by whom, the touch that caused it |
| `crm_org_links` | Org-to-org facts: `owns`, `placed_owner`, `co_invests`, `invests`, `board`, `customer`, `partner`, `service`, `diligence`, `deal_interest`, `competes_with`, `refers`, `other`, with a label, start and end dates and source |
| `crm_categories` | The network map's groups (key, label, order); an org or person with a `category` is a node of the map |
| `crm_baselines` | Contact a source counted as totals up to a date (the map's meetings, sent emails, first and last contact, recent subject lines), one row per record and map node; reads add the CRM's own touches after that date |
| `crm_outbound` | Notes agents prepared: person, org, format, trigger (`cadence`, `event`, `request`), agent, status (`prepared`, `edited`, `sent`, `not_sent`), subject, Gmail draft, message and thread IDs, sent and reply touches |
| `crm_conflicts` | The conflicts register: org, kind (`diligence_target`, `past_diligence_subject`, `portfolio_competitor`, `sponsor_exclusivity`, `other`), against which org, blocks (`outreach`, `offers`, `all`), until, source |
| `crm_touches` | Every interaction, one row per person; `event_key` groups the rows of one interaction |
| `crm_sources` | Provenance: which source vouched for each record or field, first and last seen |
| `crm_merges`, `crm_review_queue`, `crm_changes` | Merge audit (each undoable), possible duplicates for a person to decide, the change log behind undo |

Derived, never stored: last touch per org and person, days since, due (days since last touch over
`cadence_days`), touch counts by quarter, an org's effective conflict flag (its manual flag or an open
register entry). Billing stays in QuickBooks, joined by customer ID. Offers and opportunity sources
are lists in `crm.toml`, so a new offer needs no schema change.

Where this differs from the brief: array fields live in their own tables so that one email or domain
belongs to exactly one record; the link kind the brief calls "placed" plus the owner's name is
`placed_owner`, so no name is in the code; conflicts have their own tool, `crm_set_conflict`, beyond
the brief's sixteen, as do the dashboard snapshot, review queue, import and undo; triggers add
`request` for notes the owner asked for; and `crm_outbound` also keeps the subject, message ID,
thread ID and sent time, which sync_drafts needs to match drafts to sends. The schema version is in
`crm_meta`; a version 2 database is migrated in place, and one from the first build is refused with
instructions to rebuild it.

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
6. Unknown domains create an org of kind `other` with `engagement_orgs`' suggested type, under the main
   domain (`emails.vendor.example` gives `vendor.example`; two-part endings such as `co.uk` and shared
   hosts such as `github.io` keep one label more). A lookup tries the exact domain first, so an org given
   a subdomain on purpose stays its own. Webmail and the owner's own domains never create an org.
7. Role mailboxes, conference rooms and meeting bots are not people; accounts-payable mailboxes become
   billing emails on the org.
8. `ignored_domains` in crm.toml (each with its subdomains) are senders to skip: the sync jobs make no
   org, person or touch from them. A person there can still be added by hand.

Merges carry everything along: relationships (and their stage history), opportunities, notes, links,
conflicts and referrals, and the stricter of the two zones.

## Sync jobs

| Job | Source | Schedule |
|---|---|---|
| `mail` | Work Gmail | hourly |
| `calendar` | Work and personal Google Calendar | hourly |
| `drafts` | Gmail drafts and sent mail, and the drafting task's log (`data/portfolio/drafts`) | hourly |
| `fireflies` | Fireflies transcripts (deduped against the calendar event) | daily |
| `messages` | Apple Messages on the Mac (metadata only) + Apple Contacts | daily |
| `quickbooks` | QuickBooks customers and invoices (no amounts) | daily |
| `openclaw` | `ie.db`: entities, engagement_orgs, contacts, engagement_observations, contact_activities | after each snapshot |

`crm sync <job> [--input file] [--dry-run]`. `messages` reads `chat.db` and the AddressBook directly
(grant Full Disk Access) or an export file; `openclaw` reads `ie.db` read-only. The others take
normalized records from a provider: a JSON/JSONL file, or a function OpenClaw already has, named in
`crm.toml`:

```toml
[crm.providers]
mail = "openclaw.ingest.gmail:records_for_crm"   # fn(cursor, config) -> (records, new_cursor)
```

`drafts` matches each prepared note to what was sent, by draft ID, then thread, and links the first
reply. It keeps only the subject line; the log's body starts and assessments are never read.
Record formats are in [docs/SYNC_FORMATS.md](docs/SYNC_FORMATS.md). A launchd template is in `deploy/`.

## Migration runbook

Each step is a dry run first; read the diff, then apply.

1. **OpenClaw backfill.** `crm openclaw-describe`, fix any column overrides in `crm.toml`, then
   `crm sync openclaw --dry-run` and `crm sync openclaw`.
2. **Dashboard partner list.** From a claude.ai session, read the dashboard's `data/portfolio/partners`
   documents and pass them to `crm_import(format="dashboard_partners", rows=[...])`; check the preview,
   then call again with `dry_run=false`. Sponsors' `linked` companies become portfolio relationships
   owned by the sponsor (and `owns` links); `last` dates seed last-touch dates.
3. **Relationship log.** The same for `data/portfolio/contacts` with `format="dashboard_contacts"`:
   each person gets a person-level relationship keeping type, cadence, next step and follow-up date;
   the to-do stays on the dashboard and only its ID is kept. Then retire the relationship-log upkeep
   task's writes and have the dashboard read `crm_dashboard_snapshot(collection="contacts")`.
4. **Relationship map.** Save the map page's HTML on the CRM's machine (or its `window.D` as JSON),
   then `crm import network_map map.html --options '{"through": "YYYY-MM-DD"}'`, where the date is the
   one its counts run to, and again with `--apply`. Its groups become categories, its meeting and email
   counts baselines through that date, its ties org links, and its people with a full name or address
   join their firm; first names alone and partial addresses are skipped and counted. Firms in its client
   and board-seat groups get a client or portfolio relationship when they have none. A firm's last
   contact on the map counts as a touch, so the due list does not call it never touched.
   `crm map-logos map.html logos.json` copies its logos once, for the page.
5. **Fireflies contacts.** `crm_import(format="fireflies_contacts", rows=[{"email": ...}, ...])`.
6. **QuickBooks.** `crm_import(format="quickbooks_customers", ...)`, then the `quickbooks` job for invoices.
   "Sample Customer" is skipped; customers whose names normalize alike land on one org.
7. **Prospect sheet.** Export to CSV, then
   `crm import orgs prospects.csv --options '{"default_kind": "company"}' --mapping '{...}'`.
   Only tiers A and B get a prospect relationship; the conflict column sets the org's conflict flag.
8. **Conflicts register.** Enter diligence targets, past diligence subjects, competitors of portfolio
   companies and sponsor exclusivities with `crm_set_conflict`. They stay in the database only.
9. **Apple Contacts.** The `messages` job adds phones for people already in the CRM; nothing else is imported.
10. **Drafts.** Point the `drafts` provider at the drafting log and Gmail, run it once with `--dry-run`,
   then hourly.
11. **Cutover.** The brief writes `crm_dashboard_snapshot` to the dashboard and uses `crm_due` for the
    Monday list; stop writing `data/portfolio/partners` and `data/portfolio/contacts` by hand.
12. **The CRM page.** Put the page's link in `crm.toml` (`[page] artifact`) and set up its daily
    refresh (below).

`crm check` runs the acceptance checks that need no outside data: every merged record has a merge
log entry, no duplicate people among the 20 most-contacted addresses, the dashboard import count
(`--expect-dashboard-orgs 36`), the relationship log as person-level relationships with cadences
(`--expect-contacts N`), and a stage history entry for every opportunity's current stage. The tests
cover the brief's outreach checks: a second agent asking within 14 days is refused, and a meeting
booked after a sponsor note shows the note, the reply and the meeting in `crm_attribution`.

## The CRM page

A claude.ai dashboard page reads the CRM through files that `crm export-page DIR` writes, each
`{rows, meta}` with the code that made the rows:

| File | Tab | Rows |
|---|---|---|
| `relationships.json` | Due list and pipeline | Every relationship, firm or person: type, stage, cadence, last touch, days over, next step |
| `network_firms.json` | Network | Every node of the map (an org or person with a category): group, relationship, meetings, sent emails, first and last contact, recency, recent subject lines |
| `network_people.json` | Network | The people at each firm node, with their meetings and last contact |
| `network_links.json` | Network | Ties between two nodes, with the map's code for each kind |

Network counts are the map's baselines through their date plus the CRM's meetings and sent email after
it, one per interaction; recency is Active within 60 days, Recent within 183, else Dormant. Logos are a
fixed file made once by `crm map-logos`. No phones, and email addresses only as the name of a person the
CRM has no name for. Everyone who can open the page can read these files.

A scheduled task in the Claude desktop app on the Mac mini refreshes the page daily: install the CRM
there, set `[page] artifact`, and paste the prompt in [deploy/page-refresh-task.md](deploy/page-refresh-task.md).

## The web app

`crm ui` serves a web app for the owner on this machine only (127.0.0.1, port 8765 by default) and prints
a link to open it. It is laid out like the familiar sales CRMs:

- **Today:** who is past their touch cadence (sponsors first, with who to reach at each firm), next steps
  with a Done button (and steps whose dates have passed, to confirm or clear),
  meetings coming up, recent activity, open opportunities and the review count.
- **Today's due list:** "Not now" puts a firm or person off for one month, three months or until a date. It
  waits under "put off" with a Bring back button and returns by itself on the date; no touch is logged. A
  mail icon beside each named person opens a blank email in your mail app; it is left out for people marked
  do not contact (they are not listed) or with no work email.
- **Companies and People:** sortable tables with filters (relationship, tier, stage, group, recency, due only;
  for companies also segment and target list, from tags such as `target: <list>`). A company tagged
  `conflict-check` shows "Check first".
- **Record pages:** a stage path across the top; the relationship's properties (type, tier, stage,
  cadence, next step, audience, notes) edited in place; details; a composer to log a call, meeting,
  email or text; the timeline; opportunities; ties to other firms; people; warm paths; conflicts; and,
  for a person, whether agents may prepare a note to them today and why not.
- **Pipeline:** relationships as cards grouped by stage, type or tier; drag a card to change it. A red
  edge means a relationship is past its cadence.
- **Opportunities:** a board by stage with the value in each column; drag to move a sale along.
- **Network:** the relationship map. Every firm and person with a map group, placed around you by group
  and sized by meetings and sent email, with lines to you for those in touch within 60 days and the ties
  between firms (backing, diligence, service, board and so on). Filter by group, recency or name; click a
  circle for its counts, ties, people and recent subjects, with a link to its record page. Below it, each
  group's active, recent and dormant share and a table of everyone on the map. Record pages with a group
  have a Map button. Logos show when `--logos` names the file `crm map-logos` writes (image data URLs only).
- **Review queue** (same, moved firms, different) and **Changes**, where any batch can be undone.
- ⌘K (or /) searches companies and people and runs commands; every change shows a toast with Undo.

Every read and write goes through the tool functions, as the caller given by `--caller` (default: the
first of `human_callers`), so the change log, undo, data zones and the do-not-contact rule all apply.

Branding: the `[ui]` table in crm.toml names the app and sets its mark or logo, its colours and its
heading font (see crm.example.toml). The firm's own values live there, not in this repository. Colours
must be `#rrggbb` and the logo a local image file; anything else is left out and `crm ui` says why.

Safety: the app listens on the loopback address only and refuses other `Host` headers. The printed link
carries a random token (or `CRM_UI_TOKEN`); opening it sets an HttpOnly, SameSite=Lax cookie that every
other request needs. API calls are JSON POSTs with a custom header, so another site cannot make them.
Data reaches the page as text only, under a Content-Security-Policy that allows this origin's scripts
alone; no CDN, no build step. To use it from a laptop, forward the port: `ssh -L 8765:127.0.0.1:8765
mac-mini`, then open the printed link. Or keep it on this machine and let a private proxy here reach it,
such as `tailscale serve --bg --https=443 http://127.0.0.1:8765` (tailnet devices only), and list the
name it forwards with in crm.toml `[ui] hosts`; the token is still required.

```bash
crm ui --open                 # or: crm ui --port 8800 --caller assistant (an agent's view)
crm ui --logos ~/crm/logos.json   # the network page with the map's logos
```

## Guardrails

- Touches store subject lines and source IDs only, never message, transcript or text bodies.
- Work addresses first; personal emails and phones only arrive from real correspondence.
- `crm_due` and the partners snapshot carry work emails only and no phones.
- Conflicts show on every org view, search result, due list and snapshot, and block outreach.
- Client-zone records reach only callers registered for that client.
- The CRM never sends anything and never writes to `ie.db`.

## Development

```bash
python3 -m pytest -q
```

Tests use fictional names and domains only. See `CLAUDE.md` for conventions.
