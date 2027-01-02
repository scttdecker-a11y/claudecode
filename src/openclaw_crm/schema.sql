-- OpenClaw CRM schema (SQLite).
--
-- The brief's twelve tables are crm_orgs, crm_people, crm_affiliations,
-- crm_relationships, crm_touches, crm_sources, crm_merges, crm_opportunities,
-- crm_stage_history, crm_org_links, crm_outbound and crm_conflicts. Version 3 adds
-- crm_categories and crm_baselines for the network map. The array
-- fields the brief puts on orgs and people (domains[], emails[], phones[]) live in
-- their own tables so that one email or domain can belong to exactly one record,
-- which identity resolution depends on. The remaining tables are bookkeeping:
-- the change log that makes every write reversible, the review queue, and sync
-- job state.
--
-- Data zones: orgs, people, touches and opportunities carry a zone ('yours',
-- 'client' or 'public'). A client-zone record names its client in zone_org_id and
-- is returned only to callers registered for that client (see access.py).
--
-- Timestamps are ISO 8601 strings in the configured zone (Pacific by default),
-- with their UTC offset. Touches also carry at_ts (Unix seconds) for ordering.
-- JSON columns hold arrays of strings.

CREATE TABLE IF NOT EXISTS crm_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS crm_orgs (
    id              INTEGER PRIMARY KEY,
    name            TEXT NOT NULL,
    kind            TEXT NOT NULL DEFAULT 'other'
                    CHECK (kind IN ('pe_firm', 'company', 'search_firm', 'bank_consultant', 'expert_network', 'other')),
    suggested_kind  TEXT,                           -- e.g. engagement_orgs' guess, for orgs still of kind 'other'
    website         TEXT,
    entity_id       INTEGER,                        -- OpenClaw entities.id, nullable
    segment         TEXT,
    category        TEXT,                           -- a crm_categories key: the org's group on the network map
    hq              TEXT,
    aliases         TEXT NOT NULL DEFAULT '[]',     -- other names (QuickBooks names, former names)
    tags            TEXT NOT NULL DEFAULT '[]',
    billing_emails  TEXT NOT NULL DEFAULT '[]',     -- accounts-payable mailboxes; never people
    conflict_flag   INTEGER NOT NULL DEFAULT 0,     -- blocks prospect outreach; shown on every view
    conflict_note   TEXT,
    notes           TEXT,
    zone            TEXT NOT NULL DEFAULT 'yours' CHECK (zone IN ('yours', 'client', 'public')),
    zone_org_id     INTEGER REFERENCES crm_orgs(id),  -- the client, when zone is 'client'
    merged_into_id  INTEGER REFERENCES crm_orgs(id),
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS crm_orgs_name ON crm_orgs(name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS crm_orgs_entity ON crm_orgs(entity_id);
CREATE INDEX IF NOT EXISTS crm_orgs_category ON crm_orgs(category);

CREATE TABLE IF NOT EXISTS crm_org_domains (
    id          INTEGER PRIMARY KEY,
    domain      TEXT NOT NULL UNIQUE,
    org_id      INTEGER NOT NULL REFERENCES crm_orgs(id),
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS crm_org_domains_org ON crm_org_domains(org_id);

CREATE TABLE IF NOT EXISTS crm_people (
    id              INTEGER PRIMARY KEY,
    full_name       TEXT,
    name_quality    INTEGER NOT NULL DEFAULT 0,     -- see identity.NAME_SOURCE_QUALITY
    name_source     TEXT,
    title           TEXT,
    linkedin        TEXT,
    notes           TEXT,
    tags            TEXT NOT NULL DEFAULT '[]',
    do_not_contact  INTEGER NOT NULL DEFAULT 0,
    category        TEXT,                           -- set for a person shown as a node of their own on the map
    zone            TEXT NOT NULL DEFAULT 'yours' CHECK (zone IN ('yours', 'client', 'public')),
    zone_org_id     INTEGER REFERENCES crm_orgs(id),  -- the client, when zone is 'client'
    merged_into_id  INTEGER REFERENCES crm_people(id),
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS crm_people_name ON crm_people(full_name COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS crm_person_emails (
    id          INTEGER PRIMARY KEY,
    email       TEXT NOT NULL UNIQUE,               -- lower case
    person_id   INTEGER NOT NULL REFERENCES crm_people(id),
    kind        TEXT NOT NULL DEFAULT 'work' CHECK (kind IN ('work', 'personal')),
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS crm_person_emails_person ON crm_person_emails(person_id);

CREATE TABLE IF NOT EXISTS crm_person_phones (
    id          INTEGER PRIMARY KEY,
    phone       TEXT NOT NULL UNIQUE,               -- E.164
    person_id   INTEGER NOT NULL REFERENCES crm_people(id),
    kind        TEXT NOT NULL DEFAULT 'mobile',
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS crm_person_phones_person ON crm_person_phones(person_id);

CREATE TABLE IF NOT EXISTS crm_affiliations (
    id          INTEGER PRIMARY KEY,
    person_id   INTEGER NOT NULL REFERENCES crm_people(id),
    org_id      INTEGER NOT NULL REFERENCES crm_orgs(id),
    role        TEXT NOT NULL DEFAULT '',           -- partner, principal, CEO, board, billing...
    is_primary  INTEGER NOT NULL DEFAULT 0,
    start_date  TEXT,
    end_date    TEXT,                               -- set when a person leaves
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    UNIQUE (person_id, org_id, role)
);
CREATE INDEX IF NOT EXISTS crm_affiliations_org ON crm_affiliations(org_id);

CREATE TABLE IF NOT EXISTS crm_relationships (
    id               INTEGER PRIMARY KEY,
    org_id           INTEGER REFERENCES crm_orgs(id),     -- a relationship is with an org...
    person_id        INTEGER REFERENCES crm_people(id),   -- ...or with a person (an advised CEO, a referral source)
    type             TEXT NOT NULL
                     CHECK (type IN ('sponsor', 'client', 'portfolio', 'prospect', 'relationship', 'vendor', 'channel',
                                     'ceo', 'recruiter', 'advisor', 'referral')),
    tier             TEXT CHECK (tier IS NULL OR tier IN ('A', 'B', 'C', 'Pass')),
    stage            TEXT CHECK (stage IS NULL OR stage IN ('target', 'contacted', 'meeting', 'proposal', 'engaged', 'dormant')),
    cadence_days     INTEGER CHECK (cadence_days IS NULL OR cadence_days > 0),
    next_step        TEXT,
    next_step_due    TEXT,                          -- YYYY-MM-DD
    put_off_until    TEXT,                          -- YYYY-MM-DD: not due for a touch before this date
    owner_org_id     INTEGER REFERENCES crm_orgs(id), -- the PE owner, for companies
    audience         TEXT CHECK (audience IS NULL OR audience IN ('board', 'sponsor', 'ceo', 'network')),
    referred_by_person_id INTEGER REFERENCES crm_people(id),
    qb_customer_ids  TEXT NOT NULL DEFAULT '[]',    -- QuickBooks customer IDs; billing is joined at read time
    notes            TEXT,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    CHECK ((org_id IS NULL) != (person_id IS NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS crm_relationships_org ON crm_relationships(org_id) WHERE org_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS crm_relationships_person ON crm_relationships(person_id) WHERE person_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS crm_relationships_owner ON crm_relationships(owner_org_id);

CREATE TABLE IF NOT EXISTS crm_org_links (
    id           INTEGER PRIMARY KEY,
    from_org_id  INTEGER NOT NULL REFERENCES crm_orgs(id),
    to_org_id    INTEGER REFERENCES crm_orgs(id),   -- null when the label names no known org
    kind         TEXT NOT NULL DEFAULT 'other'
                 CHECK (kind IN ('owns', 'placed_owner', 'co_invests', 'invests', 'board', 'customer', 'partner',
                                 'service', 'diligence', 'deal_interest', 'competes_with', 'refers', 'other')),
    label        TEXT,                              -- free text, e.g. the dashboard's "linked" entry or the map's line label
    start_date   TEXT,
    end_date     TEXT,
    source       TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS crm_org_links_pair ON crm_org_links(from_org_id, to_org_id, kind)
    WHERE to_org_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS crm_org_links_label ON crm_org_links(from_org_id, kind, label)
    WHERE to_org_id IS NULL;
CREATE INDEX IF NOT EXISTS crm_org_links_to ON crm_org_links(to_org_id);

CREATE TABLE IF NOT EXISTS crm_touches (
    id          INTEGER PRIMARY KEY,
    person_id   INTEGER REFERENCES crm_people(id),
    org_id      INTEGER REFERENCES crm_orgs(id),
    channel     TEXT NOT NULL CHECK (channel IN ('email', 'meeting', 'call', 'text', 'invoice', 'other')),
    direction   TEXT CHECK (direction IS NULL OR direction IN ('in', 'out', 'both')),
    at          TEXT NOT NULL,                      -- ISO 8601 in the configured zone
    at_ts       INTEGER NOT NULL,                   -- Unix seconds, for ordering
    subject     TEXT,                               -- subject line only; never message bodies
    source      TEXT NOT NULL,                      -- mail, calendar, fireflies, messages, quickbooks, openclaw, manual...
    source_ref  TEXT,                               -- Gmail ID, calendar event ID, Fireflies ID, QuickBooks ID
    event_key   TEXT NOT NULL,                      -- one interaction; shared by its per-person rows
    via         TEXT,                               -- the address or phone the touch came through
    logged_by   TEXT,
    zone        TEXT NOT NULL DEFAULT 'yours' CHECK (zone IN ('yours', 'client', 'public')),
    zone_org_id INTEGER REFERENCES crm_orgs(id),
    created_at  TEXT NOT NULL,
    CHECK (person_id IS NOT NULL OR org_id IS NOT NULL)
);
CREATE UNIQUE INDEX IF NOT EXISTS crm_touches_event_person
    ON crm_touches(event_key, person_id) WHERE person_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS crm_touches_event_org
    ON crm_touches(event_key, org_id) WHERE person_id IS NULL;
CREATE INDEX IF NOT EXISTS crm_touches_person ON crm_touches(person_id, at_ts);
CREATE INDEX IF NOT EXISTS crm_touches_org ON crm_touches(org_id, at_ts);
CREATE INDEX IF NOT EXISTS crm_touches_via ON crm_touches(via);

CREATE TABLE IF NOT EXISTS crm_opportunities (
    id               INTEGER PRIMARY KEY,
    org_id           INTEGER NOT NULL REFERENCES crm_orgs(id),
    person_id        INTEGER REFERENCES crm_people(id),   -- the buyer, when known
    offer            TEXT NOT NULL,                 -- one of config.offers
    stage            TEXT NOT NULL CHECK (stage IN ('identified', 'qualified', 'proposal', 'won', 'lost')),
    value            REAL,                          -- an estimate; billing stays in QuickBooks
    source           TEXT,                          -- one of config.opportunity_sources
    origin_touch_id  INTEGER REFERENCES crm_touches(id),
    opened           TEXT NOT NULL,                 -- YYYY-MM-DD
    closed           TEXT,                          -- set when won or lost
    notes            TEXT,
    zone             TEXT NOT NULL DEFAULT 'yours' CHECK (zone IN ('yours', 'client', 'public')),
    zone_org_id      INTEGER REFERENCES crm_orgs(id),
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS crm_opportunities_org ON crm_opportunities(org_id);

CREATE TABLE IF NOT EXISTS crm_stage_history (
    id              INTEGER PRIMARY KEY,
    record_type     TEXT NOT NULL CHECK (record_type IN ('relationship', 'opportunity')),
    record_id       INTEGER NOT NULL,
    from_stage      TEXT,
    to_stage        TEXT,
    at              TEXT NOT NULL,
    by              TEXT NOT NULL,                  -- the caller: an agent or the owner
    cause_touch_id  INTEGER REFERENCES crm_touches(id),
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS crm_stage_history_record ON crm_stage_history(record_type, record_id);

CREATE TABLE IF NOT EXISTS crm_outbound (
    id                INTEGER PRIMARY KEY,
    person_id         INTEGER REFERENCES crm_people(id),
    org_id            INTEGER REFERENCES crm_orgs(id),
    format            TEXT NOT NULL,                -- the template or draft type
    trigger           TEXT NOT NULL CHECK (trigger IN ('cadence', 'event', 'request')),
    trigger_ref       TEXT,                         -- e.g. the message a reply draft answers
    agent             TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'prepared' CHECK (status IN ('prepared', 'edited', 'sent', 'not_sent')),
    edited            INTEGER NOT NULL DEFAULT 0,   -- the owner changed it before sending (kept once sent)
    subject           TEXT,                         -- subject line only; never the body
    gmail_draft_id    TEXT,
    gmail_message_id  TEXT,                         -- the draft's message ID
    gmail_thread_id   TEXT,
    source_ref        TEXT UNIQUE,                  -- e.g. 'drafts:<log id>' for notes from the drafting log
    sent_touch_id     INTEGER REFERENCES crm_touches(id),
    reply_touch_id    INTEGER REFERENCES crm_touches(id),
    prepared_at       TEXT NOT NULL,
    sent_at           TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    CHECK (person_id IS NOT NULL OR org_id IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS crm_outbound_person ON crm_outbound(person_id, prepared_at);
CREATE INDEX IF NOT EXISTS crm_outbound_draft ON crm_outbound(gmail_draft_id);
CREATE INDEX IF NOT EXISTS crm_outbound_message ON crm_outbound(gmail_message_id);
CREATE INDEX IF NOT EXISTS crm_outbound_thread ON crm_outbound(gmail_thread_id);

CREATE TABLE IF NOT EXISTS crm_conflicts (
    id              INTEGER PRIMARY KEY,
    org_id          INTEGER NOT NULL REFERENCES crm_orgs(id),
    kind            TEXT NOT NULL CHECK (kind IN ('diligence_target', 'past_diligence_subject',
                                                  'portfolio_competitor', 'sponsor_exclusivity', 'other')),
    against_org_id  INTEGER REFERENCES crm_orgs(id),  -- e.g. the portfolio company it competes with
    blocks          TEXT NOT NULL DEFAULT 'outreach' CHECK (blocks IN ('outreach', 'offers', 'all')),
    until           TEXT,                           -- YYYY-MM-DD; open-ended when null
    note            TEXT,
    source          TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS crm_conflicts_key ON crm_conflicts(org_id, kind, IFNULL(against_org_id, 0));
CREATE INDEX IF NOT EXISTS crm_conflicts_against ON crm_conflicts(against_org_id);

-- The groups of the network map (operating seats, clients, investor network...), in the order it lays them out.
CREATE TABLE IF NOT EXISTS crm_categories (
    id          INTEGER PRIMARY KEY,
    key         TEXT NOT NULL UNIQUE,               -- short code, e.g. 'inv'
    label       TEXT NOT NULL,
    sort        INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- Contact counted before the CRM's own touches begin, from a source that gave totals rather than
-- single touches (the network map). Reads add a record's rows together, then the touches after
-- `through` on top of them; the latest last_at counts as a touch for the due list.
CREATE TABLE IF NOT EXISTS crm_baselines (
    id           INTEGER PRIMARY KEY,
    record_type  TEXT NOT NULL CHECK (record_type IN ('person', 'org')),
    record_id    INTEGER NOT NULL,
    source       TEXT NOT NULL,                     -- e.g. 'network_map'
    source_ref   TEXT NOT NULL DEFAULT '',          -- the source's own id: one row per map node a record stands for
    through      TEXT NOT NULL,                     -- YYYY-MM-DD: the counts run to this date
    meetings     INTEGER NOT NULL DEFAULT 0,
    emails       INTEGER NOT NULL DEFAULT 0,        -- sent email
    first_at     TEXT,                              -- YYYY-MM-DD
    last_at      TEXT,                              -- YYYY-MM-DD
    recent       TEXT NOT NULL DEFAULT '[]',        -- latest subject lines, newest first; never bodies
    note         TEXT,                              -- the source's one line on the record (an org's note, a person's role)
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    UNIQUE (record_type, record_id, source, source_ref)
);

CREATE TABLE IF NOT EXISTS crm_sources (
    id           INTEGER PRIMARY KEY,
    record_type  TEXT NOT NULL,                     -- org, person, affiliation, relationship, touch, outbound
    record_id    INTEGER NOT NULL,
    field        TEXT NOT NULL DEFAULT '',          -- '' for the whole record
    source       TEXT NOT NULL,
    source_ref   TEXT NOT NULL DEFAULT '',
    first_seen   TEXT NOT NULL,
    last_seen    TEXT NOT NULL,
    UNIQUE (record_type, record_id, field, source, source_ref)
);
CREATE INDEX IF NOT EXISTS crm_sources_ref ON crm_sources(source, source_ref);

CREATE TABLE IF NOT EXISTS crm_merges (
    id           INTEGER PRIMARY KEY,
    record_type  TEXT NOT NULL CHECK (record_type IN ('person', 'org')),
    kept_id      INTEGER NOT NULL,
    merged_id    INTEGER NOT NULL,
    reason       TEXT NOT NULL,
    by           TEXT NOT NULL,                     -- a rule name, or the human caller
    at           TEXT NOT NULL,
    batch_id     TEXT NOT NULL,                     -- the change-log batch that undoes it
    undone_at    TEXT
);

CREATE TABLE IF NOT EXISTS crm_review_queue (
    id           INTEGER PRIMARY KEY,
    record_type  TEXT NOT NULL CHECK (record_type IN ('person', 'org')),
    a_id         INTEGER NOT NULL,                  -- the older record
    b_id         INTEGER NOT NULL,                  -- the newer record
    reason       TEXT NOT NULL,
    evidence     TEXT NOT NULL DEFAULT '{}',
    status       TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'merged', 'rejected')),
    resolution   TEXT,
    created_at   TEXT NOT NULL,
    resolved_at  TEXT,
    resolved_by  TEXT,
    UNIQUE (record_type, a_id, b_id)
);

CREATE TABLE IF NOT EXISTS crm_changes (
    id           INTEGER PRIMARY KEY,
    batch_id     TEXT NOT NULL,                     -- one tool call, or one merge inside it
    root_batch   TEXT NOT NULL,                     -- the whole tool call
    at           TEXT NOT NULL,
    caller       TEXT NOT NULL,
    tool         TEXT NOT NULL,
    op           TEXT NOT NULL CHECK (op IN ('insert', 'update', 'delete')),
    record_type  TEXT NOT NULL,                     -- table name
    record_id    INTEGER NOT NULL,
    before       TEXT,
    after        TEXT,
    undone_at    TEXT
);
CREATE INDEX IF NOT EXISTS crm_changes_batch ON crm_changes(batch_id);
CREATE INDEX IF NOT EXISTS crm_changes_root ON crm_changes(root_batch);
CREATE INDEX IF NOT EXISTS crm_changes_record ON crm_changes(record_type, record_id);

CREATE TABLE IF NOT EXISTS crm_sync_state (
    job          TEXT PRIMARY KEY,
    cursor       TEXT,
    last_run_at  TEXT,
    last_status  TEXT,
    last_stats   TEXT
);

CREATE TABLE IF NOT EXISTS crm_sync_runs (
    id           INTEGER PRIMARY KEY,
    job          TEXT NOT NULL,
    started_at   TEXT NOT NULL,
    finished_at  TEXT,
    status       TEXT NOT NULL,
    stats        TEXT,
    error        TEXT
);
