# Fleet Sync: канал синхронизации, RabbitMQ и формат сообщений шлюза

Статус: контракт point ↔ global. Дата: 13.12.2026. Редакция 3: бизнес-обмен точки с глобалом — Protobuf поверх WebSocket.
Основание: «Архитектура» (модуль «Синхронизация точек» / Fleet Sync), `fleet_sync_api.md`, `ws_gateway.md`, сводка документов из контекста чата.
Стиль как у `fleet_sync_api.md`; JSON — только ключи, без моков.

Потребители контракта: клиент синхронизации на точке (сторона Артёма), сервисы глобального контура, `gateway-ws`.

**Текущая реализация в этом репозитории:** Fleet Sync, PostgreSQL, RabbitMQ consumers и worker размещены внутри `gateway-ws`; отдельного Fleet Sync-контейнера нет. Клиент WebSocket на локальной точке реализуется отдельно и должен использовать этот контракт.

## 1. Назначение и границы

Описан контракт канала синхронизации после активации точки: события вверх (`ReceiveOutboxEvent`), мастер-данные и права вниз (`PushMasterDataUpdate`), топология RabbitMQ внутри облака и Protobuf WebSocket протокол между точкой и глобалом.

Не входит: подготовка и активация точки (`fleet_sync_api.md`), внутренности сервисов-потребителей событий, Локальный API-шлюз на точке (ASP.NET Core, отдельный модуль локального контура).

## 2. Опора на документы и что добавлено

Из «Архитектуры» и сводки документов:

- `OutboxСобытие(Id, Тип, Данные, Статус, ПопыткиОтправки)` на точке; `EnqueueOutboxEvent`; клиент точки повторно отправляет неподтверждённые пакеты по WebSocket;
- `ReceiveOutboxEvent(событие)`, `PushMasterDataUpdate(идТочки)` — методы Fleet Sync;
- RabbitMQ (AMQP, очередь событий) — хранилище глобального контура; **в локальном контуре брокера нет, точка к RabbitMQ не подключается**;
- BPMN 3.5: нет связи → буферная очередь с повторами; обновление прав применяется на терминалах немедленно, а не в общем ритме синхронизации.

Соответствие: `ReceiveOutboxEvent` → п. 4.1; `PushMasterDataUpdate` → п. 4.2 и п. 6.2.

**Не из документов (предложение):** пути и коды ошибок, DDL, лимиты, имена exchange/очередей/ключей, сервис `gateway-ws` и его роль, схема Protobuf, токены, график повторов и приоритеты доставки.

## 3. Общие соглашения

- Между локальной точкой и глобальным контуром используется WebSocket `/ws/v1`; каждое сообщение — один бинарный Protobuf `Frame`. WebSocket проверяется по `ALLOWED_NETS`.
- Protobuf — формат бизнес-данных и ACK в обе стороны: outbox events вверх, updates вниз. JSON остаётся только для внутренних/admin HTTP endpoints и внутренних RabbitMQ payloads, не для point ↔ global data plane.
- Время в Protobuf передаётся как Unix milliseconds UTC; идентификаторы событий — UUID в строковом виде.
- Аутентификация в обе стороны:
  - точка аутентифицируется один раз через `Hello(point_id, token, protocol_version=2)`; в БД хранится только хэш `point_token`;
  - обе стороны используют уже аутентифицированное WebSocket соединение для бизнес-кадров и ACK; отдельный `push_token` для доставки по WS не нужен.
  - В текущем `gateway-ws` токены выдаёт защищённый `POST /internal/points` с `X-Internal-Token`; этот endpoint — bootstrap API шлюза и не заменяет `/activate` из `fleet_sync_api.md`. Интеграция выдачи токенов в `/activate` пока не реализована.
  - При bootstrap `vpn_ip` должен входить в одну из сетей `ALLOWED_POINT_NETS`; иначе точка не регистрируется (`400 point_ip_not_allowed`). Исключение: `DEV_MODE=1` и пустой список сетей.
- Ошибки handshake возвращаются как Protobuf `Error`; ошибки и результаты приёма batch — в `OutboxBatchAck`.

## 4. Эндпоинты

### 4.1 `Frame{outbox_batch}` — приём событий (ReceiveOutboxEvent)

Вызов: клиент синхронизации на точке отправляет `OutboxBatch` по уже аутентифицированному WebSocket.

`point_id` берётся из WebSocket `Hello`; отдельный HTTP `Authorization` не передаётся. Пакет связывается по `batch_id`, событие дедуплицируется по `event_id`. Приём ограничен `ALLOWED_NETS`, числом событий и максимальным размером WebSocket кадра (64 КБ).

Кадр:

```text
Frame {
  outbox_batch {
    batch_id: "<uuid>"
    events: [{
      event_id: "<uuid>"
      type: "order.created"
      occurred_at_unix_ms: 1797180000000
      data: { ... }
    }]
  }
}
```

`data` — `google.protobuf.Struct`; `event_id` — ключ идемпотентности. События в пакете идут по времени создания, максимум 100 событий.

Ответный `Frame{outbox_batch_ack}`:

```text
OutboxBatchAck {
  batch_id: "<uuid>"
  results: [{ event_id: "<uuid>", status: ACCEPTED }]
  retryable: false
}
```

`ACCEPTED` означает, что событие сохранено и RabbitMQ подтвердил публикацию; `DUPLICATE` — событие уже было принято; `REJECTED` — повтор бесполезен. Если `retryable=true`, точка повторяет пакет с теми же `event_id`. Если сбой затронул всю пачку, `error_code` и `message` заполнены, а `results` могут быть пустыми.

Порядок обработки каждого события:

1. `INSERT INTO inbox_events … ON CONFLICT DO NOTHING`, сохранив тип, время и тело события (п. 9);
2. если запись новая или существует с `published_at IS NULL` — публикация в `platform.events` с подтверждением брокера (п. 5.1), затем `published_at = now()`;
3. если запись существует и опубликована — `duplicate`, повторной публикации нет.

ACK отправляется после broker confirm для всех принятых событий. Непубликованные строки повторно обрабатывает worker. Возможна повторная публикация, если процесс упал после broker confirm, но до фиксации `published_at`; потребители дедуплицируют по `message_id`.

### 4.2 `Frame{masterdata_batch}` — доставка обновлений на точку (PushMasterDataUpdate)

Вызов: Fleet Sync worker отправляет `MasterdataBatch` по WebSocket точки. `batch_id` коррелирует ответ; соединение уже аутентифицировано через `Hello`.

Клиент точки должен применить обновления идемпотентно по `update_id`, затем ответить `Frame{masterdata_batch_ack}`. При отсутствии ACK, разрыве соединения или ошибке пакет остаётся в очереди и будет повторён по retry-графику.

Обновление содержит `update_id`, `kind`, optional `version`, `priority`, `created_at_unix_ms` и `google.protobuf.Struct payload`. Права (`priority = 0`) идут перед мастер-данными (`priority = 10`).

```text
Frame{masterdata_batch {
  batch_id: "<uuid>"
  updates: [{ update_id: 42, kind: "rights", payload: { ... } }]
}}
```

```text
Frame{masterdata_batch_ack {
  batch_id: "<uuid>"
  results: [{ update_id: 42, status: APPLIED }]
}}
```

Статусы: `APPLIED`, `DUPLICATE`, `REJECTED` и `SKIPPED`. ACK содержит результат для каждого `update_id`. `APPLIED`/`DUPLICATE` помечаются доставленными; `REJECTED` — терминальная ошибка; `SKIPPED` повторяется позже.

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
точка                          gateway-ws / Fleet Sync       RabbitMQ          сервисы
  | OutboxBatch (Protobuf) -->| inbox_events insert          |                  |
  |                           |-- publish (confirm) -------->| platform.events  |
  |<-- OutboxBatchAck --------|                              |-- point.order ->|
  | пометить ack-события       |                              |                  |
```

`OutboxReady` остаётся необязательным сигналом присутствия/ожидания пакета. Фактическое содержимое и подтверждение идут отдельными Protobuf кадрами; при разрыве точка повторяет неподтверждённые события с прежними `event_id`.

### 6.2 Вниз

```text
сервис -> platform.masterdata -> Fleet Sync: point_updates (tx) -> ack брокеру
Fleet Sync (воркер) -- MasterdataBatch (Protobuf) --> точка по WebSocket
точка применяет (ApplyMasterDataUpdate) -> MasterdataBatchAck (Protobuf)
Fleet Sync: acked_at по applied и duplicate; rejected — алерт; skipped — повтор
```

Нет связи или ACK не получен: timeout → `attempts + 1`, `next_attempt_at` по графику; обновления остаются в `point_updates`. `point.online` запускает немедленную попытку (права первыми). Фактом обработки считается `MasterdataBatchAck`, а не само состояние сокета.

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

`Notice` и `UpdateAvailable` — только управляющий сигнал без payload обновления. Бизнес-данные всегда идут отдельным `MasterdataBatch` Protobuf кадром. Доставка `Notice` — at-least-once: точка дедуплицирует по `notice_id`. Запасной путь шлюза без RabbitMQ — внутренние HTTP endpoints `/internal/notify` (JSON) и `/internal/gateway/events` (JSON-представление `GatewayEvent`); они не являются point ↔ global data plane.

Вдобавок к `gateway.started` компонент периодически (по умолчанию раз в 30 секунд) сверяет присутствие через `/internal/connections`. Это восстанавливает состояние, если отдельное событие `point.online` или `point.offline` не дошло.

## 8. Шлюз ↔ точка: кадры WebSocket (Protobuf)

Схема — `proto/gateway_ws.proto`. Каждое WS-сообщение — ровно один **бинарный** кадр `Frame`. Текстовые кадры, не-protobuf и кадры без выбранного варианта шлюз отвергает ответом `Error(ERROR_CODE_BAD_MESSAGE)`, соединение не закрывает. Размер кадра — до 64 КБ (предложение).

| Вариант `Frame.body` | № | Направление | Поля |
|---|---|---|---|
| `hello` | 1 | точка → шлюз, первый кадр | `point_id`, `token`, `protocol_version` (сейчас 2) |
| `hello_ok` | 2 | шлюз → точка | `server_time_unix_ms`, `heartbeat_sec` |
| `ping` | 3 | шлюз → точка (heartbeat); точка может слать тоже | — |
| `pong` | 4 | ответ | — |
| `outbox_ready` | 5 | точка → шлюз | `count` |
| `update_available` | 6 | шлюз → точка (запас, в MVP не используется) | `kind` (строка), `version?`, `notice_id` |
| `error` | 7 | шлюз → точка | `code` (`ErrorCode`), `message` |
| `outbox_batch` | 8 | точка → шлюз | `batch_id`, `events[]` (`event_id`, `type`, Unix ms, `Struct data`) |
| `outbox_batch_ack` | 9 | шлюз → точка | результаты по event_id, `retryable`, ошибка batch |
| `masterdata_batch` | 10 | шлюз → точка | `batch_id`, `updates[]` (`update_id`, kind, version, priority, Unix ms, `Struct payload`) |
| `masterdata_batch_ack` | 11 | точка → шлюз | результаты `applied`, `duplicate`, `rejected` или `skipped` по update_id |

Коды `ErrorCode`: `AUTH_FAILED`, `BAD_MESSAGE`, `UNSUPPORTED_VERSION`, `INTERNAL`. После `Error` при рукопожатии шлюз закрывает соединение с кодом 1008.

Рукопожатие: первый кадр — `hello` в течение 10 с; версия не 2 → `UNSUPPORTED_VERSION`; неверный токен → `AUTH_FAILED`. Один `point_id` — одно соединение: новое вытесняет старое (старому — закрытие с кодом 4000). Тишина дольше трёх интервалов heartbeat — закрытие с кодом 4001.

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

Bootstrap API пока возвращает `push_token` для совместимости, но он не используется в новом point ↔ global data plane: после Protobuf `Hello` обе стороны передают обновления по аутентифицированному WebSocket. `inbox_events` хранит событие целиком до успешной публикации и в течение срока дедупликации. Чистка: опубликованные `inbox_events` и терминальные (`acked_at` или `failed_at`) `point_updates` старше 30 дней (срок — предложение).

В текущей миграции gateway создаёт собственную минимальную таблицу `points`, а не изменяет таблицу из `fleet_sync_api.md`. Если в целевой общей БД уже есть таблица `points`, схему нужно согласовать до применения миграции.

## 10. Надёжность и безопасность

- Вверх: at-least-once от точки + дедупликация по `event_id` + ACK после подтверждения брокера. При сбое между подтверждением брокера и фиксацией `published_at` возможна повторная публикация; потребители идемпотентны по `message_id`.
- Вниз: at-least-once; доставленным обновление считается после `MasterdataBatchAck` со статусом `APPLIED` или `DUPLICATE`; точка идемпотентна по `update_id`.
- Порядок вниз: одна доставка «в полёте» на точку, пакет применяется в порядке массива, права идут вне очереди. Порядок вверх: гарантируется в пределах пакета и очереди потребителя; если потребителям нужен порядок событий одной точки — нужен монотонный номер события в `OutboxСобытие` (открытый вопрос).
- Токен: `point_token` передаётся только в `Hello`; в БД хранится его хэш. После handshake отдельный `push_token` для WebSocket-кадров не используется.
- WebSocket handshake разрешён только из настроенной VPN-подсети; доступ к глобальному порту шлюза закрывается firewall для посторонних сетей.
- Порты RabbitMQ (5672, 15672) наружу не публикуются, кроме отладочного стенда: точкам брокер не нужен.

## 11. Проверка на виртуалке

1. Создать запись точки через `POST /internal/points` с `X-Internal-Token` и адресом внутри `ALLOWED_POINT_NETS`; получить `point_token`. `push_token` в новом протоколе не используется.
2. Подключиться к `/ws/v1` с `Hello(protocol_version=2)`, отправить `OutboxBatch` с одним событием → получить `OutboxBatchAck(accepted)`; сообщение появляется в `platform.events`.
3. Повторить событие с тем же `event_id` → получить `duplicate`, второй публикации в брокер нет.
4. Остановить RabbitMQ → `OutboxBatchAck(retryable=true)`; запустить брокер и повторить тот же batch → событие публикуется.
5. Опубликовать в `platform.masterdata` обновление → строка в `point_updates` → worker отправляет `MasterdataBatch` по WebSocket → точка отвечает `MasterdataBatchAck(applied)` → `acked_at` заполнен.
6. Повторить то же обновление с тем же `update_id` → точка отвечает `duplicate`.
7. Опубликовать права и мастер-данные подряд → права уходят первыми и отдельным пакетом.
8. Остановить клиент синхронизации на точке → попытки с нарастающей паузой, записи остаются; запустить → доставлено.
9. Выключить туннель → воркер не шлёт в пустоту; после `point.online` — немедленная попытка.
10. Точка отклоняет первое обновление пакета (`rejected`) → остальные `skipped`, алерт, порядок не нарушен.
11. Неверный `point_token` в `Hello` → `Error(AUTH_FAILED)`; подключение не из разрешённой VPN-подсети → WebSocket handshake отклонён.
12. Перезапуск шлюза → `gateway.started`, Fleet Sync сверил присутствие по `/internal/connections`.
13. Кадр WS с мусором или текстом → `Error(BAD_MESSAGE)`, соединение живо; `protocol_version = 2` → `UNSUPPORTED_VERSION`.
14. Байтовые примеры из п. 8 совпадают на стороне .NET.

### 11.1. Автотесты в репозитории

```bash
cd cloud-platform/services/gateway-ws
python tests/test_proto.py
python tests/test_offline.py
python -m unittest tests.test_fleet_sync_core
pip install -r requirements-test.txt
python -m unittest tests.test_integration -v    # нужен Docker
```

`tests/test_integration.py` поднимает `postgres:16-alpine` и `rabbitmq:4-management` через testcontainers, применяет Alembic-миграцию и проверяет: публикацию `OutboxBatch` в `platform.events`, дедупликацию `event_id`, приём `platform.masterdata` → `point_updates` → ACK → `acked_at`, дедупликацию `message_id`, а также недоступность брокера (событие остаётся с `published_at IS NULL` и публикуется reconciler'ом после восстановления). Без Docker тест помечается `skipped`.

## 12. Открытые вопросы

1. Названия типов событий точки (`type`), форматы `data` и `payload` — в документах не описаны.
2. Уже существующие обмены сервисов (в compose `order-service` и `booking-service` зависят от RabbitMQ): какие exchange и очереди они используют — привести п. 5 к ним.
3. Номер события для порядка, лимиты payload и срок хранения dead-letter и `point_updates`.
4. Интеграция выдачи токенов с `/activate` из `fleet_sync_api.md`: пока используется внутренний `POST /internal/points`; проверка токена `gateway-ws` читает активную точку и хэш из PostgreSQL, legacy-токены из env оставлены для совместимости.
8. Числа по умолчанию (100 событий/обновлений в batch, 64 КБ на Protobuf кадр, график повторов, 10 с на `Hello`, 30 дней) — обсудить и зафиксировать.
