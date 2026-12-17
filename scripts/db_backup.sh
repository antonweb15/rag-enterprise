#!/usr/bin/env bash
# Daily pg_dump of the self-hosted DB with retention + offsite copy to Cloudflare R2. Cron (VPS):
#   15 3 * * * cd /opt/rag && ./scripts/db_backup.sh >> backups/daily/cron.log 2>&1
# Retention is COUNT-based (never age-based) both locally and in R2: the newest KEEP copies
# always survive, so a server that was down for days never ends up with zero backups.
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=scripts/_deploy_lib.sh
source scripts/_deploy_lib.sh
export CLOUD_IMAGE="${CLOUD_IMAGE:-$(current_image)}"
[[ -n "$CLOUD_IMAGE" ]] || die "stack is not running (no admin-api container), cannot resolve CLOUD_IMAGE"
DUMP_DIR="${DAILY_DUMP_DIR:-backups/daily}"
KEEP_DUMPS="${DAILY_KEEP:-2}"
R2_KEEP="${R2_KEEP:-2}"
R2_PREFIX="${R2_PREFIX:-db-backups/}"
AWS_IMAGE="${AWS_IMAGE:-amazon/aws-cli:2.17.0}"

name="daily-$(date -u +%Y%m%dT%H%M%SZ)"
db_dump "$name"
file="$DUMP_DIR/$name.sql.gz"
gzip -t "$file" || die "corrupt dump: $file"

env_get() { grep -E "^$1=" .env | tail -1 | cut -d= -f2- | tr -d '"'"'"; }
endpoint="$(env_get S3_ENDPOINT_URL)"; bucket="${R2_BUCKET:-$(env_get S3_DEFAULT_BUCKET)}"
if [[ -z "$endpoint" || -z "$bucket" ]]; then log "r2: S3_* not set, offsite copy skipped"; exit 0; fi

aws() {
  docker run --rm -i -v "$PWD/$DUMP_DIR:/data:ro" \
    -e AWS_ACCESS_KEY_ID="$(env_get S3_ACCESS_KEY_ID)" -e AWS_SECRET_ACCESS_KEY="$(env_get S3_SECRET_ACCESS_KEY)" \
    -e AWS_DEFAULT_REGION="$(env_get S3_REGION_NAME)" "$AWS_IMAGE" --endpoint-url "$endpoint" "$@"
}

log "r2 upload -> s3://$bucket/$R2_PREFIX$name.sql.gz"
aws s3 cp "/data/$name.sql.gz" "s3://$bucket/$R2_PREFIX$name.sql.gz" --only-show-errors
# Keys are timestamped (lexicographic = chronological): delete only beyond the newest R2_KEEP.
mapfile -t keys < <(aws s3api list-objects-v2 --bucket "$bucket" --prefix "${R2_PREFIX}daily-" \
  --query 'Contents[].Key' --output text | tr '\t' '\n' | grep -v '^None$' | sort -r)
for key in "${keys[@]:$R2_KEEP}"; do
  log "r2 prune $key"
  aws s3 rm "s3://$bucket/$key" --only-show-errors
done
log "backup done: local keep=$KEEP_DUMPS, r2 keep=$R2_KEEP (${#keys[@]} found before prune)"
