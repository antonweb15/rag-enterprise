# Runbook: Confessa production stack (SaaS-cloud)

Public document: no IPs, passwords or keys. Hosts and credentials live in the private `ops/private/OPS-PRIVATE.md`,
the step-by-step rollback with real commands in `ops/private/ROLLBACK.md` (both in `.gitignore`).

## 1. Environment
- VPS, project in `/opt/rag`, stack `docker-compose.prod.yml`. Secrets only in the server-side `/opt/rag/.env`.
- Services: `migrate` (Alembic, one-shot), `widget-api`, `admin-api`, `ingestion-worker`, `caddy` (single entry point, on-demand TLS).
- Volumes: `pgdata` (database), `backups`, `hfcache` (model cache), `caddy_data`, `caddy_config`.
- DB — self-hosted `postgres-pgvector` (PostgreSQL 17 + pgvector) in the same compose stack, volume `pgdata`,
  internal network only. Files — Cloudflare R2, tracing — Langfuse, email — Brevo (SMTP).
- Tenant `<slug>` addresses: widget `https://<slug>.<domain>`, admin `https://<slug>-admin.<domain>`,
  health — `/healthz` on both. Snippet: `<script src="https://<slug>.<domain>/widget/v1.js" async></script>`.
- Chat page modes: `disabled` / `public` / `private` (magic-link login via Brevo).
- Vendor backoffice — loopback + SSH tunnel only, not part of the prod compose.

## 2. Deploy
Automatic: push to main → CI → workflow `Deploy Cloud` (`.github/workflows/deploy-cloud.yml`):
1. builds the image and pushes it to GHCR tagged `cloud-<sha>` (immutable) and `cloud-latest`;
2. copies `docker-compose.prod.yml`, `Caddyfile`, `apps/landing`, `scripts/deploy.sh`, `scripts/rollback.sh`, `scripts/_deploy_lib.sh` to the VPS;
3. waits for VPS SSH with retries (scp/ssh have timeouts), then runs `./scripts/deploy.sh ghcr.io/<owner>/<repo>:cloud-<sha>` on the VPS.

`scripts/deploy.sh <image>`:
1. refuses to deploy `latest` / `cloud-latest`;
2. disk guard: if free space < `MIN_FREE_GB` (default 5) it prunes unused docker images/build cache; still low → abort, nothing changed;
3. `docker compose pull` **before** touching containers; pull failure → abort, nothing changed;
4. dumps the DB to `backups/deploy/pre-cloud-<sha>.sql.gz` (last `KEEP_DUMPS` kept — for the default see
   `KEEP_DUMPS` in `scripts/_deploy_lib.sh`, do not hardcode the number here);
5. remembers the current image in `.deploy/previous`;
6. `docker compose up -d`, recreates `caddy`;
7. waits up to 120 s (`HEALTH_TIMEOUT`) for all services to be `running` and `healthy`;
8. on success writes the image to `.deploy/current` and prunes all unused images/build cache (only the running image stays on disk); on failure **rolls back automatically** to the previous image.

Every action is logged to `/opt/rag/.deploy/history.log`.

Manual deploy of a specific commit (on the VPS):
```
cd /opt/rag && ./scripts/deploy.sh ghcr.io/<owner>/<repo>:cloud-<sha>
```
`CLOUD_IMAGE` is required: without it the prod `docker compose` fails (there is no floating default).

## 3. Post-deploy checks
- [ ] `docker compose -f docker-compose.prod.yml ps` — all `running`/`healthy`, `migrate` exited with 0.
- [ ] `curl -fsS https://<slug>.<domain>/healthz` and `https://<slug>-admin.<domain>/healthz` → 200.
- [ ] Login to the test tenant admin works.
- [ ] The widget answers a test question (with sources).
- [ ] `docker compose -f docker-compose.prod.yml logs --tail=100 ingestion-worker` — no errors.
- [ ] `tail .deploy/history.log` — last entry is `deploy OK`.

## 4. Rollback
One command on the VPS:
```
cd /opt/rag && ./scripts/rollback.sh
```
- no arguments — back to the image in `.deploy/previous`;
- `--to ghcr.io/<owner>/<repo>:cloud-<sha>` — to a specific image (tags in `.deploy/history.log`);
- `--with-db` — also restore the DB from the dump taken before the failed deploy
  (a safety dump `before-rollback-*` is taken first). **Data written after the deploy is lost**, so
  the script asks for confirmation. Only needed if a new migration broke data/schema for the old code.

Detailed step-by-step guide — `ops/private/ROLLBACK.md`.

### Migration rule (so rollback needs no DB restore)
Expand → contract only: first add (nullable columns/tables, with defaults) while the code works with
both old and new schema; remove the old parts in a separate later release. Then the previous image runs
on the new schema and `rollback.sh` without `--with-db` is enough.

## 5. Common failures
| Symptom | What to check |
|---|---|
| No TLS on a new subdomain | `caddy` logs; whether the ask endpoint allows the host; DNS wildcard points to the VPS. |
| `migrate` failed | `docker compose logs migrate`; DSN in `.env`; after fixing — rerun `deploy.sh`. If the schema is partially changed — `rollback.sh --with-db`. |
| Magic-link emails not delivered | Brevo SMTP settings in `.env`/tenant channel, Brevo limits and logs, `widget-api` logs. |
| Service `unhealthy` | `docker compose logs <service>`; `deploy.sh` rolls back itself, otherwise `rollback.sh`. |
| `pull` fails | `docker login ghcr.io` (GHCR token), whether tag `cloud-<sha>` exists. Nothing was changed on the server. |
| `deploy ABORTED ... low disk` | `df -h /`; `docker system df`; free space manually, rerun. |
| Document stuck in `pending`/`processing` | `ingestion-worker` logs (import errors are surfaced at start); the admin file manager marks stalled steps; the worker claims admin-created `PENDING` rows. |
| Admin shows old UI after deploy | `index.html` is served `no-cache`, assets are hashed/immutable — hard-reload once. |

## 6. Backups
- Pre-deploy dumps: `/opt/rag/backups/deploy/*.sql.gz` — created by `deploy.sh`; retention = `KEEP_DUMPS`
  (default in `scripts/_deploy_lib.sh`; daily dumps use `DAILY_KEEP` in `scripts/db_backup.sh`).
- Scheduled application backups: volume `backups` (`/app/backups` in containers).
- Manual restore: `./scripts/rollback.sh --with-db` (for the current deploy) or
  `gunzip -c <dump>.sql.gz | psql "<POSTGRES_DSN without +psycopg>"`.
- **WARNING: there is no managed point-in-time recovery any more.** Since the move off Supabase the ONLY
  backups are the ones we make ourselves: `scripts/deploy.sh` pre-deploy dumps and `scripts/db_backup.sh`
  (local + Cloudflare R2 copy). If `db_backup.sh` silently stops running, the data is unprotected —
  `scripts/db_health_check.sh` therefore alerts on the age of the last successful dump.

## 7. Monitoring the self-hosted DB
Managed Supabase watched disk/memory/backups for us; now two cron jobs on the VPS do it:
```cron
15 3 * * *    cd /opt/rag && ./scripts/db_backup.sh      >> backups/daily/cron.log 2>&1
*/15 * * * *  cd /opt/rag && ./scripts/db_health_check.sh >> .deploy/db_health.log 2>&1
```
`db_health_check.sh` alerts by email (same SMTP relay, `DEPLOY_NOTIFY_TO`) on: `pgdata` disk usage
> `DISK_PCT_MAX` (80%), available RAM < `RAM_FREE_PCT_MIN` (10%), database size > `DB_SIZE_GB_MAX`
(20 GB), newest daily dump older than `BACKUP_AGE_H_MAX` (30 h), or Postgres not answering.
At most one email per `ALERT_COOLDOWN_H` (6 h) — stamp `.deploy/db_health.alerted`, cleared on
recovery. Exit code 1 = at least one problem found.

## 8. Deploy prerequisites on the VPS
The `Sync disk-mounted infra files` step untars the repo files straight into `/opt/rag`, so the
whole tree must belong to `VPS_USER`. If someone edits a file there under `sudo`, the next deploy
fails in ~10 s ("permission denied") and never reaches `up -d` — prod simply keeps the old image.
The workflow now repairs this automatically (`mkdir -p` + `sudo -n chown`); if passwordless sudo
is unavailable, run once on the server:
```bash
sudo chown -R "$USER":"$USER" /opt/rag
```
Deploy notifications need `DEPLOY_NOTIFY_TO` (plus `SMTP_HOST`/`SMTP_USER`/`SMTP_PASSWORD`/
`SMTP_FROM`) in the repository secrets; the `notify` job fails loudly when any of them is missing.
