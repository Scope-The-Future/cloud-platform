# Fleet Sync: канал синхронизации, RabbitMQ и формат сообщений шлюза

Статус: черновик контракта для обсуждения. Дата: 04.12.2026. Редакция 2: доставка вниз — push на точку, как в «Архитектуре».
Основание: «Архитектура» (модуль «Синхронизация точек» / Fleet Sync), `fleet_sync_api.md`, `ws_gateway.md`, сводка документов из контекста чата.
Стиль как у `fleet_sync_api.md`; JSON — только ключи, без моков.

Потребители контракта: клиент синхронизации на точке (сторона Артёма), сервисы глобального контура, `gateway-ws`.

**Текущая реализация в этом репозитории:** Fleet Sync API, его PostgreSQL-модели, RabbitMQ-потребители и worker размещены внутри `gateway-ws`, отдельного Fleet Sync-контейнера нет. Endpoint `POST /sync/v1/updates` на самой точке намеренно остаётся внешней зависимостью и пока не реализован.

## 1. Назначение и границы

Описан контракт канала синхронизации после активации точки: события вверх (`ReceiveOutboxEvent`), мастер-данные и права вниз (`PushMasterDataUpdate`), топология RabbitMQ внутри облака и формат сообщений шлюза (Protobuf).

Не входит: подготовка и активация точки (`fleet_sync_api.md`), внутренности сервисов-потребителей событий, Локальный API-шлюз на точке (ASP.NET Core, отдельный модуль локального контура).

## 2. Опора на документы и что добавлено

Из «Архитектуры» и сводки документов:

- `OutboxСобытие(Id, Тип, Данные, Статус, ПопыткиОтправки)` на точке; `EnqueueOutboxEvent`; systemd-таймер → `TrySync` (REST/HTTP) — страховка, остаётся;
- `ReceiveOutboxEvent(событие)`, `PushMasterDataUpdate(идТочки)` — методы Fleet Sync;
- RabbitMQ (AMQP, очередь событий) — хранилище глобального контура; **в локальном контуре брокера нет, точка к RabbitMQ не подключается**;
- BPMN 3.5: нет связи → буферная очередь с повторами; обновление прав применяется на терминалах немедленно, а не в общем ритме синхронизации.

Соответствие: `ReceiveOutboxEvent` → п. 4.1; `PushMasterDataUpdate` → п. 4.2 и п. 6.2.

**Не из документов (предложение):** пути и коды ошибок, DDL, лимиты, имена exchange/очередей/ключей, сервис `gateway-ws` и вся его роль (WebSocket в документах — только тип соединителя), формат Protobuf, токены точки и облака, график повторов и приоритеты доставки. Сам выбор «push на точку» соответствует «Архитектуре» (`PushMasterDataUpdate` → REST на точку).

## 3. Общие соглашения

- Базовый путь Fleet Sync — `/api/v1`, базовый путь клиента синхронизации на точке — `/sync/v1` (предложение). Все вызовы идут только внутри VPN: к Fleet Sync — из 10.8.0.0/24 (как в `/activate`), к точке — на её `vpn_address`. HTTPS для вызовов к Fleet Sync; транспорт к точке внутри туннеля — см. п. 12, вопрос 2.
- REST остаётся на JSON (`Content-Type: application/json`), время — ISO 8601 UTC, идентификаторы — uuid.
- **Protobuf** — формат сообщений шлюза: кадры WebSocket «точка ↔ gateway-ws» и сообщения RabbitMQ «Fleet Sync ↔ gateway-ws» (п. 7–8). Тела бизнес-событий в RabbitMQ (п. 5) Protobuf не требуют: это сквозная передача `data` как есть.
- Аутентификация в обе стороны:
  - точка → облако: `Authorization: Bearer <point_token>`; в БД только хэш (`points.point_token_hash`); тот же токен точка передаёт в `Hello` при подключении к шлюзу;
  - облако → точка: `Authorization: Bearer <push_token>`; Fleet Sync его не хранит, а вычисляет как `HMAC-SHA256(PUSH_SECRET, point_id)` (предложение); точка хранит токен и сверяет.
  - В текущем `gateway-ws` токены выдаёт защищённый `POST /internal/points` с `X-Internal-Token`; этот endpoint — bootstrap API шлюза и не заменяет `/activate` из `fleet_sync_api.md`. Интеграция выдачи токенов в `/activate` пока не реализована.
  - При bootstrap `vpn_ip` должен входить в одну из сетей `ALLOWED_POINT_NETS`; иначе точка не регистрируется (`400 point_ip_not_allowed`). Исключение: `DEV_MODE=1` и пустой список сетей.
- Формат ошибки — как в `fleet_sync_api.md`: `{"error_code": "", "message": ""}`.

Общие ошибки эндпоинтов Fleet Sync, которые вызывает точка (п. 4.1):

| Код | error_code | Причина |
|---|---|---|
| 401 | token_invalid | токен отсутствует, не подходит или точка не активна |
| 403 | source_not_allowed | вызов не из VPN-подсети |
| 404 | point_not_found | точка не найдена |

## 4. Эндпоинты

### 4.1 POST /api/v1/outbox — приём событий (ReceiveOutboxEvent)

Вызов: клиент синхронизации на точке (`TrySync`), пакетом.

**Статус:** реализован в `gateway-ws`. Авторизация идёт по `point_token`; состояние точки и хэш токена находятся в PostgreSQL. Приём ограничен сетями `ALLOWED_POINT_NETS`, числом событий и размером тела из настроек.

Запрос:

```json
{
  "point_id": "",
  "events": [
    {
      "event_id": "",
      "type": "",
      "occurred_at": "",
      "data": {}
    }
  ]
}
```

`event_id` — `OutboxСобытие.Id` (uuid, ключ идемпотентности). `type` — `OutboxСобытие.Тип`. `data` — `OutboxСобытие.Данные`, JSON-объект (формат в документах не описан). Лимит пакета — 100 событий и 1 МБ (предложение). События в пакете идут в порядке возрастания времени создания.

Ответ 200:

```json
{
  "results": [
    {
      "event_id": "",
      "status": "",
      "error_code": null
    }
  ]
}
```

`status`: `accepted` (принято и подтверждено брокером), `duplicate` (уже было принято раньше), `rejected` (событие некорректно — повтор бесполезен, `error_code = invalid_event`). Точка помечает `accepted` и `duplicate` как отправленные; `rejected` — как ошибочные, без бесконечных повторов.

Ошибки (дополнительно к п. 3):

| Код | error_code | Причина |
|---|---|---|
| 400 | invalid_body | тело не по контракту, `point_id` не совпадает с токеном |
| 409 | point_not_active | точка не в статусе `active` |
| 413 | too_many_events | больше 100 событий или тело больше лимита |
| 503 | broker_unavailable | RabbitMQ не подтвердил публикацию; точка повторяет весь пакет |

Порядок обработки каждого события:

1. `INSERT INTO inbox_events … ON CONFLICT DO NOTHING`, сохранив тип, время и тело события (п. 9);
2. если запись новая или существует с `published_at IS NULL` — публикация в `platform.events` с подтверждением брокера (п. 5.1), затем `published_at = now()`;
3. если запись существует и опубликована — `duplicate`, повторной публикации нет.

Ответ 200 отдаётся только после подтверждений брокера по всем принятым событиям. Непубликованные строки повторно обрабатывает worker. Возможна повторная публикация, если процесс упал после broker confirm, но до фиксации `published_at`; потребители должны дедуплицировать по `message_id`.

### 4.2 POST /sync/v1/updates — доставка обновлений на точку (PushMasterDataUpdate)

Вызов: Fleet Sync worker внутри `gateway-ws` → точка, на адрес `points.vpn_ip` и порт клиента синхронизации (порт настраивается). Эндпоинт реализует **точка** (в Router App или отдельным слушателем клиента синхронизации); аутентификация — `push_token` (п. 3).

**Статус:** worker, приоритеты, push-токен и разбор ack реализованы в `gateway-ws`. Сам HTTP endpoint-получатель на устройстве точки отсутствует, поэтому end-to-end доставка заработает после его реализации и настройки маршрута до `vpn_ip`.

Запрос:

```json
{
  "point_id": "",
  "updates": [
    {
      "update_id": null,
      "kind": "",
      "version": null,
      "priority": null,
      "created_at": "",
      "payload": {}
    }
  ]
}
```

Порядок в массиве — порядок применения: права (`kind = rights`, `priority = 0`) первыми, затем мастер-данные (`priority = 10`; значения — предложение). Пакет — до 50 обновлений и 1 МБ (предложение). Формат `payload` в документах не описан.

Ответ 200:

```json
{
  "results": [
    {
      "update_id": null,
      "status": "",
      "error_code": null
    }
  ]
}
```

`status`: `applied` (применено), `duplicate` (этот `update_id` уже применялся — точка дедуплицирует), `rejected` (применить нельзя; `error_code` задаёт точка, например `invalid_update`, `migration_failed`), `skipped` (не применялось, потому что предыдущее обновление пакета отклонено: порядок «миграции, затем данные» нарушать нельзя). Отдельного подтверждения нет: ответ точки и есть ack.

Fleet Sync по ответу: `applied` и `duplicate` — `acked_at = now()`; `rejected` — `failed_at = now()`, `last_error`, алерт, без бесконечных повторов; `skipped` — повтор позже.

Ошибки точки:

| Код | error_code | Причина |
|---|---|---|
| 400 | invalid_body | тело не по контракту |
| 401 | token_invalid | `push_token` не подходит |
| 403 | source_not_allowed | вызов не из VPN-подсети (точка проверяет источник; при NAT на wg-хосте это 10.8.0.1) |
| 409 | point_id_mismatch | `point_id` не этой точки |
| 503 | busy | точка применяет миграцию; Fleet Sync повторит позже |

Правила воркера доставки в Fleet Sync (предложение):

- одна доставка «в полёте» на точку, чтобы не нарушить порядок;
- права уходят отдельным немедленным пакетом, не ждут общего ритма (BPMN 3.5);
- повторы при таймауте и отказе: 5 с, 15 с, 1 мин, 5 мин, дальше раз в 5 минут; счётчики — `attempts`, `next_attempt_at`;
- немедленная попытка: новая запись в `point_updates`, событие `point.online` от шлюза, старт Fleet Sync;
- пока туннеля нет (`last_online_at` давно не обновлялся), воркер не шлёт в пустоту, а проверяет раз в 5 минут и ждёт `point.online`.

## 5. RabbitMQ внутри облака (всё — предложение)

Точка в RabbitMQ не ходит. Брокер связывает Fleet Sync, сервисы глобального контура и `gateway-ws`. Все exchange и очереди durable, сообщения persistent, публикация с подтверждением (publisher confirms), потребители — с ручным ack.

| Exchange | Тип | Кто публикует | Кто читает | Назначение |
|---|---|---|---|---|
| `platform.events` | topic | Fleet Sync | сервисы (каждый в своей очереди) | события точек вверх |
| `platform.masterdata` | topic | сервисы глобального контура | Fleet Sync-компонент в `gateway-ws` (`fleet-sync.masterdata`) | изменения мастер-данных и прав вниз |
| `fleet.notify` | direct | Fleet Sync | `gateway-ws` (`gateway.notify`) | запасной сигнал «есть обновление» (Protobuf `Notice`); в MVP не используется (п. 7) |
| `gateway.events` | topic | `gateway-ws` | Fleet Sync-компонент в `gateway-ws` (`fleet-sync.gateway-events`) | присутствие точек, итоги сигналов (Protobuf `GatewayEvent`) |
| `platform.dead` | topic | потребители `platform.*` | `platform.dead-letter` | ошибочные сообщения, отклонённые без requeue |

### 5.1 События вверх: `platform.events`

- routing key: `point.<type>`, где `<type>` — `type` события точки (например, `point.order.created`, `point.order.status_changed` — названия примерные);
- свойства сообщения: `message_id = event_id`, `content_type = application/json`; заголовки `point_id`, `occurred_at`, `received_at`; тело — `data` как получено;
- каждый сервис объявляет свою очередь `<service>.point-events` и привязывает только нужные ключи (например, `order-service` — `point.order.#`);
- потребители идемпотентны по `message_id`; при ошибке обработки — `reject` без requeue в `platform.dead` → очередь `platform.dead-letter` (лимиты и срок хранения — открытый вопрос).

### 5.2 Мастер-данные и права вниз: `platform.masterdata`

- routing key: `masterdata.<domain>` (например, `masterdata.menu`, `masterdata.rights`);
- тело (JSON, предложение): `{"kind": "master_data|rights", "version": 0, "points": "all|[<uuid>]", "payload": {}}`;
- Fleet Sync читает `fleet-sync.masterdata` (привязка `masterdata.#`), для каждой активной точки из `points` в одной транзакции создаёт строки `point_updates` (п. 9) и только после коммита подтверждает сообщение брокеру. Входящее AMQP-сообщение обязано иметь UUID-свойство `message_id`, по которому выполняется дедупликация при redelivery. Очередь по точкам хранится в Postgres, а не отдельными очередями RabbitMQ: нужны приоритет прав, подтверждение по `update_id` и повторная доставка; саму доставку на точку выполняет worker внутри `gateway-ws` (п. 4.2).

## 6. Порядок событий

### 6.1 Вверх

```text
точка                      Fleet Sync                  RabbitMQ              сервисы
  | OutboxСобытие в таблице     |                          |                     |
  |-- WS: OutboxReady --> gateway-ws -> gateway.events --> |  (подсказка, не данные)
  |-- POST /outbox ----------->| inbox_events insert       |                     |
  |                            |-- publish (confirm) ---->| platform.events     |
  |<-- 200 accepted/duplicate -|                          |-- point.order.* --->|
  | пометить как отправленное   |                          |                     |
```

`OutboxReady` — только подсказка «данные сейчас придут» (Fleet Sync может учесть как признак жизни точки). Данные всегда идут по REST; потеря сигнала ничего не теряет — `TrySync` по таймеру остаётся страховкой.

### 6.2 Вниз

```text
сервис -> platform.masterdata -> Fleet Sync: point_updates (tx) -> ack брокеру
Fleet Sync (воркер доставки) -- POST /sync/v1/updates (push_token) --> точка
точка применяет (ApplyMasterDataUpdate) -> 200: results[applied | duplicate | rejected | skipped]
Fleet Sync: acked_at по applied и duplicate; rejected — алерт; skipped — повтор
```

Нет связи (BPMN 3.5): таймаут или отказ → `attempts + 1`, `next_attempt_at` по графику повторов; обновления остаются в `point_updates`. `point.online` от шлюза запускает немедленную попытку (права первыми). WebSocket здесь только индикатор присутствия: фактом доставки считается ответ точки на `POST`, а не состояние сокета. Права: отдельная немедленная попытка вне очереди, без ожидания общего ритма. При старте Fleet Sync воркер подхватывает все записи с `next_attempt_at <= now()`.

## 7. Шлюз ↔ Fleet Sync: сообщения RabbitMQ (Protobuf)

Схема — `proto/gateway_mq.proto` (package `restaurant.gateway.v1`). `content_type = application/x-protobuf`, AMQP-свойство `type` — имя сообщения.

| Направление | Exchange / ключ | Сообщение |
|---|---|---|
| Fleet Sync → шлюз | `fleet.notify` / `notify` | `Notice(point_id, kind, version?, notice_id)` |
| шлюз → Fleet Sync | `gateway.events` / `point.online`, `point.offline`, `point.outbox_ready` | `GatewayEvent{point_online \| point_offline \| point_outbox_ready}` |
| шлюз → Fleet Sync | `gateway.events` / `notice.delivered`, `notice.failed` | `GatewayEvent{notice_result(delivered, reason)}` |
| шлюз → Fleet Sync | `gateway.events` / `gateway.started` | `GatewayEvent{gateway_started}` |

Что делает Fleet Sync:

**В этом репозитории эти действия выполняет компонент Fleet Sync внутри `gateway-ws`.**

| Событие | Действие |
|---|---|
| `point.online` | обновить `last_online_at`; если есть неподтверждённые `point_updates` — сразу попытка доставки (п. 4.2), права первыми |
| `point.offline` | ничего, пока точка не вернётся |
| `point.outbox_ready` | учесть как признак жизни, действий по данным нет |
| `notice.delivered` | в MVP не используется (push, п. 4.2) |
| `notice.failed` | в MVP не используется |
| `gateway.started` | считать все точки этого `gateway_id` offline, сверить по `GET /internal/connections` |

В MVP (push на точку) `Notice` и `UpdateAvailable` не используются: схема и очередь оставлены как запас на случай, если точке понадобится сигнал «заберите обновление» (например, нельзя открыть входящий порт); если не понадобятся — убрать вместе с `fleet.notify`. При использовании доставка `Notice` — at-least-once: точка дедуплицирует по `notice_id`. Запасной путь шлюза без RabbitMQ — HTTP: `POST /internal/notify` (JSON) и хук событий в Fleet Sync (JSON-представление `GatewayEvent`).

Вдобавок к `gateway.started` компонент периодически (по умолчанию раз в 30 секунд) сверяет присутствие через `/internal/connections`. Это восстанавливает состояние, если отдельное событие `point.online` или `point.offline` не дошло.

## 8. Шлюз ↔ точка: кадры WebSocket (Protobuf)

Схема — `proto/gateway_ws.proto`. Каждое WS-сообщение — ровно один **бинарный** кадр `Frame`. Текстовые кадры, не-protobuf и кадры без выбранного варианта шлюз отвергает ответом `Error(ERROR_CODE_BAD_MESSAGE)`, соединение не закрывает. Размер кадра — до 64 КБ (предложение).

| Вариант `Frame.body` | № | Направление | Поля |
|---|---|---|---|
| `hello` | 1 | точка → шлюз, первый кадр | `point_id`, `token`, `protocol_version` (сейчас 1) |
| `hello_ok` | 2 | шлюз → точка | `server_time_unix_ms`, `heartbeat_sec` |
| `ping` | 3 | шлюз → точка (heartbeat); точка может слать тоже | — |
| `pong` | 4 | ответ | — |
| `outbox_ready` | 5 | точка → шлюз | `count` |
| `update_available` | 6 | шлюз → точка (запас, в MVP не используется) | `kind` (строка), `version?`, `notice_id` |
| `error` | 7 | шлюз → точка | `code` (`ErrorCode`), `message` |

Коды `ErrorCode`: `AUTH_FAILED`, `BAD_MESSAGE`, `UNSUPPORTED_VERSION`, `INTERNAL`. После `Error` при рукопожатии шлюз закрывает соединение с кодом 1008.

Рукопожатие: первый кадр — `hello` в течение 10 с; версия не 1 → `UNSUPPORTED_VERSION`; неверный токен → `AUTH_FAILED`. Один `point_id` — одно соединение: новое вытесняет старое (старому — закрытие с кодом 4000). Тишина дольше трёх интервалов heartbeat — закрытие с кодом 4001.

Эволюция схемы: номера полей не переиспользуются; неизвестные поля и варианты `oneof` получатель игнорирует; новое добавляется под новыми номерами; несовместимое меняет `protocol_version`. `kind` — строка намеренно: состав значений в документах не зафиксирован.

Байтовые примеры для сверки со стороной .NET (проверены вручную, тег = `(номер << 3) | wire_type`):

| Кадр | Байты (hex) |
|---|---|
| `Frame{ping}` | `1a 00` |
| `Frame{pong}` | `22 00` |
| `Frame{outbox_ready{count=3}}` | `2a 02 08 03` |

C#-пространство имён в схеме: `Restaurant.Gateway.V1`.

## 9. DDL (миграция `gateway-ws`)

```sql
CREATE TABLE points (
    point_id               uuid        PRIMARY KEY,
    status                 varchar(16) NOT NULL DEFAULT 'active',
    point_token_hash       varchar(64) NOT NULL UNIQUE,
    vpn_ip                 varchar(45) NOT NULL,
    gateway_id             varchar(128) NOT NULL,
    is_online              boolean     NOT NULL DEFAULT false,
    last_online_at          timestamptz,
    delivery_lease_until   timestamptz,
    created_at              timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE inbox_events (
    event_id      uuid        PRIMARY KEY,
    point_id      uuid        NOT NULL REFERENCES points(point_id),
    event_type    varchar(100) NOT NULL,
    occurred_at   timestamptz NOT NULL,
    data          jsonb       NOT NULL,
    received_at   timestamptz NOT NULL DEFAULT now(),
    published_at  timestamptz
);
CREATE INDEX inbox_events_unpublished ON inbox_events (received_at) WHERE published_at IS NULL;

CREATE TABLE masterdata_messages (
    message_id  varchar(128) PRIMARY KEY,
    received_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE point_updates (
    update_id        bigserial   PRIMARY KEY,
    point_id         uuid        NOT NULL REFERENCES points(point_id),
    kind             varchar(32) NOT NULL,
    priority         smallint    NOT NULL,
    version          bigint,
    payload          jsonb       NOT NULL,
    created_at       timestamptz NOT NULL DEFAULT now(),
    attempts         integer     NOT NULL DEFAULT 0,
    next_attempt_at  timestamptz NOT NULL DEFAULT now(),
    last_error       text,
    acked_at         timestamptz,
    failed_at        timestamptz,
    source_message_id varchar(128) NOT NULL REFERENCES masterdata_messages(message_id),
    source_item_index smallint    NOT NULL,
    UNIQUE (source_message_id, point_id, source_item_index)
);
CREATE INDEX point_updates_due ON point_updates (next_attempt_at, point_id, priority, update_id)
    WHERE acked_at IS NULL AND failed_at IS NULL;
```

`push_token` в БД не хранится: Fleet Sync вычисляет `HMAC-SHA256(PUSH_SECRET, point_id)`; смена `PUSH_SECRET` потребует выдать точкам новые токены. `inbox_events` хранит событие целиком до успешной публикации и в течение срока дедупликации. Чистка: опубликованные `inbox_events` и терминальные (`acked_at` или `failed_at`) `point_updates` старше 30 дней (срок — предложение).

В текущей миграции gateway создаёт собственную минимальную таблицу `points`, а не изменяет таблицу из `fleet_sync_api.md`. Если в целевой общей БД уже есть таблица `points`, схему нужно согласовать до применения миграции.

## 10. Надёжность и безопасность

- Вверх: at-least-once от точки + дедупликация по `event_id` + подтверждение брокера до ответа 200. При сбое между подтверждением брокера и фиксацией `published_at` возможна повторная публикация; потребители идемпотентны по `message_id`.
- Вниз: at-least-once; доставленным обновление считается после ответа точки `applied` или `duplicate`; точка идемпотентна по `update_id`.
- Порядок вниз: одна доставка «в полёте» на точку, пакет применяется в порядке массива, права идут вне очереди. Порядок вверх: гарантируется в пределах пакета и очереди потребителя; если потребителям нужен порядок событий одной точки — нужен монотонный номер события в `OutboxСобытие` (открытый вопрос).
- Токены: `point_token` (точка → облако и `Hello` шлюза) — в БД хэш; `push_token` (облако → точка) — вычисляется, не хранится; на точке лежит в файле с правами 600; в логи не пишутся.
- Точка принимает вызовы только из VPN-подсети: слушатель привязан к адресу туннеля (10.8.0.x), а не к 0.0.0.0, файрвол закрывает остальное.
- Порты RabbitMQ (5672, 15672) наружу не публикуются, кроме отладочного стенда: точкам брокер не нужен.

## 11. Проверка на виртуалке

1. Создать запись точки через `POST /internal/points` с `X-Internal-Token` и адресом внутри `ALLOWED_POINT_NETS`; получить `point_token` и `push_token`. Адрес вне разрешённых сетей отклоняется. Это временный bootstrap-путь, пока выдача токенов не интегрирована в `/activate`.
2. `POST /outbox` с одним событием → 200 `accepted`; сообщение в `platform.events`.
3. Тот же запрос ещё раз → `duplicate`, в брокере второго сообщения нет.
4. Остановить RabbitMQ → `POST /outbox` → 503; запустить → повтор → `accepted`, в брокере одно сообщение.
5. Опубликовать в `platform.masterdata` обновление → строка в `point_updates` → воркер делает `POST /sync/v1/updates` на `vpn_ip` → `applied` → `acked_at` заполнен; повторный запуск воркера ничего не шлёт.
6. Повторить то же обновление с тем же `update_id` → точка отвечает `duplicate`.
7. Опубликовать права и мастер-данные подряд → права уходят первыми и отдельным пакетом.
8. Остановить клиент синхронизации на точке → попытки с нарастающей паузой, записи остаются; запустить → доставлено.
9. Выключить туннель → воркер не шлёт в пустоту; после `point.online` — немедленная попытка.
10. Точка отклоняет первое обновление пакета (`rejected`) → остальные `skipped`, алерт, порядок не нарушен.
11. Неверный `push_token` → 401; вызов не из VPN-подсети → 403.
12. Перезапуск шлюза → `gateway.started`, Fleet Sync сверил присутствие по `/internal/connections`.
13. Кадр WS с мусором или текстом → `Error(BAD_MESSAGE)`, соединение живо; `protocol_version = 2` → `UNSUPPORTED_VERSION`.
14. Байтовые примеры из п. 8 совпадают на стороне .NET.

## 12. Открытые вопросы

1. **Слушатель на точке:** порт и кто принимает `POST /sync/v1/updates` — Router App или отдельный слушатель клиента синхронизации (сторона Артёма); привязка к адресу туннеля.
2. **Транспорт на точку:** внутри WireGuard достаточно HTTP + `push_token` (предложение) или нужен HTTPS (сертификаты на адрес 10.8.0.x усложняют установку).
3. **Маршрут облако → точка:** из K8s до 10.8.0.0/24 через wg-хост (в `fleet_sync_api.md`, п. 7 описана обратная маршрутизация wg0 → кластер) и какой адрес источника увидит точка (при NAT на wg-хосте — 10.8.0.1). Для входящих вызовов важен `PersistentKeepalive` точки (сейчас 25 — подходит).
4. Названия типов событий точки (`type`), форматы `data` и `payload` — в документах не описаны.
5. Уже существующие обмены сервисов (в compose `order-service` и `booking-service` зависят от RabbitMQ): какие exchange и очереди они используют — привести п. 5 к ним.
6. Номер события для порядка (п. 10), лимиты и срок хранения dead-letter и `point_updates`.
7. Интеграция выдачи токенов с `/activate` из `fleet_sync_api.md`: пока используется внутренний `POST /internal/points`; проверка токена `gateway-ws` читает активную точку и хэш из PostgreSQL, legacy-токены из env оставлены для совместимости.
8. Числа по умолчанию (100 событий, 50 обновлений, 1 МБ, 64 КБ, график повторов, 10 с на `Hello`, 30 дней) — обсудить и зафиксировать.
