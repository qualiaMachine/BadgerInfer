# Sourced by the other scripts. Loads burst.env and derives account values.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "$HERE/burst.env"
# CloudShell sets AWS_REGION to its own region, and that beats
# AWS_DEFAULT_REGION, so set both: burst.env decides, not the console.
export AWS_DEFAULT_REGION="$REGION" AWS_REGION="$REGION"
export AWS_PAGER=""

ACCOUNT_ID="$(aws sts get-caller-identity --query Account --output text)"
BUCKET="${PREFIX}-${ACCOUNT_ID}-${REGION}"
ECR_HOST="${ACCOUNT_ID}.dkr.ecr.${REGION}.amazonaws.com"
SM_IMAGE="${ECR_HOST}/${ECR_REPO}:${VLLM_TAG}-sagemaker"
EXEC_ROLE_ARN="arn:aws:iam::${ACCOUNT_ID}:role/${EXEC_ROLE}"
SCHED_ROLE_ARN="arn:aws:iam::${ACCOUNT_ID}:role/${SCHED_ROLE}"
SM_ARN="arn:aws:sagemaker:${REGION}:${ACCOUNT_ID}"

log() { printf '\n== %s UTC  %s\n' "$(date -u +%H:%M)" "$*"; }

# One-time schedule that calls a SageMaker delete API at a given UTC time.
# The schedule deletes itself after it fires.
schedule_once() {  # name, "YYYY-MM-DDTHH:MM:SS" (UTC), api action, json input
  aws scheduler delete-schedule --group-name "$SCHED_GROUP" --name "$1" >/dev/null 2>&1 || true
  aws scheduler create-schedule --group-name "$SCHED_GROUP" --name "$1" \
    --schedule-expression "at($2)" --schedule-expression-timezone UTC \
    --flexible-time-window Mode=OFF --action-after-completion DELETE \
    --target "$(jq -cn --arg arn "arn:aws:scheduler:::aws-sdk:sagemaker:$3" \
      --arg role "$SCHED_ROLE_ARN" --arg input "$4" \
      '{Arn:$arn, RoleArn:$role, Input:$input, RetryPolicy:{MaximumRetryAttempts:5, MaximumEventAgeInSeconds:3600}}')" \
    >/dev/null
}

# Dead-man's switch: delete the inference component at now+H hours, then the
# endpoint 10 minutes later (an endpoint can't be deleted while it still has
# an inference component).
arm_deadman() {  # hours
  local t1 t2
  t1="$(date -u -d "+$1 hours" +%Y-%m-%dT%H:%M:%S)"
  t2="$(date -u -d "+$1 hours 10 minutes" +%Y-%m-%dT%H:%M:%S)"
  schedule_once deadman-ic "$t1" deleteInferenceComponent "{\"InferenceComponentName\":\"$IC\"}"
  schedule_once deadman-endpoint "$t2" deleteEndpoint "{\"EndpointName\":\"$ENDPOINT\"}"
  echo "Dead-man's switch armed: inference component deleted at $t1 UTC, endpoint at $t2 UTC."
}
