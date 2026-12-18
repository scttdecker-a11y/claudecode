"""Who may use which tools and see which data zones.

Orgs, people, touches and opportunities carry a zone: 'yours' (the owner's own relationships),
'client' (material that belongs to one client, named in zone_org_id) or 'public'. Callers are
listed in a registry in crm.toml:

    [crm.callers.prospect-tracker]
    tools = ["crm_search", "crm_get_org", "crm_set_relationship"]   # or ["*"]
    zones = ["yours", "public"]

    [crm.callers.diligence-agent]
    tools = ["*"]
    zones = ["yours", "public", "client"]
    clients = ["Example Capital"]          # org names or ids; ["*"] for every client

The owner (a human caller) and the sync jobs see everything. A caller missing from the registry
gets every tool and the 'yours' and 'public' zones, unless require_registration is set, in which
case it gets nothing. Client-zone records are only ever returned to callers registered for that
client.

The caller is the name a tool call states. Run ``crm serve --caller NAME`` to pin a server
process to one caller, so its tools cannot claim another name.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .db import PermissionDenied

ZONES = ("yours", "client", "public")
ZONE_TABLES = {"crm_orgs", "crm_people", "crm_touches", "crm_opportunities"}
SYSTEM_PREFIXES = ("sync",)
DEFAULT_ZONES = frozenset({"yours", "public"})


def caller_head(caller: str | None) -> str:
    return (caller or "").strip().lower().split(":")[0].split(" ")[0]


@dataclass
class Access:
    caller: str
    unrestricted: bool = False
    tools: frozenset | None = None          # None: every tool
    zones: frozenset = DEFAULT_ZONES
    clients: frozenset | None = field(default_factory=frozenset)  # client org ids; None: every client
    registered: bool = False

    def sees(self, zone: str | None, zone_org_id: int | None = None) -> bool:
        if self.unrestricted:
            return True
        zone = zone or "yours"
        if zone not in self.zones:
            return False
        if zone == "client":
            return self.clients is None or (zone_org_id is not None and int(zone_org_id) in self.clients)
        return True

    def sees_row(self, row) -> bool:
        keys = row.keys() if hasattr(row, "keys") else ()
        if "zone" not in keys:
            return True
        return self.sees(row["zone"], row["zone_org_id"] if "zone_org_id" in keys else None)

    def may_use(self, tool: str) -> bool:
        return self.unrestricted or self.tools is None or tool in self.tools

    def check_tool(self, tool: str) -> None:
        if not self.may_use(tool):
            raise PermissionDenied(f"caller {self.caller!r} is not registered for {tool}")

    def check_row(self, table: str, row: dict | None) -> None:
        if row is None or table not in ZONE_TABLES or self.unrestricted:
            return
        if not self.sees(row.get("zone"), row.get("zone_org_id")):
            raise PermissionDenied(
                f"{table} {row.get('id', '')} is in a data zone caller {self.caller!r} is not registered for".replace(
                    "  ", " "))

    def describe(self) -> dict:
        return {"caller": self.caller, "unrestricted": self.unrestricted, "registered": self.registered,
                "tools": "all" if self.tools is None else sorted(self.tools),
                "zones": sorted(self.zones),
                "clients": "all" if self.clients is None else sorted(self.clients)}


UNRESTRICTED = Access(caller="system", unrestricted=True)


def is_system(caller: str | None) -> bool:
    return caller_head(caller) in SYSTEM_PREFIXES


def _registry_entry(config, caller: str) -> dict | None:
    registry = {str(k).strip().lower(): v for k, v in (getattr(config, "callers", None) or {}).items()}
    name = (caller or "").strip().lower()
    return registry.get(name) or registry.get(caller_head(caller))


def build_access(config, caller: str | None, resolve_org=None) -> Access:
    """The access a caller has. resolve_org(name_or_id) -> org id, for client names in the registry."""
    caller = (caller or "").strip() or "anonymous"
    if config.is_human(caller) or is_system(caller):
        return Access(caller=caller, unrestricted=True, registered=True)
    entry = _registry_entry(config, caller)
    if entry is None:
        if getattr(config, "require_registration", False):
            return Access(caller=caller, tools=frozenset(), zones=frozenset(), registered=False)
        return Access(caller=caller)
    tools = entry.get("tools", ["*"])
    tools = None if tools in ("*", ["*"]) or "*" in tools else frozenset(tools)
    zones = frozenset(z for z in entry.get("zones", DEFAULT_ZONES) if z in ZONES)
    raw_clients = entry.get("clients", [])
    if raw_clients in ("*", ["*"]):
        clients = None
    else:
        ids = set()
        for c in raw_clients or []:
            if isinstance(c, int) or str(c).isdigit():
                ids.add(int(c))
            elif resolve_org is not None:
                oid = resolve_org(str(c))
                if oid is not None:
                    ids.add(int(oid))
        clients = frozenset(ids)
    return Access(caller=caller, tools=tools, zones=zones, clients=clients, registered=True)


def redact(obj, access: Access | None):
    """Drop every nested record (a dict with a zone) the caller may not see.

    Lists lose the hidden items; a hidden dict held under a key becomes None. Records in the
    'yours' zone are emitted without zone keys, so only 'client' and 'public' records show them.
    """
    if access is None or access.unrestricted:
        return obj

    def visible(d: dict) -> bool:
        return "zone" not in d or access.sees(d.get("zone"), d.get("zone_org_id"))

    def walk(x):
        if isinstance(x, list):
            return [walk(i) for i in x if not (isinstance(i, dict) and not visible(i))]
        if isinstance(x, dict):
            return {k: (None if isinstance(v, dict) and not visible(v) else walk(v)) for k, v in x.items()}
        return x

    return walk(obj)
