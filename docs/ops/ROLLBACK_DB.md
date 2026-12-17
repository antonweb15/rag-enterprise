# Database rollback

The database is a self-hosted Postgres 17 + pgvector, container `postgres-pgvector` on the VPS,
data in the docker volume `rag_pgdata`. All commands run on the server from `/opt/rag`.

## 1. Which copies exist

| Where | What it is | When it is created | Retention |
|---|---|---|---|
| `backups/daily/daily-*.sql.gz` | nightly dump (schema + data, `--clean --if-exists`) | cron, 03:15 UTC | last 2 (`DAILY_KEEP`) |
| `backups/deploy/pre-<tag>.sql.gz` | dump taken before every deploy | `scripts/deploy.sh` | last `KEEP_DUMPS` |
| `s3://<S3_DEFAULT_BUCKET>/db-backups/daily-*.sql.gz` | copy of the nightly dump in Cloudflare R2 | right after the nightly dump | last `R2_KEEP` |
| `.deploy/last_dump` | path to the dump taken by the last deploy | `scripts/deploy.sh` | — |

Pruning is by COUNT everywhere, not by age: if the server was idle for a few days, the old
copies do not disappear. Defaults live in `scripts/_deploy_lib.sh` / `scripts/db_backup.sh`.
Freshness of the newest dump is monitored by `scripts/db_health_check.sh` (see RUNBOOK §7).

## 2. Pick a copy

```bash
cd /opt/rag
ls -lt backups/daily backups/deploy
cat .deploy/last_dump
```

If there is no local copy, download one from R2:

```bash
set -a; . ./.env; set +a
docker run --rm -v /opt/rag/backups/daily:/data \
  -e AWS_ACCESS_KEY_ID="$S3_ACCESS_KEY_ID" -e AWS_SECRET_ACCESS_KEY="$S3_SECRET_ACCESS_KEY" \
  -e AWS_DEFAULT_REGION="$S3_REGION_NAME" amazon/aws-cli:2.17.0 \
  --endpoint-url "$S3_ENDPOINT_URL" s3 cp --recursive \
  "s3://$S3_DEFAULT_BUCKET/db-backups/" /data/ --exclude '*' --include 'daily-*.sql.gz'
```

Check integrity before restoring: `gzip -t backups/daily/<file>.sql.gz`.

## 3. Rollback (the main path)

A restore OVERWRITES the current data: everything written after the chosen dump is lost.
That is why a safety dump of the current state is taken first.

```bash
cd /opt/rag
docker compose -f docker-compose.prod.yml stop ingestion-worker admin-api widget-api telegram-bot

source scripts/_deploy_lib.sh
db_dump "before-restore-$(date -u +%Y%m%dT%H%M%SZ)"   # safety net, lands in backups/deploy
db_restore backups/daily/<chosen-file>.sql.gz         # dump is --clean --if-exists, applied on top

CLOUD_IMAGE=$(cat .deploy/current) docker compose -f docker-compose.prod.yml up -d
```

`db_restore` runs inside the database container (no port is published to the host) and aborts on
the first error (`ON_ERROR_STOP=1`).

## 4. Verification after a rollback

```bash
cd /opt/rag
CLOUD_IMAGE=$(cat .deploy/current) docker compose -f docker-compose.prod.yml ps   # all healthy
docker compose -f docker-compose.prod.yml exec -T postgres-pgvector \
  psql -U postgres -d postgres -c "SELECT count(*) FROM documents" \
  -c "SELECT count(*) FROM child_chunks WHERE embedding IS NOT NULL" \
  -c "SELECT count(*) FROM pg_indexes WHERE schemaname='public' AND indexdef ILIKE '%USING hnsw%'" \
  -c "SELECT tgname FROM pg_trigger WHERE tgname='trg_documents_status_notify'"
curl -s -o /dev/null -w '%{http_code}\n' https://test-admin.confessa.by/
```

The same checks are automated as `./scripts/migrate_from_supabase.sh verify_local` (row/embedding
counts, HNSW indexes, the status trigger and an RLS smoke test) — prefer it over typing SQL by hand.
Then check manually: admin login, live document status (SSE), file upload, a Playground answer
with sources.

## 5. Rolling back database and deploy together

To return both the image and the database to the pre-deploy state:

```bash
./scripts/rollback.sh --with-db
```

The script restores the dump from `.deploy/last_dump` (asking for confirmation) and brings the
previous image up. Details: `docs/ops/ROLLBACK_DEPLOY.md`.

## 6. If the database does not start at all

1. Logs: `docker compose -f docker-compose.prod.yml logs --tail=200 postgres-pgvector`.
2. Is the data volume intact? `docker volume inspect rag_pgdata`. Do NOT delete it — recreating
   the container does not touch the data.
3. Last resort (corrupted volume): stop the stack, `docker volume rm rag_pgdata`, then run
   phase 0 from `docs/ops/SUPABASE_TO_LOCAL_PG.md`
   (`./scripts/migrate_from_supabase.sh prepare` recreates schema, roles and RLS)
   and restore a dump as in §3.

## 7. What not to do

- Do not restore a dump while `ingestion-worker` is running — it writes to the same tables.
- Do not delete `rag_pgdata` before at least one copy has been verified with `gzip -t`.
- Do not roll back to a copy without taking a safety dump of the current state first.
