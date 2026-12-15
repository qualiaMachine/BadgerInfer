#!/usr/bin/env bash
# End of the prototype: teardown.sh, then the bucket, image, schedules,
# IAM roles, and the budget.
set +e
source "$(dirname "$0")/common.sh"
set +e
"$HERE/teardown.sh"

log "Backstop schedules and group"
for s in backstop-ic backstop-endpoint; do
  aws scheduler delete-schedule --group-name "$SCHED_GROUP" --name "$s" 2>/dev/null
done
aws scheduler delete-schedule-group --name "$SCHED_GROUP" 2>/dev/null

log "S3 and ECR"
aws s3 rm "s3://${BUCKET}" --recursive --quiet
aws s3api delete-bucket --bucket "$BUCKET"
aws ecr delete-repository --repository-name "$ECR_REPO" --force >/dev/null

log "IAM"
for r in "$EXEC_ROLE" "$SCHED_ROLE" "$GATEWAY_ROLE" "$UPLOADER_ROLE"; do
  aws iam delete-role-policy --role-name "$r" --policy-name "$r" 2>/dev/null
  aws iam delete-role --role-name "$r" 2>/dev/null
done

log "Budget"
aws budgets delete-budget --account-id "$ACCOUNT_ID" --budget-name "$PREFIX" 2>/dev/null
echo "Everything removed. Also delete the BURST_* variables in GitLab."
