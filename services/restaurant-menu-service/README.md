# restaurant-menu-service: menu images

MVP-реализация хранения фото блюд для точек. Точка не общается с MinIO
напрямую: файл идёт по уже открытому Protobuf WebSocket в `gateway-ws`,
шлюз буферизует его и отправляет в этот сервис одним `PUT`.

## Поток

```text
Точка -> gateway-ws: DishImageUploadStart(requestId, dishId, imageKey, contentType, totalSize, sha256)
Точка -> gateway-ws: DishImageChunk(requestId, index=0..N, data <= 48 KiB)
Точка -> gateway-ws: DishImageUploadComplete(requestId)
gateway-ws -> menu-service: PUT /internal/v1/points/{pointId}/images/{imageKey}
menu-service -> MinIO: PutObject
menu-service -> Postgres: UPSERT menu_images(point_id, image_key)
menu-service -> gateway-ws: 200 {assetId, imageKey, dishId, contentType, sizeBytes, sha256, imageUrl}
gateway-ws -> Точка: DishImageUploadResult(...)
```

`imageKey` — внешний логический ключ точки (`<точка>_<блюдо>`, до 255
символов), а не ключ объекта в S3. Объект получает UUID-путь
`catalog/{catalog_id}/dishes/{dish_id}/assets/{asset_id}/original.{ext}`.
Поэтому переименование блюда не ломает файл, а повторная загрузка того же
`imageKey` создаёт новый объект и новый `assetId`.

Ключ может содержать `/`, например `seed/borsch.jpg`; пустые сегменты,
обратные слеши и `..` запрещены. Если привязки для точки нет, существующие
объекты в `seed/` считаются общими тестовыми изображениями и доступны всем
точкам. Для остальных ключей по-прежнему требуется привязка в `menu_images`.
Не размещайте приватные объекты в `seed/`.

Кадр WebSocket ограничен 64 KiB, поэтому чанк не больше 48 KiB. Максимум
файла по умолчанию — 10 MiB (`IMAGE_UPLOAD_MAX_BYTES` в шлюзе,
`MINIO_MAX_UPLOAD_BYTES` в меню-сервисе).

## HTTP API

Все `/internal/*` требуют `X-Internal-Token`.

| Метод | Путь | Назначение |
|---|---|---|
| `PUT` | `/internal/v1/points/{point_id}/images/{image_key}` | загрузка/замена файла; тело — сырые байты, `Content-Type` — `image/jpeg\|png\|webp`, `X-Dish-Id` — UUID блюда |
| `GET` | `/internal/v1/points/{point_id}/images/{image_key}` | метаданные + presigned URL |
| `POST` | `/internal/v1/menu/assets/resolve` | батч по `pointId` + `imageKeys` (до 200), возвращает `urls` и `missing` |
| `DELETE` | `/internal/v1/points/{point_id}/images/{image_key}` | удалить привязку и объект |
| `PUT` | `/internal/v1/points/{point_id}/menu` | сохранить `MenuSnapshot` точки |
| `GET` | `/api/v1/points/{point_id}/menu` | меню точки с presigned `image_url` |
| `GET` | `/healthz` | liveness |
| `GET` | `/readyz` | Postgres + MinIO bucket |

Ошибки имеют вид `{"error_code": "...", "message": "..."}`. Основные коды:
`invalid_request`, `invalid_content_type`, `invalid_magic_bytes`,
`content_type_mismatch`, `checksum_mismatch`, `too_large`,
`image_key_conflict`, `asset_not_found`, `storage_unavailable`,
`unauthorized`.

## Конфигурация

| Переменная | По умолчанию | Комментарий |
|---|---|---|
| `DATABASE_URL` | `postgresql+asyncpg://postgres:postgres@localhost:5432/restaurant` | та же БД, таблица `menu_images` |
| `INTERNAL_TOKEN` | — | обязателен вне `DEV_MODE=1`; тот же токен в `gateway-ws` |
| `DEV_MODE` | `0` | `1` отключает обязательность токена |
| `MINIO_ENDPOINT` | `http://localhost:9000` | внутренний адрес для `put/delete/head` |
| `MINIO_PUBLIC_ENDPOINT` | `MINIO_ENDPOINT` | внешний адрес для presigned URL (`https://storage.example`) |
| `MINIO_ACCESS_KEY` / `MINIO_SECRET_KEY` | — | service account приложения, не root |
| `MINIO_BUCKET` | `menu-assets` | bucket должен существовать и быть приватным |
| `MINIO_REGION` | `us-east-1` | |
| `MINIO_PRESIGN_TTL_SECONDS` | `900` | 60..3600 |
| `MINIO_MAX_UPLOAD_BYTES` | `10485760` | должен совпадать с лимитом шлюза |
| `MENU_CATALOG_ID` | UUID по умолчанию | каталог, в который пишутся объекты |
| `REDIS_URL` | — | `redis://redis:6379/0`; пусто — кэш меню выключен |
| `MENU_CACHE_TTL_SECONDS` | `300` | 1..3600; фактический TTL не больше presign TTL с запасом |

Presigned URL подписывается **публичным** клиентом с `addressing_style=path`.
Если подписать внутренним адресом `minio:9000`, ссылка не откроется снаружи.

## Кэш меню в Redis

`GET /api/v1/points/{point_id}/menu` кэшируется в Redis по ключу
`restaurant-menu:point:{point_id}`. Хранится готовый ответ вместе с
presigned URL; TTL ограничен так, чтобы ссылка в кэше не истекала раньше
записи. Кэш инвалидируется при сохранении нового `MenuSnapshot` и при
загрузке, замене или удалении фото блюда. Если Redis недоступен, сервис
работает напрямую с PostgreSQL (fail-open); при пустом `REDIS_URL` кэш
выключен.

## Запуск

```bash
alembic upgrade head
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Dockerfile делает `alembic upgrade head` сам.

## Тесты

```bash
python -m pytest -q
```

Тесты не требуют Postgres, MinIO и Redis: storage, repository и кэш
подменяются in-memory реализациями, проверяются валидация magic bytes,
лимиты, идемпотентная замена объекта, батч-resolve, кэширование меню,
инвалидация и fail-open при недоступном Redis.

## Ограничения MVP

- нет ресайза и thumbnails; хранится только `original.*`;
- нет дедупликации по `sha256` между блюдами;
- нет админского UI: загрузка инициируется точкой через WebSocket;
- `menus.assets_version` из общего плана пока не реализован — клиент может
  сравнивать `assetId`/`sha256` в ответе меню, когда появится сам endpoint меню.
