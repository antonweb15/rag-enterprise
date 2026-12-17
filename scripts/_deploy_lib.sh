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

# Standalone runs (cron backup) have no CLOUD_IMAGE: reuse the image of the running stack.
current_image() {
  docker ps --filter label=com.docker.compose.service=admin-api --format '{{.Image}}' | head -1
}

MIN_FREE_GB="${MIN_FREE_GB:-5}"
KEEP_DUMPS="${KEEP_DUMPS:-2}"

free_gb() { df -Pk / | awk 'NR==2 {print int($4/1024/1024)}'; }

# Frees docker space before pulling; fails if still below MIN_FREE_GB.
ensure_disk_space() {
  local free
  free="$(free_gb)"
  if (( free < MIN_FREE_GB )); then
    log "low disk: ${free}GB free, pruning docker"
    docker image prune -af >/dev/null || true
    docker builder prune -af >/dev/null || true
    free="$(free_gb)"
  fi
  (( free >= MIN_FREE_GB )) || { log "not enough disk space: ${free}GB < ${MIN_FREE_GB}GB"; return 1; }
}

compose_pull() {
  export CLOUD_IMAGE="$1"
  compose pull
}

compose_up() {
  export CLOUD_IMAGE="$1"
  compose up -d \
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

# Runs a shell snippet (with $PGURL set) next to the database. The self-hosted DB
# (host postgres-pgvector) is reachable only on the compose network, so exec inside its
# container; an external DSN (e.g. Supabase) is reached via a throwaway client container.
pg_run() {
  local url
  url="$(pg_url)"
  if [[ "$url" == *"@postgres-pgvector:"* || "$url" == *"@postgres-pgvector/"* ]]; then
    compose exec -T -e PGURL="${url/@postgres-pgvector:/@127.0.0.1:}" postgres-pgvector sh -c "$1"
  else
    docker run --rm -i --network host -e PGURL="$url" "$PG_IMAGE" sh -c "$1"
  fi
}

db_dump() {
  local name="$1" file
  mkdir -p "$DUMP_DIR"
  file="$DUMP_DIR/$name.sql.gz"
  log "db dump -> $file"
  # never keep a failed/partial dump: it would occupy a retention slot of a good one
  pg_run 'pg_dump --no-owner --no-privileges --clean --if-exists "$PGURL"' | gzip > "$file" \
    || { rm -f "$file"; die "db dump failed"; }
  # keep the KEEP_DUMPS most recent deploy dumps
  ls -1t "$DUMP_DIR"/*.sql.gz 2>/dev/null | tail -n +$((KEEP_DUMPS + 1)) | xargs -r rm -f
}

db_restore() {
  local file="$1"
  [[ -f "$file" ]] || die "dump not found: $file"
  log "db restore <- $file"
  gunzip -c "$file" | pg_run 'psql -v ON_ERROR_STOP=1 -q "$PGURL"'
}
