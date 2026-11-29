# Identity key infrastructure

Requires PostgreSQL 16+, Redis and RabbitMQ. Apply db/migrations/001_identity.sql and 002_roles.sql before starting. The application uses schema identity and never creates tables on startup. Provision the runtime role using db/grants.sql. Install requirements.txt, copy .env.example to .env and replace all connection settings and secrets.

```sh
uvicorn app.main:app --env-file .env --host 0.0.0.0 --port 8000
```

Generate KEY_ENCRYPTION_KEY with `python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'`.
KEY_ENCRYPTION_ID identifies this secret version; all replicas must use the same secret and issuer. Keep the encryption secret stable and back it up separately. Changing it requires re-encrypting stored keys; this implementation accepts one secret at a time.

Startup creates RSA-2048 only if no current key exists for JWT_ISSUER. PostgreSQL advisory locks and a unique index prevent concurrent generation. Private PKCS8 is encrypted with Fernet. Existing unarchived keys must decrypt successfully or startup fails.

GET /.well-known/jwks.json returns current and unexpired previous public keys. It never exposes private material. Expired keys are marked archived and filtered out. Grace period is KEY_GRACE_DAYS (default 7); choose it to exceed maximum access lifetime and clock skew.

POST /admin/keys/rotate requires an RS256 access JWT with typ=at+jwt, matching JWT_ISSUER and JWT_AUDIENCE and sub/sid/jti/iat/exp. The endpoint checks the live user, session, auth_version, assignment, sysadmin role, keys:rotate permission, MFA timestamp and token revocation in PostgreSQL. KEY_ADMIN_TOKEN is no longer supported. A successful rotation creates a new key, outbox event and audit record atomically, and returns publication=queued. Each call rotates again; do not automatically retry an ambiguous response.

Login/token issuance and MFA enrollment are separate unfinished service features. Bootstrap creates an admin account but does not create a ready-to-use authenticated session. Do not fake MFA/session rows in production to bypass this prerequisite.

Every 10 seconds a background worker updates Redis jwks:current (JWKS shape, TTL 60 seconds) and publishes pending identity.key.rotated events to durable topic exchange identity. Each subscriber must provision its own durable queue bound to routing key identity.key.rotated. Mandatory publishing and publisher confirms prevent marking unroutable messages delivered. An absent binding causes retries. Event payload includes id, type, kid, previous_kid, occurred_at; consumers deduplicate by id. Delivery is at least once, with retries after failure. The outbox filter excludes other event types.

Redis failure postpones Rabbit publication so invalidation follows cache refresh. HTTP remains usable. Broker calls have timeouts; publication and rotation use the same advisory lock to prevent older snapshots overwriting newer ones. Monitor logs, pending outbox age and Redis availability. The Redis key assumes one issuer per dedicated Redis database. Consumers must handle expiry/cache misses and refresh through HTTP.

## Validation

```sh
# EMPTY disposable DB with migrations 001 and 002 applied:
TEST_DATABASE_URL=postgresql://... python -m unittest discover -s tests -v
```

Tests cover initialization concurrency, rotation, public grace period, private-key encryption and archive/outbox behavior. This run requires an empty key/outbox catalog and is not safe for production data. Runtime integration has not yet been executed in the current environment: local initdb is blocked by shared-memory permissions and Python service dependencies are absent. Syntax compilation and git diff --check pass. Rabbit/Redis and authorization end-to-end tests remain required before deployment.

Existing prototype public.identity_keys/public.identity_key_outbox are not automatically migrated. If populated, migrate their data preserving kid before starting this implementation; do not silently discard old keys.
