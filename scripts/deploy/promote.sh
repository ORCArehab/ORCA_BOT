#!/usr/bin/env bash
# Gradual rollout: give REVISION a traffic percentage (rest stays on the current revisions).
#   scripts/deploy/promote.sh --revision=orca-ai-00042-abc --percent=50 [--env=production] [--execute]
#   scripts/deploy/promote.sh --latest [--execute]      # 100% to the latest ready revision
source "$(dirname "${BASH_SOURCE[0]}")/_common.sh"
REVISION=""; PERCENT=""; LATEST=0
for arg in "$@"; do
  parse_common_flag "$arg" && continue
  case "$arg" in
    --revision=*) REVISION="${arg#--revision=}" ;;
    --percent=*) PERCENT="${arg#--percent=}" ;;
    --latest) LATEST=1 ;;
    *) die "unknown argument: $arg" ;;
  esac
done
require_env PROJECT_ID REGION SERVICE
banner
run gcloud run revisions list --service "$SERVICE" --region "$REGION" --project "$PROJECT_ID" --limit 5
confirm_production
if [[ "$LATEST" == 1 ]]; then
  run gcloud run services update-traffic "$SERVICE" --region "$REGION" --project "$PROJECT_ID" --to-latest --quiet
else
  [[ -n "$REVISION" ]] || die "--revision=NAME required (or --latest)"
  [[ "$PERCENT" =~ ^([1-9][0-9]?|100)$ ]] || die "--percent must be 1-100"
  run gcloud run services update-traffic "$SERVICE" --region "$REGION" --project "$PROJECT_ID" \
    --to-revisions "${REVISION}=${PERCENT}" --quiet
fi
