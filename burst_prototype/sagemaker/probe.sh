#!/usr/bin/env bash
# Asks AWS for one instance of a given type as a bare endpoint (no model),
# to tell "this GPU is scarce" apart from "this account can't get GPUs".
#   ./probe.sh ml.g6e.2xlarge
# Uses the same endpoint name as the real deploy, so the dead-man's switch,
# nightly backstop, status.sh and teardown.sh all cover it. Always tears
# down when it exits. If it gets an instance, that's a few minutes of billing.
source "$(dirname "$0")/common.sh"
TYPE="${1:?usage: ./probe.sh <instance type>, e.g. ./probe.sh ml.g6e.2xlarge}"

if aws sagemaker describe-endpoint --endpoint-name "$ENDPOINT" >/dev/null 2>&1; then
  echo "An endpoint already exists in ${REGION}. Run ./teardown.sh first."; exit 1
fi

log "Arming dead-man's switch (1 h)"
arm_deadman 1
trap 'echo; "$HERE/teardown.sh" >/dev/null 2>&1; echo "Probe torn down."' EXIT

log "Asking for 1 x ${TYPE} in ${REGION}"
aws sagemaker create-endpoint-config --endpoint-config-name "$ENDPOINT_CONFIG" \
  --execution-role-arn "$EXEC_ROLE_ARN" \
  --production-variants "[{\"VariantName\":\"AllTraffic\",\"InstanceType\":\"${TYPE}\",\"InitialInstanceCount\":1,
    \"VariantInstanceProvisionTimeoutInSeconds\":900,
    \"ManagedInstanceScaling\":{\"Status\":\"ENABLED\",\"MinInstanceCount\":0,\"MaxInstanceCount\":1}}]" >/dev/null
aws sagemaker create-endpoint --endpoint-name "$ENDPOINT" --endpoint-config-name "$ENDPOINT_CONFIG" >/dev/null

start=$(date +%s)
for _ in $(seq 1 40); do
  s="$(aws sagemaker describe-endpoint --endpoint-name "$ENDPOINT" --query EndpointStatus --output text)"
  echo "  $(date -u +%H:%M) UTC  $s  ($(( ($(date +%s) - start) / 60 )) min)"
  case "$s" in
    InService) echo; echo "GOT ONE: ${TYPE} in ${REGION}."; exit 0 ;;
    Failed) echo; aws sagemaker describe-endpoint --endpoint-name "$ENDPOINT" --query FailureReason --output text; exit 1 ;;
  esac
  sleep 60
done
echo "No answer after 40 min."; exit 1
