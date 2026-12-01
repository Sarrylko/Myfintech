#!/usr/bin/env bash
# Run the API test suite on the home server against a checkout of the code to test.
#
#   bash scripts/test-remote.sh /path/to/checkout
#
# Builds the API image from that checkout (cached, so fast when requirements haven't changed),
# then runs pytest in a throwaway container on the private network against a separate
# `myfintech_test` database (created and migrated here; real data is never touched). The
# container gets the running API's environment with the database URLs swapped for the test one.
# Exit code is pytest's. Used by scripts/deploy.sh before anything goes live.
set -euo pipefail
CAND="$(cd "${1:?checkout path}" && pwd)"
cd "${LIVE_DIR:-$HOME/myfintech}"     # the live checkout: its docker compose project and .env

dc() { docker compose --profile default "$@"; }

echo "Building the test image…"
docker build -q -t myfintech-api-test --target development "$CAND/api" >/dev/null

envf=$(mktemp)
trap 'rm -f "$envf"' EXIT
chmod 600 "$envf"
dc exec -T api env </dev/null | grep -E '^[A-Z][A-Z0-9_]*=' | grep -vE '^(HOSTNAME|HOME|PATH)=' > "$envf"

live=$(grep '^DATABASE_URL=' "$envf" | cut -d= -f2-)
db_name="${live##*/}"
test_url="${live%/*}/${db_name}_test"
test_sync="$(grep '^DATABASE_URL_SYNC=' "$envf" | cut -d= -f2- | sed "s#/${db_name}\$#/${db_name}_test#")"
[ "${test_url##*/}" = "${db_name}_test" ] || { echo "Couldn't work out the test database URL" >&2; exit 2; }

dc exec -T postgres psql -U myfintech -d postgres -tAc \
  "select 1 from pg_database where datname = '${db_name}_test'" </dev/null | grep -q 1 \
  || dc exec -T postgres psql -U myfintech -d postgres -c "create database ${db_name}_test" </dev/null >/dev/null

docker run --rm --network myfintech_private --env-file "$envf" \
  -e DATABASE_URL="$test_url" -e DATABASE_URL_SYNC="$test_sync" -e TEST_DATABASE_URL="$test_url" \
  -e PYTHONPATH=/app -v "$CAND/api:/app" -w /app \
  --user "$(id -u):$(id -g)" -e HOME=/tmp -e PYTHONDONTWRITEBYTECODE=1 myfintech-api-test \
  sh -c 'alembic upgrade head >/dev/null && python -m pytest -q -p no:cacheprovider' </dev/null
