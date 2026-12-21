#!/usr/bin/env bash
# Removes everything these scripts made in AWS: stop.sh, the front door, the
# security groups, fixed IPs, API key, buckets (weights and event log), ECR
# repos, schedules, roles and the budget.
set +e
source "$(dirname "$0")/common.sh"
set +e
"$HERE/stop.sh"
in_region "$FD_REGION"
fd="$(our_instances frontdoor)"
# shellcheck disable=SC2086
[ -n "$fd" ] && aws ec2 terminate-instances --instance-ids $fd >/dev/null && aws ec2 wait instance-terminated --instance-ids $fd
fsg="$(aws ec2 describe-security-groups --filters "Name=group-name,Values=${FD_SG_NAME}" --query 'SecurityGroups[0].GroupId' --output text)"
[ "$fsg" != None ] && aws ec2 delete-security-group --group-id "$fsg"
aws s3 rm "s3://${BUCKET}/frontdoor/" --recursive --only-show-errors
for r in $REGIONS; do
  in_region "$r"
  log "Region ${R}"
  aws ec2 wait instance-terminated --filters "Name=tag:Project,Values=${PREFIX}" 2>/dev/null
  for a in $(aws ec2 describe-addresses --filters "Name=tag:Project,Values=${PREFIX}" --query 'Addresses[].AllocationId' --output text); do
    aws ec2 release-address --allocation-id "$a"
  done
  sg="$(aws ec2 describe-security-groups --filters "Name=group-name,Values=${SG_NAME}" --query 'SecurityGroups[0].GroupId' --output text)"
  [ "$sg" != None ] && aws ec2 delete-security-group --group-id "$sg"
  aws ssm delete-parameter --name "$KEY_PARAM" 2>/dev/null
  aws ssm delete-parameters --names "$FD_CERT_PARAM" "$FD_TLSKEY_PARAM" "$FD_ALLOW_PARAM" >/dev/null 2>&1
  for s in $(deadman_names); do aws scheduler delete-schedule --group-name "$SCHED_GROUP" --name "$s" 2>/dev/null; done
  aws scheduler delete-schedule-group --name "$SCHED_GROUP" 2>/dev/null
  aws s3 rm "s3://${BUCKET}" --recursive --quiet
  aws s3api delete-bucket --bucket "$BUCKET"
  aws ecr delete-repository --repository-name "$ECR_REPO" --force >/dev/null
done
log "IAM"
for r in "$ROLE" "$FD_ROLE"; do
  aws iam remove-role-from-instance-profile --instance-profile-name "$r" --role-name "$r" 2>/dev/null
  aws iam delete-instance-profile --instance-profile-name "$r" 2>/dev/null
  aws iam detach-role-policy --role-name "$r" --policy-arn arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore 2>/dev/null
done
for r in "$ROLE" "$FD_ROLE" "$SCHED_ROLE" "$UPLOADER_ROLE"; do
  aws iam delete-role-policy --role-name "$r" --policy-name "$r" 2>/dev/null
  aws iam delete-role --role-name "$r" 2>/dev/null
done
aws budgets delete-budget --account-id "$ACCOUNT_ID" --budget-name "$PREFIX" 2>/dev/null
echo "Everything removed. Also delete the BURST_VLLM_API_KEY variable in GitLab."
