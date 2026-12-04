#!/usr/bin/env bash
# Disposable PostgreSQL 17 server for CI only. Mnerys itself runs natively.
set -euo pipefail

if [[ -z "${GITHUB_ACTIONS:-}" ]]; then
  printf '%s\n' 'This harness is restricted to ephemeral GitHub Actions runners.' >&2
  exit 1
fi

name="mnerys-pg17-ci-${GITHUB_RUN_ID:-test}-${GITHUB_RUN_ATTEMPT:-1}"
secret="$(openssl rand -hex 24)"
printf '::add-mask::%s\n' "$secret"

cleanup() {
  docker rm --force "$name" >/dev/null 2>&1 || true
}
trap cleanup EXIT

# Bind to loopback only; discover it locally, never hardcode server addresses.
loopback="$(getent ahostsv4 localhost | awk 'NR == 1 {print $1}')"
if [[ -z "$loopback" ]]; then
  printf '%s\n' 'Unable to resolve local loopback address.' >&2
  exit 1
fi

docker run --detach --rm --name "$name" \
  --publish "${loopback}::5432" \
  --tmpfs /var/lib/postgresql/data:rw,size=384m \
  --env POSTGRES_DB=mnerys_test_ci \
  --env POSTGRES_USER=mnerys_test \
  --env "POSTGRES_PASSWORD=$secret" \
  postgres:17-alpine >/dev/null

port="$(docker port "$name" 5432/tcp | head -n 1 | awk -F: '{print $NF}')"
if ! [[ "$port" =~ ^[0-9]+$ ]]; then
  printf '%s\n' 'Could not resolve isolated PostgreSQL test port.' >&2
  exit 1
fi

ready=0
for _ in {1..60}; do
  if docker exec "$name" pg_isready -U mnerys_test -d mnerys_test_ci >/dev/null 2>&1; then
    ready=1
    break
  fi
  sleep 1
done
if [[ "$ready" != 1 ]]; then
  printf '%s\n' 'PostgreSQL 17 test server did not become ready.' >&2
  exit 1
fi

# No credentials are written to disk or printed into the workflow logs.
export MNERYS_TEST_POSTGRES_URL="postgresql+psycopg2://mnerys_test:${secret}@localhost:${port}/mnerys_test_ci"
# The migration preflight requires an empty target. Initialization and CRUD
# retain their own database so collection order cannot decide the result.
migration_role="mnerys_test_migration"
printf "CREATE ROLE %s LOGIN PASSWORD '%s';\n" "$migration_role" "$secret" | \
  docker exec -i "$name" psql -U mnerys_test -d postgres -v ON_ERROR_STOP=1 -q >/dev/null
docker exec "$name" psql -U mnerys_test -d postgres -v ON_ERROR_STOP=1 -q \
  -c "CREATE DATABASE ${migration_role} OWNER ${migration_role}" >/dev/null
export MNERYS_TEST_PG_MIGRATION_URL="postgresql+psycopg2://${migration_role}:${secret}@localhost:${port}/${migration_role}"
export ODYSSEUS_DATA_DIR="$RUNNER_TEMP/mnerys-pg17-tests"
python -m pytest -q tests/test_postgresql_support.py tests/test_sqlite_postgres_migration.py

# The direct-turn suite uses the inherited writers and must not share a
# database role or tables with the database tests above. The databases
# reside in this same disposable, loopback-bound CI container.
# Pipe the temporary credential through stdin, never into a command argument
# or logs. The harness's EXIT trap removes the entire container afterward.
printf "CREATE ROLE mnerys_m21_test LOGIN PASSWORD '%s';\\n" "$secret" | \
  docker exec -i "$name" psql -U mnerys_test -d postgres -v ON_ERROR_STOP=1 -q >/dev/null
docker exec "$name" psql -U mnerys_test -d postgres -v ON_ERROR_STOP=1 -q \
  -c "CREATE DATABASE mnerys_m21_isolated OWNER mnerys_m21_test" >/dev/null

# Keep the special test DSN distinct from DATABASE_URL and the application's
# configured primary database. The suite verifies role, database, loopback
# host and server major version before creating any tables.
export MNERYS_M21_PG_TEST_DSN="postgresql+psycopg2://mnerys_m21_test:${secret}@127.0.0.1:${port}/mnerys_m21_isolated"
python -m pytest -q \
  tests/test_mnerys_gateway_text_sqlite_integration.py \
  tests/test_mnerys_gateway_document_approvals.py

# Restore Gateway SQL and then rehearse a stopped application across its
# PostgreSQL database plus local data directory. Give each test an isolated
# source/target database pair. Never restore into its source.
for fixture in mnerys_m7_src mnerys_m7_dst mnerys_m7_app_src mnerys_m7_app_dst mnerys_m7_migration; do
  printf "CREATE ROLE %s LOGIN PASSWORD '%s';\n" "$fixture" "$secret" | \
    docker exec -i "$name" psql -U mnerys_test -d postgres -v ON_ERROR_STOP=1 -q >/dev/null
  docker exec "$name" psql -U mnerys_test -d postgres -v ON_ERROR_STOP=1 -q \
    -c "CREATE DATABASE ${fixture} OWNER ${fixture}" >/dev/null
done
export MNERYS_M7_PG_SOURCE_URL="postgresql+psycopg2://mnerys_m7_src:${secret}@127.0.0.1:${port}/mnerys_m7_src"
export MNERYS_M7_PG_TARGET_URL="postgresql+psycopg2://mnerys_m7_dst:${secret}@127.0.0.1:${port}/mnerys_m7_dst"
export MNERYS_M7_PG_APP_SOURCE_URL="postgresql+psycopg2://mnerys_m7_app_src:${secret}@127.0.0.1:${port}/mnerys_m7_app_src"
export MNERYS_M7_PG_APP_TARGET_URL="postgresql+psycopg2://mnerys_m7_app_dst:${secret}@127.0.0.1:${port}/mnerys_m7_app_dst"
export MNERYS_M7_PG_MIGRATION_URL="postgresql+psycopg2://mnerys_m7_migration:${secret}@127.0.0.1:${port}/mnerys_m7_migration"
export MNERYS_M7_PG_CI_CONTAINER="$name"
python -m pytest -q \
  tests/test_mnerys_pg17_restore_drill.py \
  tests/test_mnerys_pg17_native_recovery.py \
  tests/test_mnerys_sqlite_pg17_transition.py
