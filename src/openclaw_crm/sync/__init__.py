"""Sync jobs: each idempotent and keyed on the source's own IDs, so a rerun adds no rows."""

from .base import CallableProvider, JsonFileProvider, ListProvider, run
from .jobs import CalendarJob, DraftsJob, FirefliesJob, MailJob, MessagesJob, QuickBooksJob
from .openclaw import OpenClawJob

JOBS = {job.name: job for job in (MailJob(), CalendarJob(), FirefliesJob(), MessagesJob(), QuickBooksJob(),
                                  OpenClawJob(), DraftsJob())}

# Suggested schedules (launchd/cron), from the brief.
SCHEDULES = {"mail": "hourly", "calendar": "hourly", "fireflies": "daily", "messages": "daily",
             "quickbooks": "daily", "openclaw": "after each OpenClaw snapshot", "drafts": "hourly"}


def run_job(crm, name: str, *, provider=None, input_path: str | None = None, dry_run: bool = False) -> dict:
    if name not in JOBS:
        raise KeyError(f"unknown job {name!r}; jobs are {list(JOBS)}")
    return run(crm, JOBS[name], provider, input_path=input_path, dry_run=dry_run)


__all__ = ["JOBS", "SCHEDULES", "run_job", "JsonFileProvider", "ListProvider", "CallableProvider"]
