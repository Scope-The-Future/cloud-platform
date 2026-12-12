# Identity infrastructure contract

This branch previously had no global-server compose. This file defines the identity
stack only; merge its identity services into a wider infrastructure stack as needed.

1. Copy `.env.example` to `.env` and set issuer/audience and the secrets directory.
2. Have the deployment secrets manager render the following files with restricted access:

| File | Value |
| --- | --- |
| `postgres-owner-password` | Password for the migration/bootstrap owner `identity_owner` |
| `postgres-runtime-password` | Password for the non-owner runtime role `identity_app` |
| `migration-database-url` | `postgresql://identity_owner:<encoded-password>@identity-db:5432/identity` |
| `runtime-database-url` | `postgresql://identity_app:<encoded-password>@identity-db:5432/identity` |
| `admin-password` | Initial administrator password, at least 16 characters |
| `key-encryption-key` | One stable Fernet key shared by all identity replicas; back up separately |
| `redis-password` | Redis password |
| `redis-url` | `redis://:<encoded-password>@identity-redis:6379/0` |
| `rabbitmq-password` | Password for RabbitMQ user `identity` |
| `rabbitmq-url` | `amqp://identity:<encoded-password>@identity-rabbitmq:5672/%2F` |

Passwords in URLs must be percent-encoded. Examples above are placeholders, not
credentials. No secrets manager credentials or actual secrets are stored in Git.
Docker Compose file secrets consume the manager's rendered files; Compose itself
is not a secrets manager. Other platforms can inject the corresponding environment
variables directly instead of using `_FILE`. Do not set both forms.

3. Run `docker compose up --build -d`. Health checks gate dependencies; the sequence
   is `identity-migrate` (Alembic + grants), `identity-bootstrap`, `identity-service`.
   Failure of either one-shot job prevents the application from starting. No schema
   creation or catalog seeding occurs in the application or bootstrap service.
4. For subsequent deployments, explicitly rerun the one-shot jobs before replacing
   the app: `docker compose run --rm identity-migrate`, then
   `docker compose run --rm identity-bootstrap`, then `docker compose up -d identity-service`.
   Build updated images before running these commands. Do not rely on an old exited
   one-shot container to migrate a newer release.

The initial PostgreSQL role script runs only for a fresh volume. Existing deployments
must provision `identity_app` separately; Alembic adopts legacy identity migration
markers without reseeding roles or deleting users. Runtime grants are reapplied after
migrations. The HTTP listener binds to localhost; publish through your gateway.
MFA enrollment is still required before privileged access.

This compose uses an internal Docker network. For external PostgreSQL, supply DSNs
with `sslmode=verify-full` and mount the CA/client certificate files at the paths used
by `sslrootcert`, `sslcert`, `sslkey` in both setup and runtime containers. Infra must
also provision durable consumer queues bound to the `identity` topic exchange with
routing key `identity.key.rotated`; unroutable events retry and eventually dead-letter.

JWKS cache keys are `jwks:{<issuer>}` (JSON) and `jwks-version:{<issuer>}` (ordering token),
both with 60-second TTL. Consumers should fall back to the JWKS endpoint on cache miss.
Alert on `Outbox event ... dead-lettered` logs or pending/dead-letter outbox age. After
fixing the cause, an operator may reset `attempts=0`, `dead_lettered_at=NULL`,
`lease_token=NULL`, `last_error=NULL`, `available_at=now()` for selected unpublished rows.
Delivery is at least once; consumers must deduplicate by event id.
