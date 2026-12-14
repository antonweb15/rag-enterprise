#!/usr/bin/env bash
# Deploy an immutable image on the VPS with automatic rollback (docs/ops/RUNBOOK.md).
#
#   ./scripts/deploy.sh ghcr.io/<owner>/<repo>:cloud-<sha> [--no-db-dump]
#
# State lives only on the server in .deploy/: current, previous, history.log.
# On failed health checks the previous image is brought back automatically.
set -euo pipefail

cd "$(dirname "$0")/.."
# shellcheck source=scripts/_deploy_lib.sh
source scripts/_deploy_lib.sh

IMAGE="${1:-}"
DUMP=1
[[ "${2:-}" == "--no-db-dump" ]] && DUMP=0

[[ -n "$IMAGE" ]] || die "usage: deploy.sh <image:cloud-sha> [--no-db-dump]"
[[ "$IMAGE" != *:cloud-latest && "$IMAGE" != *:latest ]] || die "floating tags are forbidden, use cloud-<sha>"

mkdir -p "$STATE_DIR"
CURRENT="$(cat "$STATE_DIR/current" 2>/dev/null || true)"

if [[ "$CURRENT" == "$IMAGE" ]]; then
  log "deploy $IMAGE: already current, re-applying"
fi

# Pull first: if the image can't be fetched, running containers are left untouched (no rollback).
ensure_disk_space || { log "deploy ABORTED $IMAGE: low disk, nothing changed"; exit 1; }
if ! compose_pull "$IMAGE"; then
  log "deploy ABORTED $IMAGE: pull failed, nothing changed"
  exit 1
fi

if [[ "$DUMP" == 1 ]]; then
  db_dump "pre-$(tag_of "$IMAGE")"
  echo "$DUMP_DIR/pre-$(tag_of "$IMAGE").sql.gz" > "$STATE_DIR/last_dump"
fi

log "deploy start $IMAGE (previous: ${CURRENT:-none})"
if compose_up "$IMAGE" && wait_healthy; then
  # previous/current change only on success, so a failed deploy never overwrites the rollback target
  [[ -n "$CURRENT" && "$CURRENT" != "$IMAGE" ]] && echo "$CURRENT" > "$STATE_DIR/previous"
  echo "$IMAGE" > "$STATE_DIR/current"
  log "deploy OK $IMAGE"
  # keep only the running image: drop all unused images and build cache (40GB disk)
  docker image prune -af >/dev/null || true
  docker builder prune -af >/dev/null || true
  exit 0
fi

log "deploy FAILED $IMAGE"
if [[ -n "$CURRENT" && "$CURRENT" != "$IMAGE" ]]; then
  log "auto-rollback to $CURRENT"
  compose_pull "$CURRENT" && compose_up "$CURRENT" && wait_healthy && log "auto-rollback OK $CURRENT" \
    || log "auto-rollback FAILED $CURRENT - manual action required (ops/private/ROLLBACK.md)"
else
  log "no previous image to roll back to - manual action required"
fi
exit 1
