# Deploy rollback

A deploy is an immutable image `ghcr.io/<owner>/rag-enterprise:cloud-<sha>`.
Rolling back = running the previous image. The database is NOT touched (see `docs/ops/ROLLBACK_DB.md`).
All commands run on the VPS from `/opt/rag`.

## 1. Where the state lives

| File | Contents |
|---|---|
| `.deploy/current` | the image running right now |
| `.deploy/previous` | the default rollback target |
| `.deploy/history.log` | timestamped log of every deploy/rollback |
| `.deploy/last_dump` | DB dump taken before the last deploy |

`current`/`previous` are rewritten only on a SUCCESSFUL deploy, so a failed deploy never
overwrites the rollback target.

## 2. Automatic rollback

`scripts/deploy.sh` rolls back on its own when services do not become healthy within
`HEALTH_TIMEOUT` (120 s) after `compose up`. In the log it looks like `deploy FAILED ...` →
`auto-rollback OK <image>`. If it says `auto-rollback FAILED`, go manual.

## 3. Manual rollback

```bash
cd /opt/rag
tail -20 .deploy/history.log            # decide where to roll back to
cat .deploy/current .deploy/previous

./scripts/rollback.sh                   # to .deploy/previous
./scripts/rollback.sh --to ghcr.io/antonweb15/rag-enterprise:cloud-<sha>   # to a specific image
./scripts/rollback.sh --with-db         # together with a DB restore (data written after the deploy is lost)
```

The script pulls the image, brings the stack up, waits for healthy, updates `current`/`previous`.
If the new run does not become healthy it exits 1 and logs `rollback FAILED`.

`--with-db` additionally restores `.deploy/last_dump`: a safety dump is taken first, then an
explicit confirmation (`yes`) is requested. Use it only if the new version corrupted data or
applied a migration incompatible with the old code.

## 4. Verification after a rollback

```bash
cd /opt/rag
CLOUD_IMAGE=$(cat .deploy/current) docker compose -f docker-compose.prod.yml ps
tail -5 .deploy/history.log
curl -s -o /dev/null -w '%{http_code}\n' https://test-admin.confessa.by/
```

All services `running`, those with a healthcheck `healthy`. `migrate` has exited — that is normal.
Then check manually: admin login, live document status, file upload, a Playground answer with sources.

Note: `docker compose ps` without `CLOUD_IMAGE` fails — the deploy script exports that variable.

## 5. DB migrations vs code rollback

`migrate` runs alembic on every stack start. Rolling the image back does NOT roll migrations back.
If the new version added a migration incompatible with the old code:

- usually the old code tolerates "extra" columns/tables — a plain rollback is enough;
- if not — `./scripts/rollback.sh --with-db` (restores both schema and data to the pre-deploy
  state), or run `alembic downgrade` manually inside the application container.

## 6. If the rollback did not help

1. Logs: `docker compose -f docker-compose.prod.yml logs --tail=200 admin-api widget-api migrate`.
2. Image cannot be pulled (GHCR down / tag deleted) — pick another `cloud-<sha>` from
   `.deploy/history.log`; locally available ones: `docker images | grep rag-enterprise`.
   Note: a successful deploy runs `docker image prune -af`, so usually only the current image
   is left on disk.
3. Low disk space (`deploy ABORTED ... low disk`): `df -h /`, `docker image prune -af`,
   `docker builder prune -af`; the threshold is `MIN_FREE_GB=5`.
4. The database did not start — that is not a deploy problem, see `docs/ops/ROLLBACK_DB.md` §6.

## 7. Host IPv6 (legacy of the Supabase era)

Docker on this host was switched to IPv6 (`/etc/docker/daemon.json`: `"ipv6": true`,
`"ip6tables": true`, `fixed-cidr-v6`) only because the managed Supabase direct DSN resolved to
IPv6 ONLY. The database is self-hosted now, so when `enable_ipv6` is dropped from
`docker-compose.prod.yml` (maintenance window — removing the key recreates the network), revert
those `daemon.json` keys as well and `systemctl restart docker`. Keep a copy of the old file:
rolling that change back means putting `daemon.json` and `enable_ipv6: true` back together.

## 8. After a rollback

- Do not redeploy the same broken `cloud-<sha>`.
- Fix it in `main`: CI must go green, otherwise the "Deploy Cloud" workflow stays `skipped`.
- The incident is already recorded in `.deploy/history.log`; add context to the issue.
