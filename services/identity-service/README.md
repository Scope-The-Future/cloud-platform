# Identity сервис

Сервис управляет ключами JWT и использует PostgreSQL 16+, Redis и RabbitMQ.
Доступ к БД — SQLAlchemy AsyncEngine/AsyncSession и ORM-репозитории, драйвер asyncpg.
HTTP API: GET /health, GET /data, GET /.well-known/jwks.json, POST /admin/keys/rotate.

## Конфигурация и запуск

Конфигурацию выдаёт infra через окружение или файлы secrets manager. Сервис не читает
.env. Для каждого значения поддерживается NAME_FILE; одновременно NAME и NAME_FILE
задавать нельзя. Секреты и DSN не должны храниться в Git или Dockerfile.

| Переменная | Назначение |
| --- | --- |
| DATABASE_URL | Runtime PostgreSQL URL; postgresql://, postgresql+asyncpg://; прежний postgresql+psycopg:// преобразуется к asyncpg |
| JWT_ISSUER | Издатель JWT |
| JWT_AUDIENCE | Аудитория административного токена |
| KEY_ENCRYPTION_KEY | Fernet-ключ шифрования приватных ключей |
| KEY_ENCRYPTION_ID | Версия секрета |
| KEY_GRACE_DAYS | Срок старых ключей, по умолчанию 7 дней |
| REDIS_URL | Подключение Redis |
| RABBITMQ_URL | Подключение RabbitMQ |

TLS-параметры sslmode, sslrootcert, sslcert, sslkey преобразуются в SSLContext.
verify-full проверяет сертификат и имя сервера; require без CA требует шифрования,
но не проверяет сертификат. sslcert и sslkey задаются вместе. Сертификаты должны быть
смонтированы по путям из DSN; с disable/allow/prefer параметры сертификатов запрещены.

Контракт развёртывания: ../../infra/global-server/docker-compose.yml и .env.example.
Ветка ранее не содержала infra: добавленный compose описывает только identity stack.
Порядок: PostgreSQL ready → identity-migrate → identity-bootstrap → identity-service.
Setup-образ содержит Alembic и db/, runtime-образ содержит только приложение.

Для ручного запуска из services/identity-service:

```sh
python -m pip install -r db/bootstrap-requirements.txt
# DATABASE_URL / DATABASE_URL_FILE владельца выдаёт secrets manager.
alembic upgrade head
python db/grant_runtime.py
# IDENTITY_ADMIN_LOGIN и IDENTITY_ADMIN_PASSWORD / IDENTITY_ADMIN_PASSWORD_FILE
python db/bootstrap.py
# Далее использовать runtime DATABASE_URL, остальные настройки и requirements.txt.
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Роль identity_app создаётся infra до grants; owner и runtime — разные подключения.
Bootstrap требует готовый каталог ролей, не применяет SQL и не сбрасывает пароль.
Секрет шифрования должен быть одинаковым у всех экземпляров и резервироваться отдельно
от БД. Изменение секрета требует перешифрования данных; поддерживается одна его версия.

## Ключи и авторизация

При отсутствии текущего ключа создаётся RSA-2048, приватный PKCS8 шифруется Fernet.
Транзакционная advisory-блокировка и уникальный индекс защищают конкурентную ротацию.
Ключ, outbox и аудит фиксируются атомарно. JWKS возвращает текущие и неистёкшие
неотозванные ключи. GET только читает; архивацию выполняет worker.

Ротация требует RS256 JWT с typ=at+jwt, правильными iss/aud, полями sub/sid/jti/iat/exp.
Проверяются текущая сессия и её назначение, auth_version, роль sysadmin, keys:rotate и
MFA. Наличие других ролей пользователя не подменяет назначение текущей сессии.
Успех: {kid, publication: queued}; повторный запрос выполняет новую ротацию.

Вход, выдача JWT и регистрация MFA остаются отдельными незавершёнными функциями.
Bootstrap не создаёт авторизованную сессию и не обходит MFA.

## Redis и outbox

Worker каждые 10 секунд обновляет JSON в jwks:{<issuer>} с TTL 60 секунд.
Ключ jwks-version:{<issuer>} и атомарный Lua CAS защищают от задержавшихся снимков.
Несколько issuer могут использовать одну Redis DB; прежний jwks:current не используется.

Сетевые вызовы выполняются вне DB-транзакций и не удерживают блокировку ротации.
Redis не блокирует доставку событий. Worker выбирает доступное событие через
FOR UPDATE SKIP LOCKED, фиксирует lease на 60 секунд и увеличивает attempts.
Подтверждённая публикация отмечается отдельной транзакцией с проверкой lease-token.
После ошибки available_at задаёт экспоненциальную задержку; после 10 попыток событие
получает dead_lettered_at и ERROR-лог. Другие события продолжают доставляться.
Истёкший lease позволяет восстановиться после падения worker.

Exchange identity — durable topic; routing key — identity.key.rotated. Infra создаёт
очереди и bindings потребителей. Используются mandatory и publisher confirms.
Доставка at least once, порядок при retry не гарантирован: устранять дубли по id.
Мониторить pending/dead-letter outbox и логи. Для ручного повтора исправленного
события сбросить attempts, dead_lettered_at, lease_token, last_error и available_at
под обслуживающей ролью; опубликованные события не сбрасывать.

## Архитектура и миграции

Основа — [SQLALCHEMY_CORE.md](https://github.com/Scope-The-Future/cloud-platform/blob/365e87d0887c6a8ea29fb9206eb2ee6b26e4a6b3/docs/SQLALCHEMY_CORE.md).

- app/api: маршруты, Pydantic response-схемы и зависимости.
- app/core: бизнес-правила без SQL и прямой работы с сессиями.
- app/infrastructure: репозитории, UnitOfWork и адаптеры.
- app/db: фабрика engine/сессий и 19 ORM-моделей.

Engine создаётся в lifespan, сессия — на запрос или итерацию worker. Ошибка откатывает
транзакцию. DB constraint возвращает безопасный 409, недоступность БД — 503;
авторизация сохраняет 401/403. В ответах и логах нет SQL-параметров и секретов.

Alembic: 0001_identity → 0002_roles → 0003_outbox_delivery. Старые SQL-маркеры 001/002
принимаются без повторного seed и потери пользователей. Новая ревизия добавляет
lease_token/dead_lettered_at и sequence порядка кеша. Приложение не создаёт схему.
Подробнее о миграциях, откате и правах — db/README.md.

## Проверки

```sh
python -m pip install -r requirements-test.txt
TEST_DATABASE_URL=postgresql://... python -m unittest discover -s tests -v
```

Использовать отдельный тестовый PostgreSQL с CREATEDB/CREATEROLE. Каждый integration-тест
создаёт и удаляет только собственную БД; база из URL не очищается. Без URL integration-тесты
явно пропускаются. Проверяются Alembic, модели, права, bootstrap, HTTP, конкурентность,
rollback, read-only JWKS, TLS и повторы/lease/dead-letter outbox. Redis/RabbitMQ в наборе
заменены адаптерами; живые внешние системы требуют отдельной проверки развёртывания.
