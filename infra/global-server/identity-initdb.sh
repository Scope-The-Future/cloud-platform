#!/bin/sh
set -eu
# Run only on a fresh PostgreSQL volume. The owner is provisioned by the image.
export IDENTITY_RUNTIME_PASSWORD="$(cat /run/secrets/identity_runtime_password)"
psql --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" -v ON_ERROR_STOP=1 <<'SQL'
\getenv runtime_password IDENTITY_RUNTIME_PASSWORD
CREATE ROLE identity_app LOGIN PASSWORD :'runtime_password';
SQL
unset IDENTITY_RUNTIME_PASSWORD
