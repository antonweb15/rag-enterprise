# Shared helpers for scripts/deploy.sh and scripts/rollback.sh (sourced, not executed).
COMPOSE_FILE="${COMPOSE_FILE:-docker-compose.prod.yml}"
STATE_DIR="${STATE_DIR:-.deploy}"
DUMP_DIR="${DUMP_DIR:-backups/deploy}"
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-120}"
PG_IMAGE="${PG_IMAGE:-postgres:17-alpine}"

log() {
  mkdir -p "$STATE_DIR"
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $*" | tee -a "$STATE_DIR/history.log"
}

die() { echo "ERROR: $*" >&2; exit 2; }

tag_of() { echo "${1##*:}"; }

compose() { docker compose -f "$COMPOSE_FILE" "$@"; }

compose_up() {
  export CLOUD_IMAGE="$1"
  compose pull && compose up -d \
    && compose up -d --force-recreate caddy
}

# Waits until every service with a healthcheck is healthy and nothing is exited/restarting.
wait_healthy() {
  local deadline=$((SECONDS + HEALTH_TIMEOUT)) bad
  while (( SECONDS < deadline )); do
    bad="$(compose ps -a --format '{{.Service}} {{.State}} {{.Health}}' \
      | awk '$1!="migrate" && ($2!="running" || ($3!="" && $3!="healthy"))')"
    if [[ -z "$bad" ]]; then return 0; fi
    sleep 5
  done
  echo "unhealthy services:" >&2
  echo "$bad" >&2
  return 1
}

# Reads POSTGRES_DSN from .env and converts it to a libpq URL (drops +psycopg).
pg_url() {
  local dsn
  dsn="$(grep -E '^POSTGRES_DSN=' .env | tail -1 | cut -d= -f2- | tr -d '"'"'")"
  [[ -n "$dsn" ]] || die "POSTGRES_DSN is not set in .env"
  echo "${dsn/+psycopg/}"
}

db_dump() {
  local name="$1" file
  mkdir -p "$DUMP_DIR"
  file="$DUMP_DIR/$name.sql.gz"
  log "db dump -> $file"
  docker run --rm --network host -e PGURL="$(pg_url)" "$PG_IMAGE" \
    sh -c 'pg_dump --no-owner --no-privileges --clean --if-exists "$PGURL"' | gzip > "$file"
  # keep the 10 most recent deploy dumps
  ls -1t "$DUMP_DIR"/*.sql.gz 2>/dev/null | tail -n +11 | xargs -r rm -f
}

db_restore() {
  local file="$1"
  [[ -f "$file" ]] || die "dump not found: $file"
  log "db restore <- $file"
  gunzip -c "$file" | docker run --rm -i --network host -e PGURL="$(pg_url)" "$PG_IMAGE" \
    sh -c 'psql -v ON_ERROR_STOP=1 -q "$PGURL"'
}
