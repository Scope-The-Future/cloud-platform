# booking-service

Глобальный сервис бронирования столов. Повторяет доменную логику локального
`BookingController` (`local-app`) и добавляет привязку к точке, гостевую
идентификацию и идемпотентные internal-эндпоинты для синхронизации.

## Запуск

```bash
pip install -r requirements.txt
alembic upgrade head
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Переменные окружения:

| Переменная | Назначение | По умолчанию |
|---|---|---|
| `DATABASE_URL` | PostgreSQL сервиса (`restaurant_booking`) | `postgresql+asyncpg://postgres:postgres@localhost:5432/restaurant_booking` |
| `INTERNAL_TOKEN` | Токен для `/internal/v1/*` (`X-Internal-Token`) | пусто |
| `DEV_MODE` | `1` — разрешает `X-Guest-Id` и запуск без `INTERNAL_TOKEN` | `0` |
| `MIN_RESERVATION_HOURS` | Минимальная длительность брони | `1` |
| `MAX_RESERVATION_HOURS` | Максимальная длительность брони | `10` |
| `IDENTITY_JWKS_URL` / `IDENTITY_JWT_PUBLIC_KEY` | Проверка Bearer-токена identity-service вне `DEV_MODE` | пусто |
| `IDENTITY_JWT_ALGORITHM`, `IDENTITY_JWT_AUDIENCE`, `IDENTITY_JWT_ISSUER`, `GUEST_ID_CLAIM` | Параметры проверки JWT | `RS256`, пусто, пусто, `guest_id` |

В `DEV_MODE=1` гость определяется по заголовку `X-Guest-Id` или Bearer-токену;
вне dev-режима нужен подписанный JWT identity-service.

## Модель

- `booking_tables` — столы точки: `id`, `point_id`, `number`, `capacity`.
  Уникальность `(point_id, number)`.
- `reservations` — брони: `point_id`, `table_id`, интервал `[starts_at, ends_at)`,
  `duration_minutes`, `status`, данные гостя, `operation_id`, `request_hash`,
  `ended_at`, `cancel_reason`. Уникальность `(point_id, operation_id)`.

Статусы: `confirmed`, `seated`, `completed`, `no_show`, `cancelled`.
Переходы:

- `confirmed → seated`
- `seated → completed`
- `confirmed → no_show`
- `confirmed → cancelled` (только через `/cancel`)

Повтор статуса, совпадающего с текущим, идемпотентен и возвращает `200`.
Изменить статус отменённой брони нельзя (`409`). `completed` и `no_show`
фиксируют `ended_at`.

## Правила бронирования

- Длительность от `MIN_RESERVATION_HOURS` до `MAX_RESERVATION_HOURS` (1–10 ч).
- `starts_at` должен быть в будущем; naive-время трактуется как UTC.
- `guest_count <= capacity`, иначе `400`.
- Пересечение `[starts_at, ends_at)` с активными бронями (`confirmed`, `seated`)
  даёт `409 table_unavailable` с полем `conflict`.
- Соседние окна (`ends_at == starts_at`) не пересекаются.
- `cancelled`, `completed` и `no_show` стол не блокируют.
- `OperationId` идемпотентен в пределах точки: повтор с тем же телом возвращает
  `200` и ту же бронь, повтор с другим телом — `409 idempotency_conflict`.
  Принимается из тела (`operationId` / `operation_id` / `OperationId`) или из
  заголовка `Idempotency-Key`; при наличии обоих они должны совпадать.

## API

Публичные эндпоинты (гость):

| Метод | Путь | Описание |
|---|---|---|
| `GET` | `/api/v1/points/{point_id}/tables?at=` | список столов с занятостью на момент `at` |
| `GET` | `/api/v1/points/{point_id}/tables/{table_number}/state?at=` | состояние стола, активная и следующая брони |
| `GET` | `/api/v1/points/{point_id}/tables/{table_number}/availability?from=&to=` | доступность окна и конфликт |
| `GET` | `/api/v1/points/{point_id}/tables/{table_number}/reservations?from=&to=` | брони стола за окно (пересечение с `[from, to)`), сортировка по `starts_at` |
| `POST` | `/api/v1/points/{point_id}/tables/{table_number}/reservations` | создать бронь (`201`) или вернуть существующую по `OperationId` (`200`) |
| `GET` | `/api/v1/reservations?limit=&cursor=` | брони текущего гостя (курсор — offset) |
| `GET` | `/api/v1/reservations/{reservation_id}` | бронь гостя |
| `POST` | `/api/v1/reservations/{reservation_id}/cancel` | отмена гостем (`{"reason": "..."}`) |

Тело создания принимает snake_case и camelCase/PascalCase-алиасы локального
DTO (`operationId`, `startsAt`, `durationMinutes`, `guestName`, `guestCount`,
`phone`, `notes`). Статус принимает `Confirmed`, `Seated`, `Completed`,
`NoShow`, `Cancelled`, snake_case-варианты и числовые значения enum (`0..4`),
а также `no-show`/`noshow`/`canceled`.

Internal-эндпоинты (`X-Internal-Token`):

| Метод | Путь | Описание |
|---|---|---|
| `PUT` | `/internal/v1/points/{point_id}/tables` | синхронизация столов точки (`{"tables": [{"id", "number", "capacity"}]}`) |
| `POST` | `/internal/v1/points/{point_id}/tables/{table_number}/reservations` | создать бронь от точки (гость опционален, `X-Guest-Id`) |
| `GET` | `/internal/v1/points/{point_id}/reservations/{reservation_id}` | бронь в пределах точки |
| `POST` | `/internal/v1/points/{point_id}/reservations/{reservation_id}/cancel` | отмена точки |
| `POST` | `/internal/v1/points/{point_id}/reservations/{reservation_id}/status` | смена статуса |

Синхронизация столов (`PUT .../tables`) обновляет существующие столы по `id`
или `number`, создаёт новые и не удаляет отсутствующие в запросе (чтобы не
ломать ссылки броней). Ошибки возвращаются в формате
`{"error_code": "...", "message": "..."}`; ошибки валидации — `400 invalid_body`.

Служебные: `GET /healthz`, `GET /readyz` (проверка PostgreSQL).

## Связь с local-app и proto

HTTP-контракт повторяет локальный `BookingController` (маршруты `/api/tables`,
`/api/reservations`), но в глобальном контуре добавлен `point_id` и префикс
`/api/v1`.

Проверка proto на 2026-12-20:

- `services/gateway-ws/proto/gateway_ws.proto` в v2 (`fix/protobuf-sync`)
  содержит кадры 1–22; booking-кадров (брони, столы, доступность) среди них нет.
- `local-app/Restaurant.Server/Protos/gateway_ws.proto` содержит только кадры
  1–7 (`Hello`, `HelloOk`, `Ping`, `Pong`, `OutboxReady`, `UpdateAvailable`,
  `Error`), остальные кадры локальный клиент не разбирает.
- Локальный `OutboxSender` отправляет события через HTTP
  `POST /api/v1/outbox`, а `BookingController` события в outbox не пишет.
- Ветка `feature/90-booking-service` создана от `develop`, где proto ещё
  содержит только кадры 1–7.

Итог: связать брони точки с облаком по текущему proto нельзя. Для синхронизации
потребуется отдельное изменение proto/gateway (booking-кадры или outbox-события
бронирования) и поддержка в `local-app`; в этот сервис и ветку оно не входит.

## Тесты

```bash
python -m pytest tests -q
```

Тесты используют in-memory fake репозитория и не требуют PostgreSQL.
