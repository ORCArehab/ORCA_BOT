#!/usr/bin/env bash
# Isolated local PostgreSQL cluster for ORCA AI development (Homebrew postgresql).
#
#   ./scripts/local_db.sh init     # initdb (first time only) — user orca_dev, trust auth
#   ./scripts/local_db.sh start    # start on 127.0.0.1:55432 (socket dir .localdb/)
#   ./scripts/local_db.sh stop
#   ./scripts/local_db.sh status
#   ./scripts/local_db.sh createdb <name> [...]   # e.g. orca_ai orca_test
#   ./scripts/local_db.sh psql [db]
#   ./scripts/local_db.sh url [db]                # print the ORCA_DATABASE_URL
#
# Data lives in .localdb/ (git-ignored). Loopback only; trust auth is acceptable ONLY because
# the cluster is local and holds synthetic data. Never point this script at a shared server.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DB_DIR="${ORCA_LOCALDB_DIR:-$ROOT/.localdb}"
DATA_DIR="$DB_DIR/data"
LOG_FILE="$DB_DIR/pg.log"
PORT="${ORCA_LOCALDB_PORT:-55432}"
PG_USER="orca_dev"

find_pg_bin() {
  if [[ -n "${PG_BIN:-}" ]]; then echo "$PG_BIN"; return; fi
  local v
  for v in 18 17 16; do
    if [[ -x "/opt/homebrew/opt/postgresql@$v/bin/pg_ctl" ]]; then
      echo "/opt/homebrew/opt/postgresql@$v/bin"; return
    fi
    if [[ -x "/usr/local/opt/postgresql@$v/bin/pg_ctl" ]]; then
      echo "/usr/local/opt/postgresql@$v/bin"; return
    fi
  done
  if command -v pg_ctl >/dev/null 2>&1; then dirname "$(command -v pg_ctl)"; return; fi
  echo "ERROR: PostgreSQL binaries not found. Install with: brew install postgresql@18" >&2
  exit 1
}

BIN="$(find_pg_bin)"

is_running() { "$BIN/pg_ctl" -D "$DATA_DIR" status >/dev/null 2>&1; }

cmd_init() {
  if [[ -f "$DATA_DIR/PG_VERSION" ]]; then
    echo "Cluster already initialised at $DATA_DIR"
    return
  fi
  mkdir -p "$DB_DIR"
  "$BIN/initdb" -D "$DATA_DIR" -U "$PG_USER" --auth=trust --encoding=UTF8 --locale=C >/dev/null
  echo "Initialised cluster at $DATA_DIR (user $PG_USER)"
}

cmd_start() {
  [[ -f "$DATA_DIR/PG_VERSION" ]] || cmd_init
  if is_running; then
    echo "Already running on 127.0.0.1:$PORT"
    return
  fi
  "$BIN/pg_ctl" -D "$DATA_DIR" -l "$LOG_FILE" -w \
    -o "-p $PORT -k $DB_DIR -c listen_addresses=127.0.0.1" start
  echo "Postgres running on 127.0.0.1:$PORT (user $PG_USER, no password)"
}

cmd_stop() {
  if is_running; then
    "$BIN/pg_ctl" -D "$DATA_DIR" -m fast -w stop
  else
    echo "Not running"
  fi
}

cmd_status() {
  if is_running; then
    echo "running (127.0.0.1:$PORT, data $DATA_DIR)"
  else
    echo "stopped"
    return 1
  fi
}

cmd_createdb() {
  [[ $# -ge 1 ]] || { echo "usage: $0 createdb <name> [...]" >&2; exit 2; }
  local name
  for name in "$@"; do
    if [[ ! "$name" =~ ^[a-z_][a-z0-9_]*$ ]]; then
      echo "Refusing unsafe database name: $name" >&2; exit 2
    fi
    if "$BIN/psql" -h 127.0.0.1 -p "$PORT" -U "$PG_USER" -d postgres -tAc \
        "SELECT 1 FROM pg_database WHERE datname='$name'" | grep -q 1; then
      echo "Database $name exists"
    else
      "$BIN/createdb" -h 127.0.0.1 -p "$PORT" -U "$PG_USER" "$name"
      echo "Created database $name"
    fi
  done
}

cmd_psql() { exec "$BIN/psql" -h 127.0.0.1 -p "$PORT" -U "$PG_USER" -d "${1:-orca_ai}"; }

cmd_url() { echo "postgresql+asyncpg://$PG_USER@127.0.0.1:$PORT/${1:-orca_ai}"; }

case "${1:-}" in
  init) cmd_init ;;
  start) cmd_start ;;
  stop) cmd_stop ;;
  status) cmd_status ;;
  restart) cmd_stop; cmd_start ;;
  createdb) shift; cmd_createdb "$@" ;;
  psql) shift; cmd_psql "$@" ;;
  url) shift; cmd_url "$@" ;;
  *) sed -n '2,13p' "$0"; exit 2 ;;
esac
