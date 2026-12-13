# Передача identity DB в infra

PostgreSQL 16+ из infra/global-server, общая существующая БД, схема identity, UTF-8, UTC. Миграции выполняются Alembic отдельным deployment job:
0001_identity → 0002_roles → 0003_outbox_delivery. Старые SQL-маркеры 001/002 принимаются
без повторного seed и потери данных. Выполнять из services/identity-service:

```sh
python -m pip install -r db/bootstrap-requirements.txt
# POSTGRES_* владельца общей БД или DATABASE_URL / DATABASE_URL_FILE выдаёт infra.
alembic upgrade head
alembic current
python db/grant_runtime.py
python db/bootstrap.py
```

Роль identity_app создаётся заданием infra/global-server/identity-migrate в существующем postgres. Новая БД или PostgreSQL-контейнер не создаётся. Bootstrap получает отдельные
IDENTITY_ADMIN_LOGIN и IDENTITY_ADMIN_PASSWORD / IDENTITY_ADMIN_PASSWORD_FILE.
Миграции сериализуются advisory lock и выполняются транзакционно. Источник версии —
public.identity_alembic_version; identity.schema_migrations сохраняется как маркер старых 001/002.
Повторный upgrade head безопасен. Прямой запуск старых SQL-файлов больше не является
процедурой развёртывания. Runtime и bootstrap не создают схему и не применяют каталог.

Для следующего изменения: изменить модели, создать
`alembic revision --autogenerate -m "description"`, проверить сгенерированную ревизию
и выполнить `alembic upgrade head` отдельным job. Downgrade 0003 поддерживается;
откат 0001/0002 запрещён, чтобы не удалять учётные данные, каталог и аудит.
Перед откатом 0003 остановить worker новой версии, которым нужны lease-поля.

## Доступы infra

Создать отдельного владельца/мигратора и runtime-пользователя. Runtime не владеет схемой и не имеет CREATE, TRUNCATE, DELETE аудита или UPDATE аудита. Не выдавать superuser. После создания роли identity_app применить grants.sql владельцем. Пароли генерирует infra и хранит в менеджере секретов. DATABASE_URL должен использовать TLS с проверкой сертификата вне доверенного локального окружения. Настроить резервное копирование/PITR и проверить восстановление. Ключ шифрования хранить и резервировать отдельно от БД.

Требуемые настройки приложения: DATABASE_URL, KEY_ENCRYPTION_KEY, идентификатор версии ключа шифрования, JWT_ISSUER, JWT_AUDIENCE, REDIS_URL, RABBITMQ_URL. Значения секретов в пакет не включены. Администратор создаётся отдельной bootstrap-процедурой приложения с Argon2id и обязательным MFA, без стандартного пароля.

## Состав схемы

users → user_assignments → roles → role_groups → contexts; roles ↔ permissions через role_permissions.
Назначение содержит scope_type и restaurant_id; CHECK запрещает ресторанную роль без ресторана и офисную роль в гостевом контуре.
users → sessions → refresh_tokens; refresh связан с предшественником в той же сессии. Session — семейство refresh и единица отзыва. Все назначения одной сессии относятся к одному пользователю.
MFA: mfa_factors (зашифрованный TOTP), mfa_recovery_codes (хеши одноразовых кодов), auth_challenges (одноразовые reset/verify/MFA-токены).
signing_keys: зашифрованные приватные ключи, публичный JWK, версия ключа шифрования, текущий ключ на issuer и сроки старых ключей.
revoked_access_tokens: выборочный отзыв jti; обычный отзыв — sessions.revoked_at.
devices: отдельные учётные данные KDS, без личных ролей поваров.
audit_events: добавляемый журнал; outbox: надёжная доставка событий.

## Контракты приложения

SQL-схема не реализует авторизацию сама по себе. API обязан проверять статус пользователя, срок/отзыв назначения, MFA, session.auth_version = users.auth_version, срок/отзыв сессии, permission и область объекта. Клиенту запрещено самостоятельно задавать доверенные scope и permissions.

Refresh: в одной транзакции SELECT сессии FOR UPDATE, проверка пользователя и назначения, поиск хеша токена, проверка срока. Сначала consumed_at старого токена, затем INSERT нового. Повтор использованного токена отзывает всю сессию; outbox и аудит записываются в той же транзакции. expires_at нового refresh не превосходит expires_at сессии. Сохранять историю использованных хешей до конца семейства, иначе нельзя обнаружить повтор. Сырые токены не логировать.

Изменение прав/ролей, блокировка и сброс пароля требуют отзыва затронутых сессий и outbox. Изменение состава role_permissions также отзывает сессии всех пользователей роли. База автоматически этого не делает. Смена рабочего контекста создаёт новую контекстную сессию после проверки назначения.

Ротация ключей сериализуется pg_advisory_xact_lock, снимает is_current со старого, задаёт ему not_after, вставляет новый и outbox identity.key.rotated в одной транзакции. Проверка RSA-2048, содержимого n/e и фактическое шифрование выполняются приложением. JWKS включает текущие и неистёкшие неотозванные ключи. Старые строки архивируются, не удаляются автоматически.

Пароли — Argon2id; refresh/challenge/device credentials — случайные секреты >=32 байтов, SHA-256 в БД. Recovery codes должны иметь достаточную случайную энтропию. TOTP last_used_step обновляется атомарно для защиты от повтора. Лимиты попыток — Redis + проверки API. TTL: access 10 минут, refresh 7 дней, сессия максимум 30 дней; POS максимум 12 часов. Это политика приложения, не SQL DEFAULT.

Аудит: логировать входы/отказы, logout, refresh reuse, назначения, блокировки, MFA и ротацию. metadata не содержит паролей, токенов, TOTP и приватных ключей. Триггер защищает от изменения обычным runtime; владелец/суперпользователь технически может его обойти. Внешняя выгрузка аудита и срок хранения согласуются infra. Очистка выполняется отдельной обслуживающей ролью по утверждённому регламенту.

Outbox worker: claim one due event with FOR UPDATE SKIP LOCKED, commit a 60-second lease and increment attempts. Publish outside the DB transaction; acknowledge in a new transaction guarded by lease_token. Failures reschedule available_at with exponential backoff; attempt 10 moves the event to dead_lettered_at and emits an ERROR log. Expired leases recover worker crashes. Delivery is at least once; consumers deduplicate by id. Other events continue after a poison event.


## Начальное заполнение и администратор

После `alembic upgrade head` запустить `python db/bootstrap.py` под migration identity.
Скрипт требует готовый каталог 002, создаёт администратора и никогда не читает SQL-файлы.
Пароль — минимум 16 символов, хранится как Argon2id. Стандартного пароля нет. Передавать
через secrets manager, не вводить в команды shell history. Скрипт не печатает секреты.
Администратор получает office_staff / technical / sysadmin с областью network.

Повторный запуск сохраняет пароль и назначения. Совпадение логина с обычным или
заблокированным пользователем вызывает ошибку; автоматического повышения прав нет.
Пользователь, назначение и аудит записываются атомарно под bootstrap advisory lock.
Каталог применяется ранее отдельным migration-job и при повторах не перезаписывается.

MFA для sysadmin обязательно. Bootstrap не создаёт известный TOTP и не обходит MFA.
Приложение должно предоставить регистрацию MFA после проверки пароля; до её завершения
привилегированные токены выдавать нельзя. Этот процесс пока не реализован.
Изменения каталога прав оформлять отдельными ревизиями Alembic.
