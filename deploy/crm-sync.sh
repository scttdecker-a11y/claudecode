#!/bin/sh
# Run one CRM sync job and append its JSON result to a log. Used by the launchd agents.
# Usage: crm-sync.sh <job>     (mail | calendar | drafts | fireflies | messages | quickbooks | openclaw)
set -eu
CRM_HOME="${CRM_HOME:-$HOME/openclaw-crm}"
cd "$CRM_HOME"
LOG="${CRM_SYNC_LOG:-$CRM_HOME/logs/sync-$1.log}"   # CRM_SYNC_LOG: another log file, e.g. in OpenClaw's state
mkdir -p "$(dirname "$LOG")"
echo "--- $(date '+%Y-%m-%d %H:%M:%S %z') crm sync $1" >> "$LOG"
"$CRM_HOME/.venv/bin/crm" sync "$1" >> "$LOG" 2>&1
