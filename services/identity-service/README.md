# Identity service

Бэкенд использует общие PostgreSQL, Redis и RabbitMQ из отдельного репозитория
[infra](https://github.com/Scope-The-Future/infra), каталог `global-server`.
В этом сервисе нет Compose, контейнеров хранилищ или собственных брокеров.
Dockerfile собирает единый контейнер: при старте выполняются миграции и создание администратора, затем запускается API.

## Слои приложения

- `app/api`: HTTP-маршруты, Pydantic response-схемы, зависимости FastAPI.
- `app/core`: ротация ключей, авторизация, bootstrap, доставка outbox.
- `app/infrastructure`: SQLAlchemy-репозитории, UnitOfWork, Redis/RabbitMQ-адаптеры.
- `app/db`: AsyncEngine, фабрика AsyncSession, ORM-модели.
- `db/alembic`: миграции, исполняемые при запуске контейнера.

SQL выполняется в репозиториях. На запрос и итерацию worker создаётся своя сессия.
Транзакции ограничены бизнес-операциями; ошибка приводит к rollback.
Ключ, аудит и outbox фиксируются атомарно. PostgreSQL advisory lock и уникальный
индекс защищают от конкурентного создания текущего ключа.

## Подключения из infra

| Настройки | Использование |
| --- | --- |
| POSTGRES_HOST, POSTGRES_PORT | Существующий `postgres:5432` |
| POSTGRES_DB | Та же БД, что в `infra/global-server/.env` |
| POSTGRES_USER, POSTGRES_PASSWORD / POSTGRES_PASSWORD_FILE | Учётные данные, назначенные infra этому контейнеру |
| DATABASE_URL / DATABASE_URL_FILE | Необязательный готовый DSN вместо POSTGRES_* |
| REDIS_URL / REDIS_URL_FILE | Существующий Redis, обычно `redis://redis:6379/0` |
| RABBITMQ_HOST, RABBITMQ_PORT | Существующий `rabbitmq:5672` |
| RABBITMQ_USER, RABBITMQ_PASSWORD / RABBITMQ_PASSWORD_FILE, RABBITMQ_VHOST | Существующий пользователь и vhost infra |
| RABBITMQ_URL / RABBITMQ_URL_FILE | Необязательный готовый AMQP URL вместо RABBITMQ_* |
| JWT_ISSUER, JWT_AUDIENCE | Издатель JWT и аудитория API |
| KEY_ENCRYPTION_ID | Версия Fernet-секрета |
| KEY_ENCRYPTION_KEY / KEY_ENCRYPTION_KEY_FILE | Fernet-секрет из secrets manager |
| KEY_GRACE_DAYS | Срок старых ключей, по умолчанию 7 дней |

Пароли и vhost при сборке URL кодируются. Сервис не читает `.env`: окружение и
смонтированные secret-файлы задаёт общий Compose. Одновременно NAME и NAME_FILE
задавать нельзя. TLS DSN поддерживает sslmode, sslrootcert, sslcert и sslkey;
для внешней PostgreSQL использовать verify-full и смонтированные сертификаты.

## Развёртывание

Общий Compose находится в `infra/global-server/docker-compose.yml`. Единый контейнер identity после готовности PostgreSQL выполняет Alembic, создаёт администратора и запускает API. Существующая БД используется повторно; данные не удаляются. Миграции и bootstrap защищены блокировками PostgreSQL.

`IDENTITY_MIGRATION_DATABASE_URL_FILE` указывает на Docker secret с DSN владельца БД для инициализации. Runtime подключается как `identity_app` со своим паролем. Роль `identity_app` создаётся при запуске, её пароль синхронизируется с секретом runtime. Владелец DSN миграций должен иметь право CREATEROLE. Необходимы также `IDENTITY_ADMIN_LOGIN` и `IDENTITY_ADMIN_PASSWORD_FILE`. При ошибке подготовки API не запускается.

Учётные данные мигратора доступны внутри контейнера; доступ к контейнеру необходимо ограничить.

## API и ключи

Сохранены GET `/health` и `/data`. Добавлены GET `/.well-known/jwks.json` и
POST `/admin/keys/rotate`. Ротация требует RS256 JWT с typ=at+jwt, правильными iss/aud,
полями sub/sid/jti/iat/exp, актуальной sysadmin-сессией, keys:rotate и завершённой MFA.
Проверяется назначение именно текущей сессии, auth_version и отзыв токена.
Ответ ротации: `{kid, publication: queued}`. Повторный запрос выполняет новую ротацию.
Ошибки авторизации — 401/403; DB constraint — 409; ошибка БД — безопасный 503.
Вход, выдача JWT и регистрация MFA остаются отдельными незавершёнными функциями.

RSA-2048/PKCS8 хранится зашифрованным Fernet. Один стабильный секрет нужен всем
репликам; резервировать его отдельно от БД. Его изменение требует перешифрования.
JWKS только читает текущие и неистёкшие неотозванные ключи; архивирует worker.

## Кеш и outbox

Worker каждые 10 секунд обновляет `jwks:{<issuer>}` в общем Redis; TTL 60 секунд.
`jwks-version:{<issuer>}` защищает от задержавшегося снимка. Новой Redis DB не требуется.

Существующий RabbitMQ используется через durable topic exchange `identity` и routing
key `identity.key.rotated`. Очереди потребителей и bindings настраиваются в infra.
Работают mandatory/publisher confirms. Сеть не вызывается внутри DB-транзакций:
worker фиксирует lease на 60 секунд, затем публикует и отдельно подтверждает доставку.
Ошибки увеличивают attempts и откладывают available_at; после 10 попыток — dead letter
и ERROR-лог. Другие события продолжают доставляться. Lease-token защищает от старого
подтверждения после повторного захвата. Доставка at least once, дубли устранять по id.
Сбой Redis не блокирует публикацию или HTTP-ротацию.
