#!/usr/bin/env bash
# End of the EC2 prototype: stop.sh, then the security groups, fixed IPs,
# API key and roles. The weights and image belong to ../sagemaker; remove
# them with ../sagemaker/destroy_all.sh.
set +e
source "$(dirname "$0")/common.sh"
set +e
"$HERE/stop.sh"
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
done
log "IAM"
aws iam remove-role-from-instance-profile --instance-profile-name "$ROLE" --role-name "$ROLE" 2>/dev/null
aws iam delete-instance-profile --instance-profile-name "$ROLE" 2>/dev/null
aws iam detach-role-policy --role-name "$ROLE" --policy-arn arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore 2>/dev/null
for r in "$ROLE" "$SCHED_ROLE"; do
  aws iam delete-role-policy --role-name "$r" --policy-name "$r" 2>/dev/null
  aws iam delete-role --role-name "$r" 2>/dev/null
done
echo "EC2 prototype removed. Also delete any BURST_* variables in GitLab."
