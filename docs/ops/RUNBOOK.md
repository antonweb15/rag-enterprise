# Runbook: прод-стек Confessa (SaaS-cloud)

Публичный документ: без IP, паролей и ключей. Хосты и доступы — в приватном `ops/private/OPS-PRIVATE.md`,
пошаговый откат с реальными командами — `ops/private/ROLLBACK.md` (оба в `.gitignore`).

## 1. Окружение
- VPS, проект в `/opt/rag`, стек `docker-compose.prod.yml`. Секреты — только в серверном `/opt/rag/.env`.
- Сервисы: `migrate` (Alembic, разовый), `widget-api`, `admin-api`, `ingestion-worker`, `caddy` (единственный вход, on-demand TLS).
- Тома: `backups`, `hfcache` (кэш моделей), `caddy_data`, `caddy_config`.
- БД — managed Supabase (PostgreSQL + pgvector), файлы — Cloudflare R2, трейсинг — Langfuse, письма — Brevo (SMTP).
- Схема адресов тенанта `<slug>`: виджет `https://<slug>.<домен>`, админка `https://<slug>-admin.<домен>`,
  health — `/healthz` на обоих. Сниппет: `<script src="https://<slug>.<домен>/widget/v1.js" async></script>`.
- Режимы страницы-чата: `disabled` / `public` / `private` (вход по magic-link через Brevo).
- Бэкофис вендора — только loopback + SSH-туннель, в prod-compose не входит.

## 2. Деплой
Автоматически: push в main → CI → workflow `Deploy Cloud` (`.github/workflows/deploy-cloud.yml`):
1. собирает образ и пушит в GHCR с тегами `cloud-<sha>` (неизменяемый) и `cloud-latest`;
2. копирует на VPS `docker-compose.prod.yml`, `Caddyfile`, `apps/landing`, `scripts/deploy.sh`, `scripts/rollback.sh`, `scripts/_deploy_lib.sh`;
3. запускает на VPS `./scripts/deploy.sh ghcr.io/<owner>/<repo>:cloud-<sha>`.

`scripts/deploy.sh <image>`:
1. отказывается деплоить `latest` / `cloud-latest`;
2. делает дамп БД в `backups/deploy/pre-cloud-<sha>.sql.gz` (хранятся 10 последних);
3. (только при успехе) переносит прежний образ в `.deploy/previous`;
4. `docker compose pull && up -d`, пересоздаёт `caddy`;
5. ждёт до 120 с (`HEALTH_TIMEOUT`), пока все сервисы `running` и `healthy`;
6. при успехе пишет образ в `.deploy/current`; при провале **автоматически откатывается** на прежний образ.

Все действия журналируются в `/opt/rag/.deploy/history.log`.

Ручной деплой конкретного коммита (на VPS):
```
cd /opt/rag && ./scripts/deploy.sh ghcr.io/<owner>/<repo>:cloud-<sha>
```
`CLOUD_IMAGE` обязателен: без него `docker compose` в prod падает с ошибкой (плавающего значения по умолчанию нет).

## 3. Проверки после деплоя
- [ ] `docker compose -f docker-compose.prod.yml ps` — все `running`/`healthy`, `migrate` завершён с кодом 0.
- [ ] `curl -fsS https://<slug>.<домен>/healthz` и `https://<slug>-admin.<домен>/healthz` → 200.
- [ ] Вход в админку тестового тенанта работает.
- [ ] Виджет отвечает на тестовый вопрос (с источниками).
- [ ] `docker compose -f docker-compose.prod.yml logs --tail=100 ingestion-worker` — без ошибок.
- [ ] `tail .deploy/history.log` — последняя запись `deploy OK`.

## 4. Откат
Одна команда на VPS:
```
cd /opt/rag && ./scripts/rollback.sh
```
- без аргументов — на образ из `.deploy/previous`;
- `--to ghcr.io/<owner>/<repo>:cloud-<sha>` — на конкретный образ (теги — в `.deploy/history.log`);
- `--with-db` — дополнительно восстановить БД из дампа перед неудачным деплоем
  (перед этим снимается страховочный дамп `before-rollback-*`). **Теряются данные, записанные после деплоя**, поэтому
  скрипт просит подтверждение. Нужен только если новая миграция сломала данные/схему для старого кода.

Подробная пошаговая инструкция — `ops/private/ROLLBACK.md`.

### Правило миграций (чтобы откат был без БД)
Только expand → contract: сначала добавляем (колонки/таблицы nullable, с дефолтами), код умеет работать
со старой и новой схемой; удаление старого — отдельным следующим релизом. Тогда предыдущий образ работает
на новой схеме и `rollback.sh` без `--with-db` достаточно.

## 5. Типовые сбои
| Симптом | Что проверить |
|---|---|
| Нет TLS на новом поддомене | Логи `caddy`; разрешает ли ask-эндпоинт этот хост; DNS wildcard указывает на VPS. |
| `migrate` упал | `docker compose logs migrate`; DSN в `.env`; после исправления — повторный `deploy.sh`. Если схема уже частично изменена — `rollback.sh --with-db`. |
| Не приходят magic-link письма | SMTP-настройки Brevo в `.env`/канале тенанта, лимиты и логи Brevo, логи `widget-api`. |
| Сервис `unhealthy` | `docker compose logs <service>`; `deploy.sh` откатит сам, иначе `rollback.sh`. |
| `pull` не проходит | `docker login ghcr.io` (токен GHCR), существует ли тег `cloud-<sha>`. |

## 6. Бэкапы
- Дампы перед деплоем: `/opt/rag/backups/deploy/*.sql.gz` (10 последних) — создаёт `deploy.sh`.
- Плановые бэкапы приложения: том `backups` (`/app/backups` в контейнерах).
- Восстановление вручную: `./scripts/rollback.sh --with-db` (по текущему деплою) или
  `gunzip -c <dump>.sql.gz | psql "<POSTGRES_DSN без +psycopg>"`.
- Supabase дополнительно хранит собственные point-in-time бэкапы (панель проекта).
