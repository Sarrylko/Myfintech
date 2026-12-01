#!/usr/bin/env bash
# Golden document set: re-read the household's approved documents with the local model and
# compare with their approved readings. Run after changing the local model or the intake code.
#   scripts/golden.sh            # check (needs the GPU PC on)
#   scripts/golden.sh record     # save the current approved readings as the expected answers
# The documents and expected answers stay on the home server; nothing is copied here.
set -euo pipefail
SERVER="${DEPLOY_SERVER:-sarvjeet@192.168.1.174}"
DIR="${DEPLOY_DIR:-myfintech}"
ssh -n "$SERVER" "cd ~/$DIR && docker compose --profile default exec -T -w /app -e PYTHONPATH=/app api \
  python -m app.services.golden ${1:-check} </dev/null 2>&1 | grep -vE ' (INFO|WARNING) |^(INFO|WARNING)|sqlalchemy|^\s*$|level=warning'"
