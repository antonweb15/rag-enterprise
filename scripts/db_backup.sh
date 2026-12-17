#!/usr/bin/env bash
# Daily pg_dump of the self-hosted DB with retention. Cron (VPS):
#   15 3 * * * cd /opt/rag && ./scripts/db_backup.sh >> backups/daily/cron.log 2>&1
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=scripts/_deploy_lib.sh
source scripts/_deploy_lib.sh
DUMP_DIR="${DAILY_DUMP_DIR:-backups/daily}"
KEEP_DUMPS="${DAILY_KEEP:-14}"
db_dump "daily-$(date -u +%Y%m%dT%H%M%SZ)"
