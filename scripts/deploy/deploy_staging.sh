#!/usr/bin/env bash
# Build → push → migrate → deploy (no traffic) → smoke → optional traffic shift, for STAGING.
# Prefer the GitHub workflow (deploy-staging.yml); this is the operator fallback.
#
#   export PROJECT_ID=... REGION=us-central1 AR_REPOSITORY=us-central1-docker.pkg.dev/PROJECT/orca-ai
#   export SERVICE=orca-ai-staging MIGRATION_JOB=orca-ai-staging-migrate AI_EXTRAS=openai
#   scripts/deploy/deploy_staging.sh                     # dry run: prints every command
#   scripts/deploy/deploy_staging.sh --execute           # really does it
#   scripts/deploy/deploy_staging.sh --execute --skip-migrations --traffic=10
source "$(dirname "${BASH_SOURCE[0]}")/_common.sh"

SKIP_MIGRATIONS=0
TRAFFIC=0
for arg in "$@"; do
  parse_common_flag "$arg" && continue
  case "$arg" in
    --skip-migrations) SKIP_MIGRATIONS=1 ;;
    --traffic=*) TRAFFIC="${arg#--traffic=}" ;;
    *) die "unknown argument: $arg" ;;
  esac
done
[[ "$ENVIRONMENT" == "staging" ]] || die "this script deploys staging only"
[[ "$TRAFFIC" =~ ^(0|[1-9][0-9]?|100)$ ]] || die "--traffic must be 0-100"
require_env PROJECT_ID REGION AR_REPOSITORY SERVICE MIGRATION_JOB
banner

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SHA="$(git -C "$ROOT" rev-parse --short=12 HEAD 2>/dev/null || echo nogit)"
TAG="${SHA}-$(date -u +%Y%m%d%H%M%S)"
IMAGE="${AR_REPOSITORY}/orca-ai:${TAG}"
REV_TAG="c-$(echo "$TAG" | tr -cd 'a-z0-9' | cut -c1-20)"

if [[ "$EXECUTE" == 1 && -n "$(git -C "$ROOT" status --porcelain 2>/dev/null || true)" ]]; then
  die "working tree is dirty; deploy from a clean checkout"
fi

run gcloud auth configure-docker "${REGION}-docker.pkg.dev" --quiet
run docker build --build-arg "AI_EXTRAS=${AI_EXTRAS:-openai}" -t "$IMAGE" "$ROOT"
run docker push "$IMAGE"

if [[ "$SKIP_MIGRATIONS" == 0 ]]; then
  run gcloud run jobs update "$MIGRATION_JOB" --image "$IMAGE" --region "$REGION" --project "$PROJECT_ID" --quiet
  run gcloud run jobs execute "$MIGRATION_JOB" --region "$REGION" --project "$PROJECT_ID" --wait
fi

run gcloud run deploy "$SERVICE" --image "$IMAGE" --region "$REGION" --project "$PROJECT_ID" \
  --no-traffic --tag "$REV_TAG" --quiet

echo "Smoke-test the tagged URL (https://${REV_TAG}---<service-host>/healthz and /readyz) before shifting traffic."
if [[ "$TRAFFIC" != 0 ]]; then
  run gcloud run services update-traffic "$SERVICE" --region "$REGION" --project "$PROJECT_ID" \
    --to-tags "${REV_TAG}=${TRAFFIC}" --quiet
fi
