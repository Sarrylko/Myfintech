#!/usr/bin/env bash
# Server half of scripts/deploy.sh: runs on the home server after `git push server main`.
# Flags (env, 0/1): MIGRATE REBUILD_API REBUILD_FRONTEND REBUILD_MCP REBUILD_AI COMPOSE_UP RESTART_API RELOAD_PROXY
#
# Run it by path, never piped through `bash -s`: docker compose exec reads stdin and
# would swallow the rest of a piped script.
set -euo pipefail
cd "$(dirname "$0")/.."

# Services carry compose profiles; COMPOSE_PROFILES isn't set on the server
dc() { docker compose --profile "${COMPOSE_PROFILE:-default}" "$@"; }
on() { [ "${!1:-0}" = 1 ]; }

if on MIGRATE; then
  ts=$(date +%Y%m%d-%H%M%S); mkdir -p ~/myfintech-backups
  docker compose exec -T postgres pg_dump -U myfintech -Fc myfintech > ~/myfintech-backups/pre-deploy-$ts.dump </dev/null
  echo "DB backup: ~/myfintech-backups/pre-deploy-$ts.dump"
fi
if on REBUILD_API; then dc build api worker scheduler; fi
if on REBUILD_FRONTEND; then dc build frontend; fi
if on REBUILD_MCP; then dc build mcp; fi
if on REBUILD_AI; then dc build rag-api ingest-worker; fi
if on COMPOSE_UP || on REBUILD_API || on REBUILD_FRONTEND || on REBUILD_MCP || on REBUILD_AI; then dc up -d </dev/null; fi
if on MIGRATE; then
  docker compose exec -T api sh -c 'cd /app && PYTHONPATH=/app alembic upgrade head' </dev/null
fi
if on RESTART_API; then docker compose restart api worker scheduler; fi
# The Caddyfile is a single-file bind mount: git replaces the file on checkout, so a
# reload would re-read the old inode. Restart to remount it.
if on RELOAD_PROXY; then docker compose restart proxy; fi

for _ in $(seq 1 30); do
  if docker compose exec -T api python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8000/health').status==200 else 1)" </dev/null 2>/dev/null; then
    echo "API healthy."; exit 0
  fi
  sleep 2
done
echo "API did not become healthy: check docker compose logs --tail 50 api" >&2
exit 1
