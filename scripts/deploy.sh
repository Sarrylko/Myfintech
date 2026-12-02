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

rebuild_api=0; migrate=0; restart_api=0; rebuild_frontend=0; compose_up=0; rebuild_mcp=0; rebuild_ai=0; reload_proxy=0
has '^api/(requirements[^/]*\.txt|Dockerfile)$' && rebuild_api=1
has '^api/alembic/versions/' && migrate=1
has '^api/' && restart_api=1
# The frontend image bakes in everything under frontend/ (COPY . .) but only src/ and
# public/ are bind-mounted, so any top-level file (tailwind/postcss/tsconfig/next config,
# package.json, Dockerfile) needs a rebuild. The tsbuildinfo cache doesn't count.
grep -v '\.tsbuildinfo$' <<<"$changed" | grep -qE '^frontend/[^/]+$' && rebuild_frontend=1
has '^docker-compose\.yml$' && compose_up=1
has '^mcp/' && rebuild_mcp=1
has '^ai/(rag-api|ingest-worker)/' && rebuild_ai=1
has '^proxy/Caddyfile$' && reload_proxy=1

echo "Deploying $(git rev-parse --short "$old") -> $(git rev-parse --short "$new"):"
git log --oneline "$old..$new" | sed 's/^/  /'
echo "Plan: rebuild_api=$rebuild_api migrate=$migrate restart_api=$restart_api rebuild_frontend=$rebuild_frontend" \
     "compose_up=$compose_up rebuild_mcp=$rebuild_mcp rebuild_ai=$rebuild_ai reload_proxy=$reload_proxy"
[ "$DRY_RUN" = 1 ] && exit 0

# Test gate: push to a side branch (the live checkout doesn't change), run the test suite on
# the server against that code, and only go live if it passes. SKIP_TESTS=1 bypasses this
# for an emergency fix; say why in the commit.
if [ "${SKIP_TESTS:-0}" != 1 ]; then
  echo "Running tests on the server…"
  git push -q -f server main:refs/heads/candidate
  if ! ssh -n "$SERVER" "set -e; cd ~/$DIR; rm -rf /tmp/mft-candidate; git worktree prune;
        git worktree add -f --detach /tmp/mft-candidate candidate >/dev/null 2>&1;
        rc=0; bash /tmp/mft-candidate/scripts/test-remote.sh /tmp/mft-candidate || rc=\$?;
        git worktree remove --force /tmp/mft-candidate; exit \$rc"; then
    echo "Tests failed: nothing was deployed." >&2
    exit 1
  fi
else
  echo "SKIP_TESTS=1: deploying without running the tests." >&2
fi

git push server main

ssh -n "$SERVER" "MIGRATE=$migrate REBUILD_API=$rebuild_api REBUILD_FRONTEND=$rebuild_frontend   REBUILD_MCP=$rebuild_mcp REBUILD_AI=$rebuild_ai COMPOSE_UP=$compose_up RESTART_API=$restart_api RELOAD_PROXY=$reload_proxy   bash ~/$DIR/scripts/deploy-remote.sh"
