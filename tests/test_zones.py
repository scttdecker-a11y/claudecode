"""Data zones, the caller registry, undo limits, the reserved sync prefix, the pinned caller and schema versions.
All names, firms and addresses are fictional."""

import asyncio
import json
import sqlite3

import pytest

from openclaw_crm import CRM, core
from openclaw_crm.db import CRMError, PermissionDenied
from openclaw_crm.server import build_server
from openclaw_crm.tools import build_tools


def call(server, name, args):
    result = asyncio.run(server.call_tool(name, args))
    content = getattr(result, "content", result)
    if isinstance(content, tuple):
        content = content[0]
    return json.loads(content[0].text)


def fails(server, name, args) -> str:
    with pytest.raises(Exception) as exc:
        asyncio.run(server.call_tool(name, args))
    return str(exc.value)


@pytest.fixture
def zoned(crm, config):
    """Kestrel is a client; Cobalt Care is a diligence target held in Kestrel's client zone."""
    config.callers = {
        "diligence-agent": {"tools": ["*"], "zones": ["yours", "public", "client"], "clients": ["Kestrel Partners"]},
        "other-diligence": {"tools": ["*"], "zones": ["yours", "public", "client"], "clients": ["Birch Capital"]},
        "prospect-tracker": {"tools": ["crm_search", "crm_get_org", "crm_get_person", "crm_can_contact"]},
    }
    with crm.write("owner", "test") as tx:
        client = core.upsert_org(tx, name="Kestrel Partners", kind="pe_firm", domains=["kestrel.example"])["org_id"]
        core.upsert_org(tx, name="Birch Capital", kind="pe_firm", domains=["birch.example"])
        core.set_relationship(tx, client, type="client")
        target = core.upsert_org(tx, name="Cobalt Care", domains=["cobalt.example"], zone="client",
                                 zone_org_id=client)["org_id"]
        pid = core.upsert_person(tx, full_name="Morgan Blake", emails=["morgan@cobalt.example"], role="CEO",
                                 zone="client", zone_org_id=client)["person_id"]
        tid, _ = core.record_touch(tx, person_id=pid, channel="meeting", at="2026-12-01", subject="Management call",
                                   source="manual")
        core.set_opportunity(tx, org_id=client, offer="diligence")
        core.set_opportunity(tx, org_id=target, offer="diagnostic")
    zone = crm.conn.execute("SELECT zone, zone_org_id FROM crm_touches WHERE id = ?", (tid,)).fetchone()
    assert tuple(zone) == ("client", client), "touches inherit the person's client zone"
    return {"client": client, "target": target, "person": pid}


def test_client_zone_records_reach_only_their_callers(crm, zoned):
    server = build_server(crm)
    for caller in ("assistant", "other-diligence", "prospect-tracker"):
        assert call(server, "crm_search", {"query": "Cobalt", "caller": caller})["results"] == [], caller
        assert "no org matches" in fails(server, "crm_get_org", {"name": "Cobalt Care", "caller": caller})
        assert "no person matches" in fails(server, "crm_get_person", {"email": "morgan@cobalt.example",
                                                                       "caller": caller})
    seen = call(server, "crm_search", {"query": "Cobalt", "caller": "diligence-agent"})["results"]
    assert {r["name"] for r in seen} == {"Cobalt Care", "Morgan Blake"}
    assert seen[0]["zone"] == "client"
    owner_view = call(server, "crm_get_org", {"name": "Cobalt Care", "caller": "owner"})
    assert owner_view["people"][0]["name"] == "Morgan Blake"

    pipe = call(server, "crm_pipeline", {"caller": "assistant"})["opportunities"]
    assert pipe["open"] == 1, "the client-zone opportunity is not counted for an unregistered caller"
    assert call(server, "crm_pipeline", {"caller": "diligence-agent"})["opportunities"]["open"] == 2


def test_writes_to_a_hidden_zone_are_refused(crm, zoned):
    server = build_server(crm)
    assert "data zone" in fails(server, "crm_upsert_org", {"caller": "assistant", "org_id": zoned["target"],
                                                          "notes": "x"})
    assert "data zone" in fails(server, "crm_upsert_person", {"caller": "assistant", "person_id": zoned["person"],
                                                             "title": "x"})
    assert "data zone" in fails(server, "crm_upsert_org", {"caller": "assistant", "name": "Elm Labs",
                                                          "zone": "client", "zone_client": "Kestrel Partners"})
    ok = call(server, "crm_upsert_org", {"caller": "diligence-agent", "org_id": zoned["target"], "notes": "Q4"})
    assert ok["record"]["org"]["notes"] == "Q4"


def test_tool_registry(crm, zoned, config):
    server = build_server(crm)
    assert "not registered for crm_upsert_org" in fails(server, "crm_upsert_org", {"caller": "prospect-tracker",
                                                                                   "name": "Elm Labs"})
    assert call(server, "crm_search", {"query": "Kestrel", "caller": "prospect-tracker"})["results"]
    config.require_registration = True
    assert "not registered" in fails(server, "crm_search", {"query": "Kestrel", "caller": "stranger"})
    assert call(server, "crm_search", {"query": "Kestrel", "caller": "owner"})["results"]


def test_sync_prefix_is_reserved_and_undo_is_limited_to_own_batches(crm):
    server = build_server(crm)
    assert "reserved for sync jobs" in fails(server, "crm_upsert_org", {"caller": "sync:mail", "name": "Elm Labs"})
    mine = call(server, "crm_upsert_org", {"caller": "assistant", "name": "Elm Labs", "domains": ["elm.example"]})
    assert "own" in fails(server, "crm_undo", {"caller": "comms-desk", "batch_id": mine["batch_id"]})
    listing = call(server, "crm_undo", {"caller": "comms-desk"})
    assert listing["batches"] == [], "an agent's listing shows only its own batches"
    assert call(server, "crm_undo", {"caller": "assistant", "batch_id": mine["batch_id"]})["reversed"] >= 1
    again = call(server, "crm_upsert_org", {"caller": "assistant", "name": "Elm Labs"})
    assert call(server, "crm_undo", {"caller": "owner", "batch_id": again["batch_id"]})["reversed"] >= 1


def test_pinned_caller(crm, zoned):
    crm.pinned_caller = "prospect-tracker"
    server = build_server(crm)
    assert "cannot act as 'owner'" in fails(server, "crm_search", {"query": "Cobalt", "caller": "owner"})
    assert call(server, "crm_search", {"query": "Cobalt"})["results"] == []
    assert "not registered for crm_upsert_org" in fails(server, "crm_upsert_org", {"name": "Elm Labs",
                                                                                   "caller": "prospect-tracker"})


def test_nineteen_tools(crm):
    names = [fn.__name__ for fn, _ in build_tools(crm)]
    assert len(names) == len(set(names)) == 19
    assert {"crm_can_contact", "crm_log_outbound", "crm_set_opportunity", "crm_paths", "crm_attribution",
            "crm_set_conflict", "crm_dashboard_snapshot", "crm_undo"} <= set(names)


def test_a_version_1_database_is_refused(tmp_path, config):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE crm_meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO crm_meta VALUES ('schema_version', '1')")
    conn.commit()
    conn.close()
    config.db_path = path
    with pytest.raises(CRMError, match="rebuild"):
        CRM(config)


def test_core_write_checks_zone_without_tools(crm, zoned):
    access = crm.access_for("assistant")
    with pytest.raises(PermissionDenied):
        with crm.write("assistant", "test", access=access) as tx:
            core.record_touch(tx, person_id=zoned["person"], channel="call", at="2026-12-02", source="agent")
