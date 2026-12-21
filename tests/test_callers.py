"""The agent callers registered in crm.example.toml may call exactly their listed tools.

The same entries go into crm.toml on the host; this checks the example and the enforcement.
"""

from pathlib import Path

import pytest

from openclaw_crm import CRM, Config
from openclaw_crm.db import PermissionDenied
from openclaw_crm.tools import build_tools

EXAMPLE = Path(__file__).resolve().parent.parent / "crm.example.toml"

READ = {"crm_search", "crm_get_org", "crm_get_person", "crm_due", "crm_pipeline", "crm_dashboard_snapshot",
        "crm_can_contact", "crm_paths", "crm_attribution"}
EXPECTED = {
    "crm-steward": (READ | {"crm_upsert_org", "crm_upsert_person", "crm_set_relationship", "crm_review_queue",
                            "crm_log_touch", "crm_set_conflict"}, {"yours", "public"}),
    "opportunity-finder": ({"crm_search", "crm_get_org", "crm_pipeline", "crm_paths", "crm_upsert_org",
                            "crm_set_relationship", "crm_set_opportunity"}, {"yours", "public"}),
    "warm-path": ({"crm_search", "crm_get_org", "crm_get_person", "crm_paths", "crm_can_contact"},
                  {"yours", "public"}),
    "relationship-upkeep": ({"crm_search", "crm_get_org", "crm_get_person", "crm_due", "crm_log_touch",
                             "crm_set_relationship", "crm_dashboard_snapshot"}, {"yours"}),
    "outreach": ({"crm_search", "crm_get_person", "crm_can_contact", "crm_log_outbound"}, {"yours", "public"}),
}
# The smallest arguments each tool needs to get past its signature; a permitted call may still fail on them.
ARGS = {"crm_set_conflict": {"kind": "other"}, "crm_import": {"format": "orgs"}}


@pytest.fixture
def agent_crm(tmp_path):
    example = Config.load(EXAMPLE)
    config = Config(db_path=tmp_path / "crm.db", human_callers=["owner"], callers=example.callers,
                    require_registration=True)
    crm = CRM(config)
    yield crm
    crm.close()


def test_the_read_tools_are_the_read_only_ones(agent_crm):
    assert {fn.__name__ for fn, read_only in build_tools(agent_crm) if read_only} == READ


def test_the_example_registers_each_agent_as_specified():
    callers = Config.load(EXAMPLE).callers
    for name, (tools, zones) in EXPECTED.items():
        assert set(callers[name]["tools"]) == tools, name
        assert set(callers[name]["zones"]) == zones, name
        assert not callers[name].get("clients"), name
        assert not {"crm_undo", "crm_import"} & set(callers[name]["tools"]), name


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_each_agent_can_call_only_its_tools(agent_crm, name):
    tools, zones = EXPECTED[name]
    access = agent_crm.access_for(name)
    assert access.registered and access.zones == zones and access.clients == frozenset()
    for fn, _ in build_tools(agent_crm):
        tool = fn.__name__
        try:
            fn(caller=name, **ARGS.get(tool, {}))
            refused = False
        except PermissionDenied as exc:
            assert "not registered for" in str(exc), (name, tool, str(exc))
            refused = True
        except Exception:  # a permitted call with no real arguments may fail for other reasons
            refused = False
        assert refused == (tool not in tools), f"{name} {'was refused' if refused else 'could call'} {tool}"
