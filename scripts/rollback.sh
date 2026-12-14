#!/usr/bin/env bash
# One-command rollback on the VPS (ops/private/ROLLBACK.md, docs/ops/RUNBOOK.md).
#
#   ./scripts/rollback.sh                 # back to .deploy/previous
#   ./scripts/rollback.sh --to <image>    # back to an explicit cloud-<sha> (see .deploy/history.log)
#   ./scripts/rollback.sh --with-db       # also restore .deploy/last_dump (taken before the last deploy)
#                                         # (LOSES data written after that deploy; asks to confirm)
set -euo pipefail

cd "$(dirname "$0")/.."
# shellcheck source=scripts/_deploy_lib.sh
source scripts/_deploy_lib.sh

TARGET=""
WITH_DB=0
YES=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --to) TARGET="${2:-}"; shift 2 ;;
    --with-db) WITH_DB=1; shift ;;
    -y|--yes) YES=1; shift ;;
    *) die "unknown argument: $1" ;;
  esac
done

CURRENT="$(cat "$STATE_DIR/current" 2>/dev/null || true)"
[[ -n "$TARGET" ]] || TARGET="$(cat "$STATE_DIR/previous" 2>/dev/null || true)"
[[ -n "$TARGET" ]] || die "no previous image recorded; use --to <image> (tags in $STATE_DIR/history.log)"

echo "rollback: ${CURRENT:-unknown} -> $TARGET"

if [[ "$WITH_DB" == 1 ]]; then
  # Dump taken by the last deploy.sh run (also valid after its auto-rollback).
  DUMP="$(cat "$STATE_DIR/last_dump" 2>/dev/null || true)"
  [[ -n "$DUMP" ]] || die "no pre-deploy dump recorded in $STATE_DIR/last_dump"
  [[ -f "$DUMP" ]] || die "dump not found: $DUMP"
  if [[ "$YES" != 1 ]]; then
    read -r -p "Restore $DUMP? All data written after that deploy will be LOST. Type 'yes': " ans
    [[ "$ans" == "yes" ]] || die "aborted"
  fi
  db_dump "before-rollback-$(date -u +%Y%m%dT%H%M%S)"
  db_restore "$DUMP"
fi

log "rollback start ${CURRENT:-unknown} -> $TARGET (with_db=$WITH_DB)"
if compose_pull "$TARGET" && compose_up "$TARGET" && wait_healthy; then
  [[ -n "$CURRENT" && "$CURRENT" != "$TARGET" ]] && echo "$CURRENT" > "$STATE_DIR/previous"
  echo "$TARGET" > "$STATE_DIR/current"
  log "rollback OK $TARGET"
  exit 0
fi
log "rollback FAILED $TARGET"
exit 1
