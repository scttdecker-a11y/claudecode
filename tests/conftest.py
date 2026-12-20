"""Fixtures. All names, firms and addresses here are fictional: this repository is public."""

from __future__ import annotations

import sqlite3

import pytest

from openclaw_crm import CRM, Config

OWNER = "owner@ownfirm.example"

DATA_TABLES = ["crm_orgs", "crm_org_domains", "crm_people", "crm_person_emails", "crm_person_phones",
               "crm_affiliations", "crm_relationships", "crm_org_links", "crm_touches", "crm_opportunities",
               "crm_stage_history", "crm_outbound", "crm_conflicts", "crm_categories", "crm_baselines", "crm_sources",
               "crm_merges", "crm_review_queue", "crm_changes"]


@pytest.fixture
def config(tmp_path) -> Config:
    return Config(db_path=tmp_path / "crm.db", owner_emails=[OWNER], internal_domains=["ownfirm.example"],
                  human_callers=["owner"], extra_webmail_domains=["webmail.example"])


@pytest.fixture
def crm(config) -> CRM:
    c = CRM(config)
    yield c
    c.close()


def counts(crm: CRM) -> dict[str, int]:
    return {t: crm.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in DATA_TABLES}


@pytest.fixture
def ie_db(tmp_path):
    """A small stand-in for OpenClaw's ie.db with plausible column names."""
    path = tmp_path / "ie.db"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE entities (id INTEGER PRIMARY KEY, name TEXT, type TEXT, website TEXT);
        CREATE TABLE engagement_orgs (id INTEGER PRIMARY KEY, domain TEXT, suggested_type TEXT, entity_id INTEGER,
                                      created_at TEXT);
        CREATE TABLE contacts (id INTEGER PRIMARY KEY, entity_id INTEGER, name TEXT, email TEXT, title TEXT,
                               phone TEXT, created_at TEXT);
        CREATE TABLE contact_activities (id INTEGER PRIMARY KEY, contact_id INTEGER, activity_type TEXT,
                                         occurred_at TEXT, subject TEXT, notes TEXT, created_at TEXT);
        CREATE TABLE engagement_observations (id INTEGER PRIMARY KEY, email TEXT, name TEXT, domain TEXT,
                                              source TEXT, observed_at TEXT, subject TEXT, message_id TEXT,
                                              created_at TEXT);
        INSERT INTO entities VALUES (1, 'Northwind Health', 'portfolio', 'https://www.northwind.example');
        INSERT INTO entities VALUES (2, 'Unlinked Co', 'company', 'unlinked.example');
        INSERT INTO engagement_orgs VALUES (1, 'northwind.example', 'company', 1, '2026-03-01 10:00:00');
        INSERT INTO engagement_orgs VALUES (2, 'bluefin.example', 'pe_firm', NULL, '2026-03-01 10:00:00');
        INSERT INTO engagement_orgs VALUES (3, 'gmail.com', 'other', NULL, '2026-03-01 10:00:00');
        INSERT INTO contacts VALUES (1, 1, 'Dana Reyes', 'dana@northwind.example', 'CEO', '(555) 010-2000',
                                     '2026-03-02 10:00:00');
        INSERT INTO contacts VALUES (2, 1, 'TBD — Primary Contact', NULL, NULL, NULL, '2026-03-02 10:00:00');
        INSERT INTO contact_activities VALUES (1, 1, 'email', '2026-11-03T09:00:00-08:00', 'Board deck',
                                               'Gmail id 18c0a1b2c3d4e5f6', '2026-11-03 17:00:00');
        INSERT INTO engagement_observations VALUES (1, 'dana@northwind.example', 'Dana Reyes', 'northwind.example',
                                                    'email', '2026-11-03T09:00:00-08:00', 'Board deck',
                                                    '18c0a1b2c3d4e5f6', '2026-11-03 17:00:00');
        INSERT INTO engagement_observations VALUES (2, 'lee.park@bluefin.example', 'Lee Park', 'bluefin.example',
                                                    'email', '2026-12-01T08:00:00-08:00', 'Intro', '18c0ffff00001111',
                                                    '2026-12-01 16:00:00');
        INSERT INTO engagement_observations VALUES (3, 'notes@bluefin.example', NULL, 'bluefin.example',
                                                    'email', '2026-12-01T08:00:00-08:00', 'Notes', '18c0ffff00002222',
                                                    '2026-12-01 16:00:00');
    """)
    conn.commit()
    conn.close()
    return path
