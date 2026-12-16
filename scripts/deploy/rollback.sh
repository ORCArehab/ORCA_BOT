#!/usr/bin/env bash
# Roll back: send 100% of traffic to a known-good revision (instant; no rebuild).
#   scripts/deploy/rollback.sh                                  # dry run: lists revisions
#   scripts/deploy/rollback.sh --to=orca-ai-00041-xyz --execute [--env=production]
# Schema note: migrations must be backward compatible (expand/contract) so the previous
# revision keeps working on the migrated schema. Never auto-downgrade the database.
source "$(dirname "${BASH_SOURCE[0]}")/_common.sh"
TARGET=""
for arg in "$@"; do
  parse_common_flag "$arg" && continue
  case "$arg" in
    --to=*) TARGET="${arg#--to=}" ;;
    *) die "unknown argument: $arg" ;;
  esac
done
require_env PROJECT_ID REGION SERVICE
banner
run gcloud run revisions list --service "$SERVICE" --region "$REGION" --project "$PROJECT_ID" --limit 10
if [[ -z "$TARGET" ]]; then
  echo "Pick a known-good revision from the list and re-run with --to=REVISION --execute"
  exit 0
fi
[[ "$TARGET" =~ ^[a-z0-9-]+$ ]] || die "invalid revision name"
confirm_production
run gcloud run services update-traffic "$SERVICE" --region "$REGION" --project "$PROJECT_ID" \
  --to-revisions "${TARGET}=100" --quiet
