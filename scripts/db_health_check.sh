#!/usr/bin/env bash
# Minimal self-hosted-DB monitoring: disk, RAM, DB size and BACKUP FRESHNESS, with email alerts.
# Cron (VPS):
#   */15 * * * * cd /opt/rag && ./scripts/db_health_check.sh >> .deploy/db_health.log 2>&1
#
# Why it exists: with managed Supabase the host watched disk/memory/backups for us. Self-hosted
# postgres-pgvector has no such safety net, and the single most dangerous failure is a backup that
# quietly stopped running - nobody notices until a restore is needed.
#
# Thresholds (env-overridable): DISK_PCT_MAX, RAM_FREE_PCT_MIN, DB_SIZE_GB_MAX, BACKUP_AGE_H_MAX.
# Alerts are emailed through the product SMTP relay (rag_core.notifications.email, SMTP_* in .env)
# inside the running cloud image - no second SMTP client, no extra credentials.
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=scripts/_deploy_lib.sh
source scripts/_deploy_lib.sh

DISK_PCT_MAX="${DISK_PCT_MAX:-80}"
RAM_FREE_PCT_MIN="${RAM_FREE_PCT_MIN:-10}"
DB_SIZE_GB_MAX="${DB_SIZE_GB_MAX:-20}"
BACKUP_AGE_H_MAX="${BACKUP_AGE_H_MAX:-30}"      # daily cron at 03:15 + slack for a slow dump
DAILY_DUMP_DIR="${DAILY_DUMP_DIR:-backups/daily}"
# Anti-spam: a cron that alerts every 15 min trains the operator to ignore the alert. One email per
# ALERT_COOLDOWN_H at most; the stamp is refreshed only when a mail was actually sent.
ALERT_COOLDOWN_H="${ALERT_COOLDOWN_H:-6}"
STAMP="${STAMP:-$STATE_DIR/db_health.alerted}"

env_get() { grep -E "^$1=" .env | tail -1 | cut -d= -f2- | tr -d '"'"'"; }
lpsql() { compose exec -T postgres-pgvector psql -v ON_ERROR_STOP=1 -U postgres -d postgres -tAc "$1"; }

problems=()
add() { problems+=("$1"); log "ALERT $1"; }

# 1. Disk of the pgdata volume (Docker volumes live under the docker root, usually on /).
vol="$(docker volume inspect -f '{{.Mountpoint}}' "$(basename "$PWD")_pgdata" 2>/dev/null || echo /)"
[[ -d "$vol" ]] || vol=/
disk_pct="$(df -P "$vol" | awk 'NR==2 {print $5+0}')"
(( disk_pct < DISK_PCT_MAX )) || add "disk ${disk_pct}% used on $vol (limit ${DISK_PCT_MAX}%)"

# 2. Free RAM including reclaimable cache (MemAvailable is the honest number, not "free").
read -r ram_total ram_avail < <(awk '/^MemTotal:/{t=$2} /^MemAvailable:/{a=$2} END{print t, a}' /proc/meminfo)
ram_pct=$(( ram_avail * 100 / ram_total ))
(( ram_pct > RAM_FREE_PCT_MIN )) || add "RAM available ${ram_pct}% (limit ${RAM_FREE_PCT_MIN}%)"

# 3. DB size + the fastest-growing table (child_chunks holds the embeddings).
if db_bytes="$(lpsql "SELECT pg_database_size(current_database())" 2>/dev/null)"; then
  db_gb=$(( db_bytes / 1024 / 1024 / 1024 ))
  chunks="$(lpsql "SELECT count(*) FROM child_chunks" 2>/dev/null || echo '?')"
  log "db: ${db_gb}GB, child_chunks=$chunks, disk=${disk_pct}%, ram_avail=${ram_pct}%"
  (( db_gb < DB_SIZE_GB_MAX )) || add "database ${db_gb}GB (limit ${DB_SIZE_GB_MAX}GB), child_chunks=$chunks"
else
  add "postgres-pgvector is not answering psql"
fi

# 4. Backup freshness - the whole point of this script. A silently broken db_backup.sh is worse
# than a full disk: the failure is invisible until a restore is needed and there is nothing left.
newest="$(ls -t "$DAILY_DUMP_DIR"/daily-*.sql.gz 2>/dev/null | head -1 || true)"
if [[ -z "$newest" ]]; then
  add "no daily backup found in $DAILY_DUMP_DIR (db_backup.sh never ran?)"
else
  age_h=$(( ( $(date -u +%s) - $(date -u -r "$newest" +%s) ) / 3600 ))
  log "backup: $newest, ${age_h}h old"
  (( age_h <= BACKUP_AGE_H_MAX )) || add "newest backup $newest is ${age_h}h old (limit ${BACKUP_AGE_H_MAX}h)"
fi

if ((${#problems[@]} == 0)); then
  rm -f "$STAMP"          # recovered: the next incident may alert immediately
  log "db health OK"
  exit 0
fi

if [[ -f "$STAMP" ]] && (( $(date -u +%s) - $(date -u -r "$STAMP" +%s) < ALERT_COOLDOWN_H * 3600 )); then
  log "alert suppressed (cooldown ${ALERT_COOLDOWN_H}h)"
  exit 1
fi

to="${DEPLOY_NOTIFY_TO:-$(env_get DEPLOY_NOTIFY_TO)}"
if [[ -z "$to" ]]; then log "DEPLOY_NOTIFY_TO not set, email skipped"; exit 1; fi
image="${CLOUD_IMAGE:-$(current_image)}"
if [[ -z "$image" ]]; then log "stack is down, cannot send email"; exit 1; fi

mkdir -p "$(dirname "$STAMP")"
body="$(printf '%s\n' "${problems[@]}")"
if docker run --rm --env-file .env -e ALERT_TO="$to" -e ALERT_BODY="$body" -e HOST_NAME="$(hostname)" \
  "$image" python -c '
import os
from rag_core.contracts.settings import Settings
from rag_core.notifications.email import send_email
from rag_core.notifications.templates import render_email

lines = os.environ["ALERT_BODY"].splitlines()
host = os.environ["HOST_NAME"]
send_email(
    os.environ["ALERT_TO"],
    f"[Confessa] DB health alert on {host}",
    render_email("DB health alert", [f"Host: {host}", *lines], footer="scripts/db_health_check.sh"),
    "DB health alert on %s\n\n%s" % (host, os.environ["ALERT_BODY"]),
    settings=Settings(),
)
'; then
  touch "$STAMP"
  log "alert emailed to $to"
else
  log "alert email FAILED (check SMTP_* in .env)"
fi
exit 1
