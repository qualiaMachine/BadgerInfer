#!/usr/bin/env bash
# Starts the burst endpoint. Order matters for safety:
#   1. Arm the dead-man's switch BEFORE anything that costs money.
#   2. Create model, endpoint (min 0 instances), inference component.
#   3. Add scale-to-zero (idle) and wake-on-request policies.
# If any step fails, everything is torn down, so a half-built endpoint never
# sits there billing.
#
# Safe to re-run, e.g. after CloudShell timed out mid-deploy: each step skips
# what already exists and carries on. The dead-man's switch is NOT reset on a
# re-run (use extend.sh for that).
source "$(dirname "$0")/common.sh"

# On failure, print AWS's reason first: teardown deletes the endpoint, and
# the reason goes with it.
on_fail() {
  echo
  echo "!! Deploy failed. AWS's reason:"
  aws sagemaker describe-endpoint --endpoint-name "$ENDPOINT" \
    --query '{endpoint:EndpointStatus, reason:FailureReason}' --output table 2>/dev/null || true
  aws sagemaker describe-inference-component --inference-component-name "$IC" \
    --query '{component:InferenceComponentStatus, reason:FailureReason}' --output table 2>/dev/null || true
  echo "Tearing down so nothing is left running."
  "$HERE/teardown.sh"
}
trap on_fail ERR

exists_model()    { aws sagemaker describe-model --model-name "$MODEL" >/dev/null 2>&1; }
exists_cfg()      { aws sagemaker describe-endpoint-config --endpoint-config-name "$ENDPOINT_CONFIG" >/dev/null 2>&1; }
exists_endpoint() { aws sagemaker describe-endpoint --endpoint-name "$ENDPOINT" >/dev/null 2>&1; }
exists_ic()       { aws sagemaker describe-inference-component --inference-component-name "$IC" >/dev/null 2>&1; }

log "Checking the weights are in S3"
aws s3 ls "s3://${BUCKET}/${WEIGHTS_DIR}/config.json" >/dev/null \
  || { echo "No weights at s3://${BUCKET}/${WEIGHTS_DIR}/ — do step 4 first."; exit 1; }

if aws scheduler get-schedule --group-name "$SCHED_GROUP" --name deadman-endpoint >/dev/null 2>&1; then
  log "Dead-man's switch already armed (re-run). Use ./extend.sh to push it out."
else
  log "Arming dead-man's switch (${LIFETIME_HOURS} h)"
  arm_deadman "$LIFETIME_HOURS"
fi

log "Model ${MODEL}"
exists_model && echo "  exists" || aws sagemaker create-model --model-name "$MODEL" --execution-role-arn "$EXEC_ROLE_ARN" \
  --primary-container "$(jq -cn --arg img "$SM_IMAGE" --arg s3 "s3://${BUCKET}/${WEIGHTS_DIR}/" --arg args "$VLLM_ARGS" \
    '{Image:$img, Environment:{VLLM_ARGS:$args, HF_HUB_OFFLINE:"1"},
      ModelDataSource:{S3DataSource:{S3Uri:$s3, S3DataType:"S3Prefix", CompressionType:"None"}}}')" >/dev/null

# Instance pools: AWS tries each type in INSTANCE_TYPES in order when the one
# before it is out of capacity.
log "Endpoint config ${ENDPOINT_CONFIG} (${INSTANCE_TYPES// / then }; 0 to 1 instances)"
exists_cfg && echo "  exists" || aws sagemaker create-endpoint-config --endpoint-config-name "$ENDPOINT_CONFIG" \
  --execution-role-arn "$EXEC_ROLE_ARN" \
  --production-variants "$(jq -cn --arg types "$INSTANCE_TYPES" --argjson timeout "$CAPACITY_TIMEOUT_S" '
    [{VariantName:"AllTraffic", InitialInstanceCount:1,
      InstancePools:($types | split(" ") | map(select(. != "")) | to_entries
                     | map({InstanceType:.value, Priority:(.key + 1)})),
      VariantInstanceProvisionTimeoutInSeconds:$timeout,
      ManagedInstanceScaling:{Status:"ENABLED", MinInstanceCount:0, MaxInstanceCount:1},
      RoutingConfig:{RoutingStrategy:"LEAST_OUTSTANDING_REQUESTS"}}]')" >/dev/null

log "Endpoint ${ENDPOINT} (5-10 min)"
exists_endpoint && echo "  exists, waiting for it" \
  || aws sagemaker create-endpoint --endpoint-name "$ENDPOINT" --endpoint-config-name "$ENDPOINT_CONFIG" >/dev/null
# Poll instead of `aws sagemaker wait` so you can see how long it has sat.
# Minutes are counted from when AWS created the endpoint, so a re-run after
# a timeout shows the real total.
created="$(aws sagemaker describe-endpoint --endpoint-name "$ENDPOINT" --query CreationTime --output text)"
echo "  created $(date -u -d "$created" +%H:%M) UTC"
for _ in $(seq 1 90); do
  s="$(aws sagemaker describe-endpoint --endpoint-name "$ENDPOINT" --query EndpointStatus --output text)"
  echo "  $(date -u +%H:%M) UTC  $s  ($(( ($(date +%s) - $(date -d "$created" +%s)) / 60 )) min)"
  [ "$s" = InService ] && break
  [ "$s" = Failed ] && false
  sleep 60
done
[ "$s" = InService ]

log "Inference component ${IC} (weights download + vLLM startup, 10-20 min)"
exists_ic && echo "  exists, waiting for it" || aws sagemaker create-inference-component --inference-component-name "$IC" \
  --endpoint-name "$ENDPOINT" --variant-name AllTraffic \
  --specification "{\"ModelName\":\"${MODEL}\",
    \"StartupParameters\":{\"ModelDataDownloadTimeoutInSeconds\":1800,\"ContainerStartupHealthCheckTimeoutInSeconds\":1800},
    \"ComputeResourceRequirements\":{\"NumberOfAcceleratorDevicesRequired\":${GPUS_PER_COPY},\"MinMemoryRequiredInMb\":16384}}" \
  --runtime-config CopyCount=1 >/dev/null
for _ in $(seq 1 90); do
  s="$(aws sagemaker describe-inference-component --inference-component-name "$IC" --query InferenceComponentStatus --output text)"
  echo "  $(date +%H:%M:%S) $s"
  [ "$s" = InService ] && break
  [ "$s" = Failed ] && { aws sagemaker describe-inference-component --inference-component-name "$IC" --query FailureReason --output text; false; }
  sleep 30
done
[ "$s" = InService ]

log "Scale to zero when idle"
aws application-autoscaling register-scalable-target --service-namespace sagemaker \
  --resource-id "inference-component/${IC}" \
  --scalable-dimension sagemaker:inference-component:DesiredCopyCount \
  --min-capacity 0 --max-capacity 1
aws application-autoscaling put-scaling-policy --policy-name "$SCALE_IN_POLICY" \
  --policy-type TargetTrackingScaling --service-namespace sagemaker \
  --resource-id "inference-component/${IC}" \
  --scalable-dimension sagemaker:inference-component:DesiredCopyCount \
  --target-tracking-scaling-policy-configuration \
  '{"PredefinedMetricSpecification":{"PredefinedMetricType":"SageMakerInferenceComponentInvocationsPerCopy"},"TargetValue":1,"ScaleInCooldown":300,"ScaleOutCooldown":300}' >/dev/null

log "Wake on request"
POLICY_ARN="$(aws application-autoscaling put-scaling-policy --policy-name "$SCALE_OUT_POLICY" \
  --policy-type StepScaling --service-namespace sagemaker \
  --resource-id "inference-component/${IC}" \
  --scalable-dimension sagemaker:inference-component:DesiredCopyCount \
  --step-scaling-policy-configuration \
  '{"AdjustmentType":"ChangeInCapacity","MetricAggregationType":"Maximum","Cooldown":60,"StepAdjustments":[{"MetricIntervalLowerBound":0,"ScalingAdjustment":1}]}' \
  --query PolicyARN --output text)"
# AWS's example uses "> 1"; ">= 1" wakes on the first failed request, which
# matters at test volumes.
aws cloudwatch put-metric-alarm --alarm-name "$WAKE_ALARM" \
  --alarm-description "Wake ${IC} when a request arrives at zero copies" \
  --namespace AWS/SageMaker --metric-name NoCapacityInvocationFailures \
  --dimensions "Name=InferenceComponentName,Value=${IC}" \
  --statistic Sum --period 60 --evaluation-periods 1 --datapoints-to-alarm 1 \
  --threshold 1 --comparison-operator GreaterThanOrEqualToThreshold \
  --alarm-actions "$POLICY_ARN"

trap - ERR
echo
echo "Endpoint is up. It scales to zero after ~15-20 idle minutes and is"
echo "deleted outright at the dead-man's switch time above."
"$HERE/status.sh"
