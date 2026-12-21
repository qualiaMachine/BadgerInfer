#!/usr/bin/env bash
# What exists and what is billing right now, in every region in REGIONS.
source "$(dirname "$0")/common.sh"
for r in $REGIONS; do
  in_region "$r"
  echo "== ${R}"
  out="$(aws ec2 describe-instances \
    --filters "Name=tag:Project,Values=${PREFIX}" "Name=instance-state-name,Values=pending,running,stopping,stopped,shutting-down" \
    --query 'Reservations[].Instances[].[Tags[?Key==`Role`].Value|[0],InstanceId,State.Name,InstanceType,Placement.AvailabilityZone,LaunchTime,PublicIpAddress]' \
    --output text)"
  if [ -n "$out" ]; then echo "  servers (gpu bills \$3.36-5.27/h by type, frontdoor about \$0.01/h):"; echo "$out" | sed 's/^/    /'
  else echo "  no servers"; fi
  names="$(deadman_names)"
  [ -n "$names" ] || echo "  AWS dead-man: not set"
  for s in $names; do
    printf '  AWS dead-man: '
    aws scheduler get-schedule --group-name "$SCHED_GROUP" --name "$s" \
      --query '[ScheduleExpression, Target.Input]' --output text 2>/dev/null || echo "$s (can't read it)"
  done
done
