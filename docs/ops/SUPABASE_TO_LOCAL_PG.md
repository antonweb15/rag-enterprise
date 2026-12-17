# Supabase → self-hosted Postgres 17 + pgvector (same VPS)

Why: ~700 ms per query to Supabase vs ~1–5 ms locally. Schema/roles/RLS/grants/NOTIFY trigger
are created by alembic (0001/0006/0008); only data is transferred (embeddings included).

All commands on the VPS in `/opt/rag`. `scripts/migrate_from_supabase.sh` automates each phase.

## Phase 0 — prepare (no downtime)
1. Add to `.env`: `POSTGRES_PASSWORD=<admin>`, `POSTGRES_APP_PASSWORD=<app_user>`
   (optional tuning: `PG_SHARED_BUFFERS`, `PG_EFFECTIVE_CACHE_SIZE`, `PG_WORK_MEM`,
   `PG_MAINTENANCE_WORK_MEM`, `PG_MAX_CONNECTIONS`).
2. Pull the new `docker-compose.prod.yml` and `scripts/`.
3. `CLOUD_IMAGE=ghcr.io/antonweb15/rag-enterprise:cloud-<sha> ./scripts/migrate_from_supabase.sh prepare`
   — starts `postgres-pgvector`, runs alembic against it, sets the `app_user` password, RLS smoke test
   (app_user sees 0 rows without GUC / with a foreign tenant).

## Phase 1 — snapshot (no downtime)
`export SUPABASE_URL=postgresql://postgres:PASS@db.pqubqlvobojsbajncmwp.supabase.co:5432/postgres`
`./scripts/migrate_from_supabase.sh snapshot` — prints DB size, data-only dump
(`--disable-triggers --schema=public`, excluding `alembic_version`) into `backups/`, TRUNCATE + restore
locally, then `verify`: row counts per table match, non-null embeddings, HNSW indexes,
`trg_documents_status_notify`, RLS smoke. Re-runnable.

## Phase 2 — cutover (downtime ~1–5 min)
`./scripts/migrate_from_supabase.sh cutover` — stops `ingestion-worker`, final snapshot+verify,
backs up `.env` to `.env.bak-*`, rewrites:
```
POSTGRES_DSN=postgresql+psycopg://postgres:PGPASS@postgres-pgvector:5432/postgres
POSTGRES_APP_DSN=postgresql+psycopg://app_user:APP_PASS@postgres-pgvector:5432/postgres
```
then `compose up -d` (worker included) and waits for healthy.
Manual checks: admin login (test-admin.confessa.by), live document status (SSE/NOTIFY),
upload txt/pdf → indexed, Playground answers with sources.

Rollback: `cp .env.bak-<ts> .env && docker compose -f docker-compose.prod.yml up -d`
(Supabase is untouched; data written after cutover stays only locally).

## Phase 3 — backups and Supabase decommission
- Cron: `15 3 * * * cd /opt/rag && ./scripts/db_backup.sh >> backups/daily/cron.log 2>&1`
  (keeps 2 newest dumps in `backups/daily` + 2 newest in R2 `db-backups/`, count-based pruning). Deploy dumps (`scripts/deploy.sh`) now also run
  inside the `postgres-pgvector` container.
- Keep Supabase 7–14 days as fallback, take a full `pg_dump` archive, then pause/delete the project.
- Watch `free -h`: Postgres (~1–1.5 GB) + worker (4 GiB limit) + APIs + Caddy.
