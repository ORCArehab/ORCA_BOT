#!/usr/bin/env bash
# Shared helpers for scripts/deploy/*. DRY-RUN BY DEFAULT: commands are printed, not run,
# unless --execute is given. Never embeds credentials; uses the operator's own gcloud login.
set -euo pipefail

EXECUTE=0
ENVIRONMENT="${ORCA_DEPLOY_ENV:-staging}"

die() { echo "ERROR: $*" >&2; exit 1; }

# run CMD... — print (dry run) or execute.
run() {
  if [[ "$EXECUTE" == 1 ]]; then
    printf '+'; printf ' %q' "$@"; echo
    "$@"
  else
    printf '[dry-run]'; printf ' %q' "$@"; echo
  fi
}

require_env() {
  local v
  for v in "$@"; do
    [[ -n "${!v:-}" ]] || die "set $v (see docs/DEPLOYMENT.md §Staging)"
  done
}

confirm_production() {
  if [[ "$ENVIRONMENT" == "production" && "$EXECUTE" == 1 ]]; then
    local answer
    read -r -p "Type 'production' to confirm a PRODUCTION change: " answer
    [[ "$answer" == "production" ]] || die "aborted"
  fi
}

parse_common_flag() {
  case "$1" in
    --execute) EXECUTE=1; return 0 ;;
    --env=*) ENVIRONMENT="${1#--env=}"; return 0 ;;
  esac
  return 1
}

banner() {
  if [[ "$EXECUTE" == 1 ]]; then
    echo "== EXECUTING against ${ENVIRONMENT} (project ${PROJECT_ID:-?}, region ${REGION:-?})"
  else
    echo "== DRY RUN for ${ENVIRONMENT} — nothing will be changed. Re-run with --execute to apply."
  fi
}

case "$ENVIRONMENT" in staging|production) ;; *) die "ORCA_DEPLOY_ENV must be staging|production" ;; esac
