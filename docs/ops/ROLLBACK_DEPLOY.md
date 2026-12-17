# Откат деплоя

Деплой — это неизменяемый образ `ghcr.io/<owner>/rag-enterprise:cloud-<sha>`.
Откат = запуск предыдущего образа. База при этом НЕ трогается (см. `docs/ops/ROLLBACK_DB.md`).
Все команды — на VPS из `/opt/rag`.

## 1. Где состояние

| Файл | Что в нём |
|---|---|
| `.deploy/current` | образ, который сейчас работает |
| `.deploy/previous` | образ, на который откатываемся по умолчанию |
| `.deploy/history.log` | журнал всех деплоев/откатов с временем |
| `.deploy/last_dump` | дамп базы, снятый перед последним деплоем |

`current`/`previous` переписываются только при УСПЕШНОМ деплое, поэтому неудачный
деплой никогда не затирает цель для отката.

## 2. Автоматический откат

`scripts/deploy.sh` сам откатывается, если после `compose up` сервисы не стали healthy
за `HEALTH_TIMEOUT` (120 с). В журнале это видно как `deploy FAILED ...` →
`auto-rollback OK <образ>`. Если там `auto-rollback FAILED` — действуем вручную.

## 3. Ручной откат

```bash
cd /opt/rag
tail -20 .deploy/history.log            # посмотреть, куда откатываться
cat .deploy/current .deploy/previous

./scripts/rollback.sh                   # на .deploy/previous
./scripts/rollback.sh --to ghcr.io/antonweb15/rag-enterprise:cloud-<sha>   # на конкретный образ
./scripts/rollback.sh --with-db         # вместе с восстановлением базы (теряются данные после деплоя)
```

Скрипт: тянет образ, поднимает стек, ждёт healthy, обновляет `current`/`previous`.
Если новый запуск не стал healthy — выходит с кодом 1 и пишет `rollback FAILED`.

`--with-db` добавляет восстановление `.deploy/last_dump`: перед этим снимается
страховочный дамп, затем запрашивается подтверждение (`yes`). Использовать только если
новая версия успела испортить данные или применила миграцию, несовместимую со старым кодом.

## 4. Проверка после отката

```bash
cd /opt/rag
CLOUD_IMAGE=$(cat .deploy/current) docker compose -f docker-compose.prod.yml ps
tail -5 .deploy/history.log
curl -s -o /dev/null -w '%{http_code}\n' https://test-admin.confessa.by/
```

Все сервисы в `running`, у кого есть healthcheck — `healthy`. `migrate` отработал и вышел,
это нормально. Затем вручную: вход в админку, живой статус документа, загрузка файла,
ответ Playground с источниками.

Важно: `docker compose ps` без `CLOUD_IMAGE` упадёт — переменную экспортирует скрипт деплоя.

## 5. Миграции базы и откат кода

`migrate` прогоняет alembic при каждом подъёме стека. Откат образа НЕ откатывает миграции.
Если новая версия добавила миграцию, несовместимую со старым кодом:

- обычно старый код переживает «лишние» колонки/таблицы — достаточно обычного отката;
- если нет — `./scripts/rollback.sh --with-db` (вернёт и схему, и данные на состояние
  до деплоя), либо вручную `alembic downgrade` внутри контейнера приложения.

## 6. Если откат не помог

1. Логи: `docker compose -f docker-compose.prod.yml logs --tail=200 admin-api widget-api migrate`.
2. Образ не тянется (GHCR недоступен / тег удалён) — взять другой `cloud-<sha>` из
   `.deploy/history.log`; локально доступные: `docker images | grep rag-enterprise`.
   Учтите: успешный деплой делает `docker image prune -af`, поэтому локально обычно
   остаётся только текущий образ.
3. Мало места на диске (`deploy ABORTED ... low disk`): `df -h /`,
   `docker image prune -af`, `docker builder prune -af`; порог — `MIN_FREE_GB=5`.
4. База не поднялась — это не про деплой, см. `docs/ops/ROLLBACK_DB.md`, раздел 6.

## 7. После отката

- Не запускать деплой того же сломанного `cloud-<sha>` повторно.
- Чинить в `main`: CI должен стать зелёным, иначе workflow «Deploy Cloud» будет `skipped`.
- Запись об инциденте — в `.deploy/history.log` она уже есть, добавить контекст в задачу.
