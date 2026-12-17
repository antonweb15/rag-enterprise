# Откат базы данных

База — self-hosted Postgres 17 + pgvector, контейнер `postgres-pgvector` на VPS,
данные в docker-томе `rag_pgdata`. Все команды выполняются на сервере из `/opt/rag`.

## 1. Какие копии есть

| Где | Что это | Когда создаётся | Сколько хранится |
|---|---|---|---|
| `backups/daily/daily-*.sql.gz` | ночной дамп (только данные + схема, `--clean --if-exists`) | cron, 03:15 UTC | 2 последних (`DAILY_KEEP`) |
| `backups/deploy/pre-<tag>.sql.gz` | дамп перед каждым деплоем | `scripts/deploy.sh` | 2 последних (`KEEP_DUMPS`) |
| `s3://<S3_DEFAULT_BUCKET>/db-backups/daily-*.sql.gz` | копия ночного дампа в Cloudflare R2 | после ночного дампа | 2 последних (`R2_KEEP`) |
| `.deploy/last_dump` | путь к дампу, снятому последним деплоем | `scripts/deploy.sh` | — |

Удаление везде по количеству, а не по возрасту: если сервер простоял несколько дней,
старые копии не исчезнут.

## 2. Выбрать копию

```bash
cd /opt/rag
ls -lt backups/daily backups/deploy
cat .deploy/last_dump
```

Если локальных копий нет — скачать из R2:

```bash
set -a; . ./.env; set +a
docker run --rm -v /opt/rag/backups/daily:/data \
  -e AWS_ACCESS_KEY_ID="$S3_ACCESS_KEY_ID" -e AWS_SECRET_ACCESS_KEY="$S3_SECRET_ACCESS_KEY" \
  -e AWS_DEFAULT_REGION="$S3_REGION_NAME" amazon/aws-cli:2.17.0 \
  --endpoint-url "$S3_ENDPOINT_URL" s3 cp --recursive \
  "s3://$S3_DEFAULT_BUCKET/db-backups/" /data/ --exclude '*' --include 'daily-*.sql.gz'
```

Проверить целостность перед восстановлением: `gzip -t backups/daily/<файл>.sql.gz`.

## 3. Откат (основной путь)

Восстановление ПЕРЕЗАПИСЫВАЕТ текущие данные: всё, что записано после выбранного дампа,
будет потеряно. Поэтому сначала снимается страховочный дамп текущего состояния.

```bash
cd /opt/rag
docker compose -f docker-compose.prod.yml stop ingestion-worker admin-api widget-api telegram-bot

source scripts/_deploy_lib.sh
db_dump "before-restore-$(date -u +%Y%m%dT%H%M%SZ)"   # страховка, попадёт в backups/deploy
db_restore backups/daily/<выбранный-файл>.sql.gz      # дамп с --clean --if-exists, применяется поверх

CLOUD_IMAGE=$(cat .deploy/current) docker compose -f docker-compose.prod.yml up -d
```

`db_restore` работает внутри контейнера базы (наружу порт не опубликован) и падает
на первой же ошибке (`ON_ERROR_STOP=1`).

## 4. Проверка после отката

```bash
cd /opt/rag
CLOUD_IMAGE=$(cat .deploy/current) docker compose -f docker-compose.prod.yml ps   # все healthy
docker compose -f docker-compose.prod.yml exec -T postgres-pgvector \
  psql -U postgres -d postgres -c "SELECT count(*) FROM documents" \
  -c "SELECT count(*) FROM child_chunks WHERE embedding IS NOT NULL" \
  -c "SELECT count(*) FROM pg_indexes WHERE schemaname='public' AND indexdef ILIKE '%USING hnsw%'" \
  -c "SELECT tgname FROM pg_trigger WHERE tgname='trg_documents_status_notify'"
curl -s -o /dev/null -w '%{http_code}\n' https://test-admin.confessa.by/
```

Затем вручную: вход в админку, живой статус документа (SSE), загрузка файла,
ответ Playground с источниками.

## 5. Откат вместе с деплоем

Если нужно вернуть и образ, и базу к состоянию до последнего деплоя:

```bash
./scripts/rollback.sh --with-db
```

Скрипт восстановит дамп из `.deploy/last_dump` (спросит подтверждение) и поднимет
предыдущий образ. Подробности — `docs/ops/ROLLBACK_DEPLOY.md`.

## 6. Если база не поднимается вообще

1. Логи: `docker compose -f docker-compose.prod.yml logs --tail=200 postgres-pgvector`.
2. Том с данными цел? `docker volume inspect rag_pgdata`. Том НЕ удалять —
   пересоздание контейнера данные не трогает.
3. Крайний случай (повреждённый том): остановить стек, `docker volume rm rag_pgdata`,
   затем пройти фазу 0 из `docs/ops/SUPABASE_TO_LOCAL_PG.md`
   (`./scripts/migrate_from_supabase.sh prepare` создаст схему, роли и RLS)
   и восстановить дамп по разделу 3.

## 7. Чего делать нельзя

- Восстанавливать дамп при работающем `ingestion-worker` — он пишет в те же таблицы.
- Удалять `rag_pgdata`, пока не проверена целостность хотя бы одной копии (`gzip -t`).
- Откатываться на копию, не сняв страховочный дамп текущего состояния.
