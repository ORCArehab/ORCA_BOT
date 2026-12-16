#!/usr/bin/env bash
# Run ORCA AI locally in MOCK mode: venv + local Postgres + migrations + uvicorn --reload.
#
#   ./scripts/local_dev.sh            # full bootstrap then serve on http://127.0.0.1:8080
#   ./scripts/local_dev.sh --no-install   # skip pip install
#
# Safety: forces ORCA_ENVIRONMENT=local and ORCA_MODE=MOCK, delivery disabled, mock AI.
# It refuses to run if ORCA_DATABASE_URL points anywhere but the loopback interface.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

INSTALL=1
for arg in "$@"; do
  case "$arg" in
    --no-install) INSTALL=0 ;;
    *) echo "unknown argument: $arg" >&2; exit 2 ;;
  esac
done

PY="${PYTHON:-python3.13}"
if [[ ! -x .venv/bin/python ]]; then
  "$PY" -m venv .venv
  INSTALL=1
fi
if [[ "$INSTALL" == 1 ]]; then
  .venv/bin/pip install --quiet -e ".[dev,all-providers]"
fi

./scripts/local_db.sh start
./scripts/local_db.sh createdb orca_ai

export ORCA_ENVIRONMENT=local
export ORCA_MODE=MOCK
export ORCA_PRODUCTION_ENABLED=false
export ORCA_AI_PROVIDER=mock
export ORCA_AI_MODEL=mock-deterministic-v1
export ORCA_AI_PROVIDER_ALLOWLIST=mock
export ORCA_DELIVERY_ENABLED=false
export ORCA_ALLOW_REAL_MEETING_DATA=false
export ORCA_LOG_JSON="${ORCA_LOG_JSON:-false}"
export ORCA_DATABASE_URL="${ORCA_DATABASE_URL:-$(./scripts/local_db.sh url orca_ai)}"
export ORCA_LOCAL_SECRET__CALENDAR_CHANNEL_TOKEN="${ORCA_LOCAL_SECRET__CALENDAR_CHANNEL_TOKEN:-local-dev-only-channel-token}"

case "$ORCA_DATABASE_URL" in
  *@127.0.0.1:*|*@localhost:*) ;;
  *) echo "Refusing to run: ORCA_DATABASE_URL is not a loopback database" >&2; exit 1 ;;
esac

.venv/bin/alembic upgrade head

exec .venv/bin/uvicorn --factory app.main:create_app \
  --host 127.0.0.1 --port "${PORT:-8080}" --reload --reload-dir app
