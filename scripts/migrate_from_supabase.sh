#!/usr/bin/env bash
# Supabase -> self-hosted postgres-pgvector (pg17) migration. Run on the VPS from /opt/rag.
# Runbook: docs/ops/SUPABASE_TO_LOCAL_PG.md
#
#   SUPABASE_URL=postgresql://postgres:PASS@db.<ref>.supabase.co:5432/postgres \
#   ./scripts/migrate_from_supabase.sh <prepare|snapshot|verify|cutover>
#
# Required in .env: POSTGRES_PASSWORD, POSTGRES_APP_PASSWORD, CLOUD_IMAGE (or export it).
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=scripts/_deploy_lib.sh
source scripts/_deploy_lib.sh

env_get() { grep -E "^$1=" .env | tail -1 | cut -d= -f2- | tr -d '"'"'"; }

PGPASS="$(env_get POSTGRES_PASSWORD)"; [[ -n "$PGPASS" ]] || die "POSTGRES_PASSWORD missing in .env"
APP_PASS="$(env_get POSTGRES_APP_PASSWORD)"; [[ -n "$APP_PASS" ]] || die "POSTGRES_APP_PASSWORD missing in .env"
CLOUD_IMAGE="${CLOUD_IMAGE:-$(env_get CLOUD_IMAGE)}"
export CLOUD_IMAGE
BACKUP_ROOT="${BACKUP_ROOT:-backups}"
TABLES_SQL="SELECT tablename FROM pg_tables WHERE schemaname='public' AND tablename<>'alembic_version' ORDER BY 1"

# psql against the local DB as superuser (inside the container, no published port needed).
lpsql() { compose exec -T postgres-pgvector psql -v ON_ERROR_STOP=1 -U postgres -d postgres "$@"; }
# psql/pg_dump against Supabase via a throwaway pg17 client.
remote() { [[ -n "${SUPABASE_URL:-}" ]] || die "export SUPABASE_URL"; docker run --rm -i --network host -e U="$SUPABASE_URL" "$PG_IMAGE" sh -c "$1"; }

prepare() {
  [[ -n "$CLOUD_IMAGE" ]] || die "export CLOUD_IMAGE=ghcr.io/antonweb15/rag-enterprise:cloud-<sha>"
  log "phase0: start postgres-pgvector"
  compose up -d --wait postgres-pgvector
  log "phase0: alembic upgrade on local DB"
  local net; net="$(docker inspect -f '{{range $k,$v := .NetworkSettings.Networks}}{{$k}}{{end}}' "$(compose ps -q postgres-pgvector)")"
  docker run --rm --network "$net" -e RUN_MIGRATIONS=1 -e BACKUP_DIR=/tmp \
    -e POSTGRES_DSN="postgresql+psycopg://postgres:${PGPASS}@postgres-pgvector:5432/postgres" \
    "$CLOUD_IMAGE" true
  log "phase0: app_user password"
  # Fed through stdin, NOT `-c`: anything in argv is visible in `ps aux` on the host (and in
  # pg_stat_activity / the server log under log_statement=all), so the password would leak.
  printf "ALTER ROLE app_user WITH LOGIN NOBYPASSRLS PASSWORD '%s';\n" "${APP_PASS//\'/\'\'}" | lpsql -q
  rls_smoke
}

# app_user without GUC must see nothing (fail-closed); with a random tenant also nothing.
rls_smoke() {
  log "rls smoke (app_user)"
  local n
  n="$(compose exec -T -e PGPASSWORD="$APP_PASS" postgres-pgvector psql -h 127.0.0.1 -U app_user -d postgres -tAc \
    "SELECT count(*) FROM documents")"
  [[ "$n" == "0" ]] || die "RLS: app_user without tenant GUC sees $n documents"
  n="$(compose exec -T -e PGPASSWORD="$APP_PASS" postgres-pgvector psql -h 127.0.0.1 -U app_user -d postgres -tA \
    -c "BEGIN" -c "SET LOCAL app.current_tenant_id='00000000-0000-0000-0000-000000000000'" \
    -c "SET LOCAL app.user_access_level='999'" -c "SELECT count(*) FROM documents" -c "COMMIT" | grep -E '^[0-9]+$' | tail -1)"
  [[ "$n" == "0" ]] || die "RLS: foreign tenant sees $n documents"
  log "rls smoke OK"
}

counts() { # $1 = local|remote
  local t q=""
  for t in $(lpsql -tAc "$TABLES_SQL"); do q+="SELECT '$t', count(*) FROM public.\"$t\" UNION ALL "; done
  q="${q% UNION ALL } ORDER BY 1"
  if [[ "$1" == local ]]; then lpsql -tA -F' ' -c "$q"; else remote "psql -tA -F' ' -c \"$q\" \"\$U\""; fi
}

snapshot() {
  mkdir -p "$BACKUP_ROOT"
  local f; f="$BACKUP_ROOT/supabase-data-$(date -u +%Y%m%dT%H%M%SZ).sql.gz"
  log "phase1: remote size"; remote 'psql -tAc "SELECT pg_size_pretty(pg_database_size(current_database()))" "$U"'
  # Tables created at runtime, not by alembic (e.g. taskiq_messages from the Taskiq broker): copy their schema first.
  local extra t; extra="$(comm -23 <(remote "psql -tAc \"$TABLES_SQL\" \"\$U\"" | sort) <(lpsql -tAc "$TABLES_SQL" | sort))"
  for t in $extra; do
    log "phase1: schema of runtime table $t"
    remote "pg_dump --schema-only --no-owner --no-privileges -t 'public.\"$t\"' \"\$U\"" | lpsql -q
  done
  log "phase1: data-only dump -> $f"
  remote 'pg_dump --data-only --no-owner --no-privileges --disable-triggers --schema=public --exclude-table=public.alembic_version "$U"' | gzip > "$f"
  log "phase1: truncate local data (idempotent re-run)"
  local list; list="$(lpsql -tAc "SELECT string_agg(format('public.%I', tablename), ', ') FROM ($TABLES_SQL) t")"
  [[ -n "$list" ]] && lpsql -c "TRUNCATE $list RESTART IDENTITY CASCADE"
  log "phase1: restore"
  gunzip -c "$f" | lpsql -q
  lpsql -c "ANALYZE"
  verify
}

verify() {
  log "verify: row counts"
  diff <(counts remote) <(counts local) && log "counts match" || die "row counts differ (remote < > local)"
  verify_local
}

# The part of verify() that needs only the LOCAL DB. Split out so cutover can self-check even when
# the Supabase source is already shut down (`counts remote` would then fail for a bogus reason).
verify_local() {
  lpsql -tAc "SELECT count(*) FILTER (WHERE embedding IS NULL), count(*) FILTER (WHERE sparse_vector IS NULL), count(*) FROM child_chunks" \
    | { IFS='|' read -r ne ns tot; log "child_chunks: total=$tot null_embedding=$ne null_sparse=$ns"; }
  lpsql -tAc "SELECT count(*) FROM pg_indexes WHERE schemaname='public' AND indexdef ILIKE '%USING hnsw%'" | xargs -I{} sh -c 'echo "hnsw indexes: {}"; [ {} -gt 0 ]' || die "no HNSW indexes"
  [[ "$(lpsql -tAc "SELECT count(*) FROM pg_trigger WHERE tgname='trg_documents_status_notify' AND tgenabled<>'D'")" == "1" ]] \
    || die "trigger trg_documents_status_notify missing/disabled"
  rls_smoke
}

cutover() {
  log "phase2: stop worker"
  compose stop ingestion-worker
  snapshot
  log "phase2: rewrite .env DSNs"
  cp .env ".env.bak-$(date -u +%Y%m%dT%H%M%SZ)"
  sed -i -E '/^POSTGRES_(DSN|APP_DSN)=/d' .env
  printf 'POSTGRES_DSN=postgresql+psycopg://postgres:%s@postgres-pgvector:5432/postgres\nPOSTGRES_APP_DSN=postgresql+psycopg://app_user:%s@postgres-pgvector:5432/postgres\n' \
    "$PGPASS" "$APP_PASS" >> .env
  compose_up "$CLOUD_IMAGE"
  wait_healthy
  # Cutover is the riskiest step, so do not stop at "containers are healthy": a healthy stack on a
  # half-migrated DB looks fine until the first user query. Local-only checks on purpose (the
  # source may already be off). The die message carries the rollback command - the operator is
  # under stress at this exact moment.
  log "phase2: post-cutover smoke"
  verify_local || die "post-cutover verify FAILED - roll back: cp .env.bak-<ts> .env && ./scripts/rollback.sh"
  log "phase2: done - smoke passed; still check admin login, SSE status, upload, playground (runbook §2)"
}

case "${1:-}" in
  prepare|snapshot|verify|verify_local|cutover|rls_smoke) "$1" ;;
  *) echo "usage: $0 <prepare|snapshot|verify|verify_local|cutover|rls_smoke>" >&2; exit 2 ;;
esac
