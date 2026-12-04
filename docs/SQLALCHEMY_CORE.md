# Core-принципы работы с SQLAlchemy

Этот документ описывает единые правила работы с SQLAlchemy во всех сервисах проекта.
Gateway-сервис является основным примером асинхронной реализации.

## 1. Общие правила

1. Все сервисы работают с PostgreSQL через SQLAlchemy.
2. Все новые сервисы используют асинхронный API:
   - `AsyncEngine`;
   - `AsyncSession`;
   - `async_sessionmaker`;
   - асинхронные методы сервисов и репозиториев.
3. Прямой `asyncpg` в HTTP-коде и сервисном слое использовать запрещено.
4. SQLAlchemy-запросы должны находиться в репозиториях или явно выделенных database-модулях.
5. Бизнес-логика не должна работать с SQLAlchemy-сессиями напрямую.
6. Названия моделей и таблиц должны соответствовать предметной области.

## 2. Структура модуля БД

Рекомендуемая структура для каждого Python-сервиса:

```text
app/
├── db/
│   ├── __init__.py
│   ├── database.py
│   └── models.py
├── infrastructure/
│   └── repositories.py
├── core/
│   └── service.py
└── api/
    ├── routes.py
    └── schemas.py
```

Назначение слоёв:

- `api` — HTTP-маршруты и Pydantic-схемы.
- `core` — бизнес-правила и orchestration use-case.
- `db` — engine, сессии и ORM-модели.
- `infrastructure` — репозитории и интеграции с внешними системами.

Зависимости направлены в сторону инфраструктуры или базы только внутри этих слоёв.
Маршрут не должен содержать SQL-запросы, транзакционную бизнес-логику и обращения к модели базы напрямую.

## 3. Engine и сессии

Engine создаётся один раз при импортировании приложения:

```python
from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

engine = create_async_engine(DATABASE_URL, pool_pre_ping=True)

session_factory = async_sessionmaker(
    engine,
    expire_on_commit=False,
    class_=AsyncSession,
)
```

Для каждого HTTP-запроса создаётся отдельная сессия:

```python
async def get_database_session() -> AsyncIterator[AsyncSession]:
    async with session_factory() as session:
        yield session
```

Сессия передаётся в эндпоинт через FastAPI dependency:

```python
async def create_point(
    body: PointCreateRequest,
    session: AsyncSession = Depends(get_database_session),
) -> PointCreateResponse:
    return await PointService(session).create_point(body.name, body.address)
```

Правила:

- не создавать engine внутри каждого запроса;
- не использовать одну сессия для параллельных задач;
- не передавать ORM-сущность между разными сессиями;
- закрывать engine в lifespan-приложения через `engine.dispose()`;
- не читать и не менять данные вне активной сессии.

## 4. URL базы данных

В переменных окружения используется стандартный PostgreSQL URL:

```text
postgresql://user:password@postgres:5432/database
```

Для асинхронного SQLAlchemy URL преобразуется к драйверу `asyncpg`:

```text
postgresql+asyncpg://user:password@postgres:5432/database
```

Пароль и другие секреты передаются только через переменные окружения.
Они не должны попадать в исходный код и Dockerfile.

## 5. ORM-модели

Все ORM-модели наследуются от общего декларативного класса:

```python
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    pass
```

Модель описывает таблицу с помощью `__tablename__`, аннотаций `Mapped` и `mapped_column`:

```python
from sqlalchemy import String
from sqlalchemy.orm import Mapped, mapped_column


class Point(Base):
    __tablename__ = "points"

    point_id: Mapped[UUID] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
```

Требования к моделям:

- Python-имя класса в `PascalCase`;
- имя таблицы в `snake_case`;
- поля описываются аннотациями `Mapped`;
- обязательно указываются ограничения `nullable`, `unique`, foreign keys и check constraints;
- временные поля имеют timezone-информацию;
- первичный ключ определяется явно;
- миграционные изменения не выполняются ручной правкой рабочей базы.

## 6. Репозитории

В репозитории размещаются запросы к конкретной сущности:

```python
class PointRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_for_update(self, point_id: UUID) -> Point | None:
        result = await self._session.execute(
            select(Point)
            .where(Point.point_id == point_id)
            .with_for_update()
        )
        return result.scalar_one_or_none()
```

Репозиторий может преобразовывать нарушения уникальности в доменную или API-ошибку.
Сам HTTP-код не должен зависеть от конкретных ошибок драйвера базы.

Правила репозитория:

- все методы асинхронные;
- название метода описывает действие предметной области;
- запросы к нескольким сущностям не смешиваются без явной необходимости;
- блокирующие операции выполняются через `with_for_update()`;
- репозиторий не обрабатывает `Request`, `Response` или HTTP-маршруты.

## 7. Сервисный слой

Сервисный слой реализует use-case и координирует репозитории и внешние адаптеры:

```python
class PointService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._repository = PointRepository(session)

    async def create_point(self, name: str, address: str) -> dict[str, str]:
        ...
```

Сервис должен:

- проверять доменные состояния;
- выполнять бизнес-правила;
- управлять транзакциями;
- вызывать WireGuard или HTTP-клиенты;
- возвращать DTO или словарь ответа API;
- преобразовывать низкоуровневые ситуации в доменные ошибки.

Маршруты FastAPI должны оставаться тонкими:

1. принять Pydantic-модель;
2. получить сессию;
3. вызвать сервис;
4. вернуть response-модель или словарь.

## 8. Транзакции

Транзакция явно ограничивается границами use-case:

```python
async with session.begin():
    point = await repository.get_for_update(point_id)
    point.status = "active"
```

Правила:

- чтение и последующее изменение выполняются в одной транзакции;
- конфликтующие изменения блокируются через `with_for_update()`;
- при исключении выполняется rollback;
- commit выполняется один раз после успешного завершения use-case;
- внешний вызов не должен выполняться внутри транзакции без необходимости;
- при вызове внешнего сервиса возможны компенсирующие действия или внешний retry.

Для параллельной выдачи уникального ресурса используется PostgreSQL-level блокировка,
например advisory lock или уникальный constraint. Весь массив по одному ресурсу не должен
выделяться несколькими конкурентными запросами.

## 9. Названия и типы

Для Python-кода используются:

- `snake_case` — переменные, поля и функции;
- `PascalCase` — классы;
- `UPPER_SNAKE_CASE` — константы;
- аннотации типов для публичных и protected методов;
- Pydantic-модели для всех входящих и выходящих HTTP-тел;
- аннотация `Mapped` для всех ORM-полей.

Примеры:

```python
async def issue_code(point_id: str, ttl_hours: int | None) -> dict[str, str]:
    ...


class PointRepository:
    ...


CODE_TTL_DEFAULT_H = 48
```

Функции с неоднозначной логикой должны иметь краткий docstring.
Сложный механизм блокировки или восстановление состояния должен сопровождаться комментарием.

## 10. Ошибки БД

Нельзя игнорировать или маскировать SQLAlchemy и PostgreSQL-исключения.

- `IntegrityError` преобразуется в понятный API-код;
- `NoResultFound` обрабатывается через явную проверку или `scalar_one_or_none`;
- ошибка базы не должна раскрывать SQL, параметры или пароль;
- `timeout`, `connection`, `deadlock` могут быть частью безопасной внешней обработки;
- транзакция должна откатываться при исключении.

Пример:

```python
try:
    await session.flush()
except IntegrityError as error:
    raise ApiError(
        409,
        "already_exists",
        "запись с такими данными уже существует",
    ) from error
```

## 11. Raw SQL

Raw SQL допустим только когда ORM не обеспечивает необходимую операцию:

- `pg_advisory_xact_lock`;
- PostgreSQL-специфичные выражения;
- короткие миграционные или reconcile-запросы;
- узконаправленные отчётные выборки.

Raw SQL выполняется через SQLAlchemy `text()`:

```python
await session.execute(
    text("SELECT pg_advisory_xact_lock(:lock)"),
    {"lock": 8100},
)
```

Не использовать конкатенацию строк для SQL с данными пользователя.
Всегда использовать привязанные параметры.

## 12. Миграции

В production-среде изменения схемы должны выполняться через миграции, например Alembic.

Запрещено запускать destructive migration при старте сервиса в production.
Миграции должны включаться в отдельный job или последовательность deployment.

Для Gateway MVP допустимо создавать таблицы при старте через ORM metadata:

```python
async with engine.begin() as connection:
    await connection.run_sync(Base.metadata.create_all)
```

Это временное упрощение для локальной разработки.
При переводе системы в production переход на Alembic обязательен.

## 13. FastAPI lifecycle

Через lifespan:

- создается engine;
- выполняется инициализация схемы только для допустимых окружений;
- запускаются фоновые reconcile-задачи;
- закрывается engine;
- отменяются фоновые задачи.

Не запускать reconcile-loop при импорте модуля вне lifespan.
Не создавать engine или сессии на уровне обработчика, если уже есть dependency или shared component.

## 14. Тестирование

Тесты базы разделяются на два уровня:

1. Чистая бизнес-логика без базы — unit-тесты core-функций.
2. Репозитории и use-case с тестовой PostgreSQL-базой — integration-тесты.

Для integration-тестов:

- используется отдельная тестовая база;
- тестовые данные очищаются после каждого теста;
- не используется production-база;
- проверяются rollback, уникальность и блокировка;
- HTTP-тесты используют изолированную FastAPI dependency override.

## 15. Контроль перед merge

Перед добавлением изменения в сервис нужно проверить:

1. Нет ли SQL-запросов в маршрутных функциях.
2. Нет ли прямого `asyncpg` в сервисном слое.
3. Есть ли аннотации типов у новых методов.
4. Добавлены ли Pydantic-схемы для request и response.
5. Работает ли rollback при исключении.
6. Защищён ли конкурентный сценарий блокировкой или unique constraint.
7. Нет ли секретов в URL или исходниках.
8. Добавлены ли unit или integration-тесты для нового поведения.
