"""OpenClaw CRM: an agent-first system of record for organizations, people and touches."""

from .config import Config
from .service import CRM

__all__ = ["CRM", "Config"]
__version__ = "0.1.0"
