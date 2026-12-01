#!/usr/bin/env bash
# Deploy the committed `main` branch to the home server over the LAN.
#
#   scripts/deploy.sh            # push main, then migrate / rebuild / restart only what changed
#   scripts/deploy.sh --dry-run  # show what would change, touch nothing
#
# The server repo has receive.denyCurrentBranch=updateInstead, so the push
# updates its working tree directly — and is refused if anyone edited files
# on the server. Fix that by committing the change here instead.
#
# One-time setup on this PC:
#   git remote add server ssh://sarvjeet@192.168.1.174/home/sarvjeet/myfintech
set -euo pipefail

SERVER="${DEPLOY_SERVER:-sarvjeet@192.168.1.174}"
DIR="${DEPLOY_DIR:-myfintech}"
DRY_RUN=0
[ "${1:-}" = "--dry-run" ] && DRY_RUN=1

cd "$(git rev-parse --show-toplevel)"

branch=$(git rev-parse --abbrev-ref HEAD)
if [ "$branch" != "main" ]; then
  echo "Deploys go from main (you are on $branch)." >&2
  exit 1
fi
if ! git diff --quiet || ! git diff --cached --quiet; then
  echo "Note: uncommitted local changes are NOT deployed (only commits are)."
fi

old=$(ssh "$SERVER" "git -C $DIR rev-parse HEAD")
new=$(git rev-parse HEAD)
if [ "$old" = "$new" ]; then
  echo "Server already at $(git log --oneline -1)."
  exit 0
fi
if ! git merge-base --is-ancestor "$old" "$new"; then
  echo "Server HEAD $old is not an ancestor of local main. Pull/merge first." >&2
  exit 1
fi

changed=$(git diff --name-only "$old" "$new")
has() { grep -qE "$1" <<<"$changed"; }

rebuild_api=0; migrate=0; restart_api=0; rebuild_frontend=0; compose_up=0
has '^api/(requirements[^/]*\.txt|Dockerfile)$' && rebuild_api=1
has '^api/alembic/versions/' && migrate=1
has '^api/' && restart_api=1
has '^frontend/(package(-lock)?\.json|Dockerfile|next\.config\.js)$' && rebuild_frontend=1
has '^docker-compose\.yml$' && compose_up=1

echo "Deploying $(git rev-parse --short "$old") -> $(git rev-parse --short "$new"):"
git log --oneline "$old..$new" | sed 's/^/  /'
echo "Plan: rebuild_api=$rebuild_api migrate=$migrate restart_api=$restart_api rebuild_frontend=$rebuild_frontend compose_up=$compose_up"
[ "$DRY_RUN" = 1 ] && exit 0

git push server main

ssh "$SERVER" REBUILD_API=$rebuild_api MIGRATE=$migrate RESTART_API=$restart_api \
  REBUILD_FRONTEND=$rebuild_frontend COMPOSE_UP=$compose_up DIR="$DIR" bash -s <<'REMOTE'
set -euo pipefail
cd ~/"$DIR"
if [ "$MIGRATE" = 1 ]; then
  ts=$(date +%Y%m%d-%H%M%S); mkdir -p ~/myfintech-backups
  docker compose exec -T postgres pg_dump -U myfintech -Fc myfintech > ~/myfintech-backups/pre-deploy-$ts.dump
  echo "DB backup: ~/myfintech-backups/pre-deploy-$ts.dump"
fi
[ "$REBUILD_API" = 1 ] && docker compose build api worker scheduler
[ "$REBUILD_FRONTEND" = 1 ] && docker compose build frontend
if [ "$COMPOSE_UP" = 1 ] || [ "$REBUILD_API" = 1 ] || [ "$REBUILD_FRONTEND" = 1 ]; then
  docker compose up -d
fi
[ "$MIGRATE" = 1 ] && docker compose exec -T api sh -c 'cd /app && PYTHONPATH=/app alembic upgrade head'
[ "$RESTART_API" = 1 ] && docker compose restart api worker scheduler
for i in $(seq 1 30); do
  if docker compose exec -T api python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8000/health').status==200 else 1)" 2>/dev/null; then
    echo "API healthy."; exit 0
  fi
  sleep 2
done
echo "API did not become healthy — check: docker compose logs --tail 50 api" >&2
exit 1
REMOTE
