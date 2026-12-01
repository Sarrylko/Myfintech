#!/usr/bin/env bash
# One-time (idempotent) setup on the home server: a read-only Postgres login for the
# RAG services (rag-api, ingest-worker), written to .env as RAG_DATABASE_URL.
#
# The role can read household data but not credentials (agent keys, Plaid/SnapTrade
# tokens), and can write only its own ingest bookkeeping tables. The password is
# generated here and never printed. Re-running keeps an existing password.
#
#   bash ~/myfintech/scripts/setup-rag-db-role.sh
set -euo pipefail
cd "$(dirname "$0")/.."

ROLE=rag_reader
# stdin is the SQL heredoc below
psql() { docker compose exec -T postgres psql -U myfintech -d myfintech -v ON_ERROR_STOP=1 "$@"; }

if grep -q '^RAG_DATABASE_URL=' .env; then
  pw=$(sed -n 's#^RAG_DATABASE_URL=postgresql://'"$ROLE"':\([^@]*\)@.*#\1#p' .env)
fi
if [ -z "${pw:-}" ]; then
  pw=$(openssl rand -hex 24)
  cp .env ".env.bak-$(date +%Y%m%d-%H%M%S)"
  sed -i '/^RAG_DATABASE_URL=/d' .env
  echo "RAG_DATABASE_URL=postgresql://$ROLE:$pw@postgres:5432/myfintech" >> .env
fi

psql -q <<SQL
DO \$\$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '$ROLE') THEN
    CREATE ROLE $ROLE LOGIN PASSWORD '$pw';
  ELSE
    ALTER ROLE $ROLE LOGIN PASSWORD '$pw';
  END IF;
END \$\$;
GRANT CONNECT ON DATABASE myfintech TO $ROLE;
GRANT USAGE ON SCHEMA public TO $ROLE;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO $ROLE;
ALTER DEFAULT PRIVILEGES FOR ROLE myfintech IN SCHEMA public GRANT SELECT ON TABLES TO $ROLE;
REVOKE ALL ON agent_keys, agent_actions, agent_proposals, plaid_items,
              snaptrade_users, snaptrade_connections FROM $ROLE;
GRANT INSERT, UPDATE, DELETE ON ingest_checkpoints, ingest_jobs TO $ROLE;
SQL
echo "Role $ROLE ready; RAG_DATABASE_URL is in .env"
