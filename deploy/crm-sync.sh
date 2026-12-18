#!/bin/sh
# Run one CRM sync job and append its JSON result to a log. Used by the launchd agents.
# Usage: crm-sync.sh <job>     (mail | calendar | drafts | fireflies | messages | quickbooks | openclaw)
set -eu
CRM_HOME="${CRM_HOME:-$HOME/openclaw-crm}"
cd "$CRM_HOME"
mkdir -p logs
"$CRM_HOME/.venv/bin/crm" sync "$1" >> "logs/sync-$1.log" 2>&1
