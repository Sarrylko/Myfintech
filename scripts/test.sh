#!/usr/bin/env bash
# Run the API tests on the home server against the committed `main`, without deploying.
#   scripts/test.sh
set -euo pipefail
SERVER="${DEPLOY_SERVER:-sarvjeet@192.168.1.174}"
DIR="${DEPLOY_DIR:-myfintech}"
cd "$(git rev-parse --show-toplevel)"
git push -q -f server HEAD:refs/heads/candidate
ssh -n "$SERVER" "set -e; cd ~/$DIR; rm -rf /tmp/mft-candidate; git worktree prune;
  git worktree add -f --detach /tmp/mft-candidate candidate >/dev/null 2>&1;
  rc=0; bash /tmp/mft-candidate/scripts/test-remote.sh /tmp/mft-candidate || rc=\$?;
  git worktree remove --force /tmp/mft-candidate; exit \$rc"
