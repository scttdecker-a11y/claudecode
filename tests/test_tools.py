import asyncio
import json

import pytest

from openclaw_crm.server import build_server


def _call(server, name, args):
    result = asyncio.run(server.call_tool(name, args))
    content = getattr(result, "content", result)
    if isinstance(content, tuple):
        content = content[0]
    return json.loads(content[0].text)


def test_tools_register_and_round_trip(crm):
    server = build_server(crm)
    names = {t.name for t in asyncio.run(server.list_tools())}
    assert {"crm_search", "crm_get_org", "crm_get_person", "crm_due", "crm_pipeline", "crm_upsert_org",
            "crm_upsert_person", "crm_log_touch", "crm_set_relationship", "crm_review_queue",
            "crm_import"} <= names

    org = _call(server, "crm_upsert_org", {"caller": "owner", "name": "Kestrel Partners", "kind": "pe_firm",
                                           "domains": ["kestrel.example"]})
    assert org["created"] and org["record"]["org"]["domains"] == ["kestrel.example"]
    rel = _call(server, "crm_set_relationship", {"caller": "daily-brief", "org_name": "Kestrel Partners",
                                                 "type": "sponsor", "next_step": "Send recap",
                                                 "next_step_due": "2026-12-20"})
    assert rel["record"]["relationship"]["cadence_days"] == 14
    person = _call(server, "crm_upsert_person", {"caller": "assistant", "full_name": "Ana Ruiz",
                                                 "emails": ["aruiz@kestrel.example"], "role": "partner"})
    assert person["record"]["affiliations"][0]["org"]["name"] == "Kestrel Partners"
    touch = _call(server, "crm_log_touch", {"caller": "owner", "channel": "call", "at": "2026-12-15",
                                            "emails": ["aruiz@kestrel.example"], "subject": "Catch-up call"})
    assert touch["touches"][0]["status"] == "added"
    found = _call(server, "crm_search", {"query": "kestrel"})
    assert {r["type"] for r in found["results"]} == {"org", "person"}
    view = _call(server, "crm_get_org", {"name": "Kestrel"})
    assert view["last_touch"]["subject"] == "Catch-up call"
    due = _call(server, "crm_due", {"as_of": "2027-01-15"})
    assert due["groups"][0]["orgs"][0]["name"] == "Kestrel Partners"

    preview = _call(server, "crm_import", {"caller": "owner", "format": "orgs",
                                           "csv_text": "Company,Tier\nAlder Home Care,A\n"})
    assert preview["dry_run"] and preview["actions"] == {"created": 1}
    assert not _call(server, "crm_search", {"query": "Alder"})["results"]

    undo = _call(server, "crm_undo", {"caller": "owner", "batch_id": touch["batch_id"]})
    assert undo["reversed"] >= 1
    assert _call(server, "crm_get_org", {"name": "Kestrel"})["last_touch"] is None
    batches = _call(server, "crm_undo", {"caller": "owner"})
    assert batches["batches"][0]["tool"] == "undo"


def test_tool_errors_reach_the_agent(crm):
    server = build_server(crm)
    with pytest.raises(Exception) as exc:
        asyncio.run(server.call_tool("crm_set_relationship", {"caller": "brief", "org_name": "Nope", "type": "client"}))
    assert "no org matches" in str(exc.value)
    with pytest.raises(Exception) as exc:
        asyncio.run(server.call_tool("crm_upsert_org", {"caller": " ", "name": "X"}))
    assert "caller is required" in str(exc.value)


def test_review_queue_tool(crm):
    server = build_server(crm)
    _call(server, "crm_upsert_person", {"caller": "assistant", "full_name": "Jordan Lee",
                                        "emails": ["jordan@oldfirm.example"]})
    _call(server, "crm_upsert_person", {"caller": "assistant", "full_name": "Jordan Lee",
                                        "emails": ["jlee@newfirm.example"]})
    items = _call(server, "crm_review_queue", {"action": "list"})
    assert items["open"] == 1
    rid = items["items"][0]["review_id"]
    res = _call(server, "crm_review_queue", {"action": "resolve", "review_id": rid, "resolution": "same",
                                             "caller": "owner"})
    assert res["merge_id"]
    hist = _call(server, "crm_review_queue", {"action": "history"})
    assert hist["merges"][0]["reason"] == "review:same_name_different_domain"
    _call(server, "crm_undo", {"caller": "owner", "merge_id": res["merge_id"]})
    assert _call(server, "crm_get_person", {"email": "jlee@newfirm.example"})["person"]["id"] != \
        _call(server, "crm_get_person", {"email": "jordan@oldfirm.example"})["person"]["id"]
    assert _call(server, "crm_review_queue", {"action": "list"})["open"] == 1, "undoing the merge reopens the item"
    assert _call(server, "crm_review_queue", {"action": "history"})["merges"][0]["undone_at"]
