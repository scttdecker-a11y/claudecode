"""Configuration, read from environment variables and an optional TOML file.

Nothing personal is hard-coded: owner addresses, human callers and the
OpenClaw database path all come from the environment or ``crm.toml``
(which .gitignore keeps out of the repository).
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_CADENCE_DAYS = {
    "sponsor": 14,
    "client": 60,
    "relationship": 90,
    "prospect": None,  # none until tier A or B, then PROSPECT_AB_CADENCE_DAYS
    "portfolio": None,
    "vendor": None,
    "channel": None,
    # Person-level relationships (the relationship log) default to the relationship cadence.
    "ceo": 90,
    "recruiter": 90,
    "advisor": 90,
    "referral": 90,
}
PROSPECT_AB_CADENCE_DAYS = 90

# How often the communications desk may send a scheduled note, by audience (pending the owner's approval
# in the agent plan): boards and sponsors monthly, advised CEOs every two weeks, the wider network quarterly.
DEFAULT_AUDIENCE_CADENCE_DAYS = {"board": 30, "sponsor": 30, "ceo": 14, "network": 90}

DEFAULT_OFFERS = ["diligence", "retainer", "diagnostic", "packaged_offering", "deployed_agents",
                  "intelligence_subscription", "operators_bench", "affiliate"]
DEFAULT_OPPORTUNITY_SOURCES = ["inbound", "warm_intro", "sponsor_note", "thesis_match", "referral"]


def _split(value: str | None) -> list[str]:
    if not value:
        return []
    return [v.strip() for v in value.replace(";", ",").split(",") if v.strip()]


@dataclass
class Config:
    db_path: Path = Path("crm.db")
    ie_db_path: Path | None = None          # OpenClaw ie.db, for entity links and the backfill
    tz: str = "America/Los_Angeles"
    owner_emails: list[str] = field(default_factory=list)   # the owner's own addresses
    excluded_accounts: list[str] = field(default_factory=list)  # mailboxes whose mail is ignored
    human_callers: list[str] = field(default_factory=lambda: ["owner"])  # set to the owner's name in crm.toml
    extra_webmail_domains: list[str] = field(default_factory=list)
    extra_role_localparts: list[str] = field(default_factory=list)
    internal_domains: list[str] = field(default_factory=list)  # the owner's own firm; never an org to track
    ignored_domains: list[str] = field(default_factory=list)  # senders to skip, with their subdomains: no org, person or touch
    mail_max_participants: int = 12
    calendar_max_attendees: int = 25
    meeting_dedupe_minutes: int = 30
    quickbooks_skip_customers: list[str] = field(default_factory=lambda: ["Sample Customer"])
    cadence_days: dict = field(default_factory=lambda: dict(DEFAULT_CADENCE_DAYS))
    prospect_ab_cadence_days: int = PROSPECT_AB_CADENCE_DAYS
    openclaw_columns: dict = field(default_factory=dict)  # per-table column overrides for ie.db
    providers: dict = field(default_factory=dict)          # job name -> "module:function" record source
    messages_chat_db: str = "~/Library/Messages/chat.db"
    addressbook_dir: str = "~/Library/Application Support/AddressBook"
    # Outreach rules (crm_can_contact).
    comms_cap_days: int = 14                 # at most one unrequested note per person in this many days
    audience_cadence_days: dict = field(default_factory=lambda: dict(DEFAULT_AUDIENCE_CADENCE_DAYS))
    never_draft_boards_and_sponsors: bool = True   # the drafting rule; the agent plan may amend it
    never_draft_topics: list[str] = field(default_factory=lambda: ["compensation", "hiring"])
    never_draft_tag: str = "never_draft"     # a person or org tagged this is never drafted to
    # Opportunities and attribution.
    offers: list[str] = field(default_factory=lambda: list(DEFAULT_OFFERS))
    opportunity_sources: list[str] = field(default_factory=lambda: list(DEFAULT_OPPORTUNITY_SOURCES))
    attribution_window_days: int = 60        # how long after a note a meeting or opportunity counts for it
    drafts_agent: str = "drafting-task"      # the agent named on notes read from the drafting log
    # Callers: name -> {tools, zones, clients}. See access.py.
    callers: dict = field(default_factory=dict)
    require_registration: bool = False
    page_artifact: str = ""  # [page] artifact: the claude.ai page that `crm export-page` feeds
    ui: dict = field(default_factory=dict)  # [ui]: the web app's name, mark, logo, colours and heading font

    @classmethod
    def load(cls, path: str | os.PathLike | None = None) -> "Config":
        cfg = cls()
        toml_path = Path(path or os.environ.get("CRM_CONFIG", "crm.toml"))
        if toml_path.exists():
            with toml_path.open("rb") as fh:
                data = tomllib.load(fh)
            cfg._apply(data.get("crm", data))
            cfg.page_artifact = str((data.get("page") or {}).get("artifact") or "").strip()
            cfg.ui = dict(data.get("ui") or {}) if isinstance(data.get("ui") or {}, dict) else {}
        env = os.environ
        if env.get("CRM_DB_PATH"):
            cfg.db_path = Path(env["CRM_DB_PATH"])
        if env.get("CRM_IE_DB_PATH"):
            cfg.ie_db_path = Path(env["CRM_IE_DB_PATH"])
        if env.get("CRM_PAGE_ARTIFACT"):
            cfg.page_artifact = env["CRM_PAGE_ARTIFACT"].strip()
        if env.get("CRM_TZ"):
            cfg.tz = env["CRM_TZ"]
        if env.get("CRM_OWNER_EMAILS"):
            cfg.owner_emails = _split(env["CRM_OWNER_EMAILS"])
        if env.get("CRM_EXCLUDED_ACCOUNTS"):
            cfg.excluded_accounts = _split(env["CRM_EXCLUDED_ACCOUNTS"])
        if env.get("CRM_HUMAN_CALLERS"):
            cfg.human_callers = _split(env["CRM_HUMAN_CALLERS"])
        if env.get("CRM_INTERNAL_DOMAINS"):
            cfg.internal_domains = _split(env["CRM_INTERNAL_DOMAINS"])
        cfg.owner_emails = [e.lower() for e in cfg.owner_emails]
        cfg.excluded_accounts = [e.lower() for e in cfg.excluded_accounts]
        cfg.internal_domains = [d.lower() for d in cfg.internal_domains]
        cfg.ignored_domains = [d.strip().lower() for d in cfg.ignored_domains if d and d.strip()]
        return cfg

    def _apply(self, data: dict) -> None:
        for key, value in data.items():
            if key in ("cadence_days", "audience_cadence_days") and isinstance(value, dict):
                getattr(self, key).update(value)
            elif key in ("db_path", "ie_db_path") and value:
                setattr(self, key, Path(os.path.expanduser(value)))
            elif hasattr(self, key):
                setattr(self, key, value)

    def is_human(self, caller: str | None) -> bool:
        """A human caller may change records an automated caller may not (do_not_contact)."""
        if not caller:
            return False
        head = caller.strip().lower().split(":")[0].split(" ")[0]
        return head in {h.lower() for h in self.human_callers}
