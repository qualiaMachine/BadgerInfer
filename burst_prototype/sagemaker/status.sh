#!/usr/bin/env bash
# What exists and what is billing right now.
source "$(dirname "$0")/common.sh"

echo "Endpoint:"
aws sagemaker describe-endpoint --endpoint-name "$ENDPOINT" \
  --query '{status:EndpointStatus, instances_running:ProductionVariants[0].CurrentInstanceCount}' \
  --output table 2>/dev/null || echo "  none (nothing billing)"
# Which fallback type AWS actually gave us (only once an instance is up).
aws sagemaker describe-endpoint --endpoint-name "$ENDPOINT" \
  --query 'ProductionVariants[0].InstancePools[?CurrentInstanceCount > `0`].InstanceType' \
  --output text 2>/dev/null | grep -v '^None$' | grep . | sed 's/^/  running on: /' || true

echo "Inference component:"
aws sagemaker describe-inference-component --inference-component-name "$IC" \
  --query '{status:InferenceComponentStatus, copies:RuntimeConfig.CurrentCopyCount, wanted:RuntimeConfig.DesiredCopyCount}' \
  --output table 2>/dev/null || echo "  none"

echo "Scheduled deletions:"
for s in deadman-ic deadman-endpoint backstop-ic backstop-endpoint; do
  printf '  %-18s ' "$s"
  aws scheduler get-schedule --group-name "$SCHED_GROUP" --name "$s" \
    --query '[ScheduleExpression, ScheduleExpressionTimezone, State]' --output text 2>/dev/null \
    || echo "not set"
done
