#!/usr/bin/env bash
# Execute the migration Cloud Run Job (alembic upgrade head) with a given image.
#   IMAGE=REGION-docker.pkg.dev/P/orca-ai/orca-ai:TAG scripts/deploy/run_migrations.sh [--env=staging|production] [--execute]
source "$(dirname "${BASH_SOURCE[0]}")/_common.sh"
for arg in "$@"; do parse_common_flag "$arg" || die "unknown argument: $arg"; done
require_env PROJECT_ID REGION MIGRATION_JOB IMAGE
banner
confirm_production
run gcloud run jobs update "$MIGRATION_JOB" --image "$IMAGE" --region "$REGION" --project "$PROJECT_ID" --quiet
run gcloud run jobs execute "$MIGRATION_JOB" --region "$REGION" --project "$PROJECT_ID" --wait
