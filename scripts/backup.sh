#!/usr/bin/env bash
# --- MyFintech Daily Backup ---------------------------------------------------
# The app runs on the home Linux box (sarvjeet-ubuntu, 192.168.1.174). This runs on the Windows PC, which can reach the
# NAS: it dumps the database over SSH and saves it, with the .env, to
#   \\HomeNAS\Finance\Finance\<YYYY>\<MM>\<DD>\myfintech_<YYYY-MM-DD>_v<N>.dump  (+ .env)
# N is the next free number that day, so a second run never overwrites the first. Nothing is ever deleted.
# Run manually or via Windows Task Scheduler (scripts\backup.bat).
#
# Restore (on the Linux box):
#   docker exec -i myfintech-postgres-1 pg_restore -U myfintech -d myfintech --clean --if-exists < myfintech_<date>_v<N>.dump
# -----------------------------------------------------------------------------

set -euo pipefail
export PATH="/usr/bin:/mingw64/bin:$PATH"   # Task Scheduler starts Git's bash.exe without its own tools (date, ssh) on PATH

HOST="sarvjeet@192.168.1.174"
CONTAINER="myfintech-postgres-1"
DB_USER="myfintech"
DB_NAME="myfintech"
REMOTE_ENV="~/myfintech/.env"
NAS_ROOT="//HomeNAS/Finance/Finance"
TRIES=6            # the Linux box may be asleep or booting: try 6 times,
WAIT_SECONDS=600   # 10 minutes apart, before giving up
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=15 -o ServerAliveInterval=30)

DAY=$(date +%Y-%m-%d)
DEST="$NAS_ROOT/$(date +%Y)/$(date +%m)/$(date +%d)"
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

echo "------------------------------------------"
echo " MyFintech Backup  -  $(date '+%Y-%m-%d %H:%M:%S')"
echo "------------------------------------------"

# -- 1. Reach the Linux box ----------------------------------------------------
for i in $(seq 1 "$TRIES"); do
    if "${SSH[@]}" "$HOST" "docker inspect -f '{{.State.Running}}' $CONTAINER" 2>/dev/null | grep -q true; then
        break
    fi
    if [ "$i" -eq "$TRIES" ]; then
        echo "ERROR: $HOST or its $CONTAINER container not reachable after $TRIES tries"; exit 1
    fi
    echo "      $HOST not ready (try $i/$TRIES), waiting $((WAIT_SECONDS / 60)) min..."
    sleep "$WAIT_SECONDS"
done

# -- 2. Dump (custom format: compressed, restorable table by table) ------------
echo "[1/4] Dumping database from $HOST..."
"${SSH[@]}" "$HOST" "docker exec $CONTAINER pg_dump -U $DB_USER -d $DB_NAME -Fc" > "$TMP/db.dump"

# -- 3. Check the dump reads back before it goes anywhere ---------------------
echo "[2/4] Checking the dump..."
[ -s "$TMP/db.dump" ] || { echo "ERROR: dump is empty"; exit 1; }
[ "$(head -c 5 "$TMP/db.dump")" = "PGDMP" ] || { echo "ERROR: dump is not a pg_dump custom-format file"; exit 1; }
TABLES=$("${SSH[@]}" "$HOST" "docker exec -i $CONTAINER pg_restore -l" < "$TMP/db.dump" | grep -c " TABLE DATA " || true)
[ "$TABLES" -gt 0 ] || { echo "ERROR: dump lists no table data"; exit 1; }
echo "      OK: $TABLES tables, $(du -h "$TMP/db.dump" | cut -f1)"

# -- 4. Save to the NAS -------------------------------------------------------
echo "[3/4] Saving to $DEST..."
mkdir -p "$DEST"
N=1
while [ -e "$DEST/myfintech_${DAY}_v$N.dump" ]; do N=$((N + 1)); done
NAME="myfintech_${DAY}_v$N"
cp "$TMP/db.dump" "$DEST/$NAME.dump"
cmp -s "$TMP/db.dump" "$DEST/$NAME.dump" || { echo "ERROR: copy on the NAS differs from the dump"; exit 1; }
echo "      Saved: $DEST/$NAME.dump"

echo "[4/4] Copying .env..."
"${SSH[@]}" "$HOST" "cat $REMOTE_ENV" > "$DEST/$NAME.env"
echo "      Saved: $DEST/$NAME.env"

echo ""
echo "Backup complete -> $DEST/$NAME.dump"
echo "------------------------------------------"
