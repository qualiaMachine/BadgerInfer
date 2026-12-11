#!/usr/bin/env bash
# Deletes everything that can bill by the hour: scaling setup, inference
# component, endpoint, endpoint config, model, and the dead-man's schedules.
# Keeps the bucket, ECR image, IAM and the nightly backstop, which cost cents
# a month, so 03_deploy.sh can start again. destroy_all.sh removes those too.
# Safe to run any time, any number of times.
set +e
source "$(dirname "$0")/common.sh"
set +e

log "Scaling"
aws cloudwatch delete-alarms --alarm-names "$WAKE_ALARM" 2>/dev/null
aws application-autoscaling deregister-scalable-target --service-namespace sagemaker \
  --resource-id "inference-component/${IC}" \
  --scalable-dimension sagemaker:inference-component:DesiredCopyCount >/dev/null 2>&1

log "Inference component"
if aws sagemaker delete-inference-component --inference-component-name "$IC" 2>/dev/null; then
  for _ in $(seq 1 60); do
    aws sagemaker describe-inference-component --inference-component-name "$IC" >/dev/null 2>&1 || break
    sleep 10
  done
fi

log "Endpoint"
aws sagemaker delete-endpoint --endpoint-name "$ENDPOINT" 2>/dev/null \
  && aws sagemaker wait endpoint-deleted --endpoint-name "$ENDPOINT"
aws sagemaker delete-endpoint-config --endpoint-config-name "$ENDPOINT_CONFIG" 2>/dev/null
aws sagemaker delete-model --model-name "$MODEL" 2>/dev/null

log "Dead-man's schedules"
for s in deadman-ic deadman-endpoint; do
  aws scheduler delete-schedule --group-name "$SCHED_GROUP" --name "$s" 2>/dev/null
done

echo
if aws sagemaker describe-endpoint --endpoint-name "$ENDPOINT" >/dev/null 2>&1; then
  echo "!! Endpoint still exists. Delete it in the console: SageMaker AI > Inference > Endpoints."
  exit 1
fi
echo "Torn down. Nothing is billing by the hour."
