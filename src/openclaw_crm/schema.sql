-- OpenClaw CRM schema (SQLite).
--
-- The brief's seven core tables are crm_orgs, crm_people, crm_affiliations,
-- crm_relationships, crm_touches, crm_sources and crm_merges. The array fields
-- the brief puts on orgs and people (domains[], emails[], phones[]) live in
-- their own tables so that one email or domain can belong to exactly one record,
-- which identity resolution depends on. The remaining tables are bookkeeping:
-- the change log that makes every write reversible, the review queue, org-to-org
-- links, and sync job state.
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
    hq              TEXT,
    aliases         TEXT NOT NULL DEFAULT '[]',     -- other names (QuickBooks names, former names)
    tags            TEXT NOT NULL DEFAULT '[]',
    billing_emails  TEXT NOT NULL DEFAULT '[]',     -- accounts-payable mailboxes; never people
    conflict_flag   INTEGER NOT NULL DEFAULT 0,     -- blocks prospect outreach; shown on every view
    conflict_note   TEXT,
    notes           TEXT,
    merged_into_id  INTEGER REFERENCES crm_orgs(id),
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS crm_orgs_name ON crm_orgs(name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS crm_orgs_entity ON crm_orgs(entity_id);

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
    org_id           INTEGER NOT NULL UNIQUE REFERENCES crm_orgs(id),
    type             TEXT NOT NULL
                     CHECK (type IN ('sponsor', 'client', 'portfolio', 'prospect', 'relationship', 'vendor', 'channel')),
    tier             TEXT CHECK (tier IS NULL OR tier IN ('A', 'B', 'C', 'Pass')),
    stage            TEXT CHECK (stage IS NULL OR stage IN ('target', 'contacted', 'meeting', 'proposal', 'engaged', 'dormant')),
    cadence_days     INTEGER CHECK (cadence_days IS NULL OR cadence_days > 0),
    next_step        TEXT,
    next_step_due    TEXT,                          -- YYYY-MM-DD
    owner_org_id     INTEGER REFERENCES crm_orgs(id), -- the PE owner, for companies
    qb_customer_ids  TEXT NOT NULL DEFAULT '[]',    -- QuickBooks customer IDs; billing is joined at read time
    notes            TEXT,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS crm_relationships_owner ON crm_relationships(owner_org_id);

CREATE TABLE IF NOT EXISTS crm_org_links (
    id           INTEGER PRIMARY KEY,
    from_org_id  INTEGER NOT NULL REFERENCES crm_orgs(id),
    to_org_id    INTEGER REFERENCES crm_orgs(id),   -- null when the label names no known org
    label        TEXT NOT NULL,
    source       TEXT,
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS crm_org_links_from ON crm_org_links(from_org_id);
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

CREATE TABLE IF NOT EXISTS crm_sources (
    id           INTEGER PRIMARY KEY,
    record_type  TEXT NOT NULL,                     -- org, person, affiliation, relationship, touch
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
