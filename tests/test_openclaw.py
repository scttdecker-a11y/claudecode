import sqlite3

from openclaw_crm import queries
from openclaw_crm.entities import EntityIndex
from openclaw_crm.sync import ListProvider, run_job

from .conftest import OWNER, counts


def _crm_with_ie(crm, ie_db):
    crm.config.ie_db_path = ie_db
    crm.entities = EntityIndex(ie_db)
    return crm


def test_backfill_from_ie_db(crm, ie_db):
    _crm_with_ie(crm, ie_db)
    res = run_job(crm, "openclaw")
    assert res["status"] == "ok" and res["stats"].get("errors", 0) == 0, res
    north = queries.get_org(crm.conn, domain="northwind.example")
    assert north["org"]["name"] == "Northwind Health" and north["org"]["entity_id"] == 1
    assert north["org"]["kind"] == "company"
    dana = north["people"][0]
    assert dana["name"] == "Dana Reyes" and dana["title"] == "CEO"
    person = queries.get_person(crm.conn, email="dana@northwind.example")
    assert person["person"]["phones"] == ["+15550102000"]
    # The observation and the contact activity are the same Gmail message: one touch.
    assert len(person["recent_touches"]) == 1 and person["recent_touches"][0]["subject"] == "Board deck"
    # Unknown domain: an org of kind other with the suggested type; webmail makes no org.
    bluefin = queries.get_org(crm.conn, domain="bluefin.example")
    assert bluefin["org"]["kind"] == "other" and bluefin["org"]["suggested_kind"] == "pe_firm"
    assert [p["name"] for p in bluefin["people"]] == ["Lee Park"]  # notes@ is a role mailbox
    assert not queries.search(crm.conn, domain="gmail.com", record_type="org")["results"]
    # The TBD placeholder is dropped; the unlinked entity has no contacts, so no org.
    assert not queries.search(crm.conn, query="TBD")["results"]
    assert not queries.search(crm.conn, query="Unlinked")["results"]

    before = counts(crm)
    run_job(crm, "openclaw")
    assert counts(crm) == before, "an incremental rerun adds nothing"


def test_mail_sync_after_backfill_does_not_double_count(crm, ie_db):
    _crm_with_ie(crm, ie_db)
    run_job(crm, "openclaw")
    before = crm.conn.execute("SELECT COUNT(*) FROM crm_touches").fetchone()[0]
    mail = [{"id": "18c0a1b2c3d4e5f6", "at": "2026-11-03T09:00:00-08:00",
             "from": {"email": "dana@northwind.example", "name": "Dana Reyes"}, "to": [OWNER],
             "subject": "Board deck"}]
    run_job(crm, "mail", provider=ListProvider(mail))
    assert crm.conn.execute("SELECT COUNT(*) FROM crm_touches").fetchone()[0] == before


def test_incremental_picks_up_new_rows(crm, ie_db):
    _crm_with_ie(crm, ie_db)
    run_job(crm, "openclaw")
    conn = sqlite3.connect(ie_db)
    conn.execute("INSERT INTO engagement_observations VALUES (4, 'lee.park@bluefin.example', 'Lee Park', "
                 "'bluefin.example', 'transcript', '2026-12-12T10:00:00-08:00', 'Follow-up', 'ff-77', "
                 "'2026-12-12 18:00:00')")
    conn.commit()
    conn.close()
    res = run_job(crm, "openclaw")
    assert res["stats"]["touches_added"] == 1
    lee = queries.get_person(crm.conn, email="lee.park@bluefin.example")
    assert lee["recent_touches"][0]["channel"] == "meeting"


def test_new_org_links_to_entity(crm, ie_db):
    _crm_with_ie(crm, ie_db)
    from openclaw_crm import core
    with crm.write("owner", "t") as tx:
        oid = core.upsert_org(tx, name="Unlinked Co")["org_id"]
    assert queries.get_org(crm.conn, org_id=oid, entities=crm.entities)["org"]["entity_name"] == "Unlinked Co"
