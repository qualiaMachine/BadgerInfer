#!/usr/bin/env bash
# Terminates the burst server in every region and clears the dead-man's
# schedule. The weights, image, IP and roles stay for next time.
source "$(dirname "$0")/common.sh"
for r in $REGIONS; do
  in_region "$r"
  ids="$(our_instances)"
  if [ -n "$ids" ]; then
    # shellcheck disable=SC2086
    aws ec2 terminate-instances --instance-ids $ids --query 'TerminatingInstances[].[InstanceId,CurrentState.Name]' --output text
  fi
  aws scheduler delete-schedule --group-name "$SCHED_GROUP" --name ec2-deadman >/dev/null 2>&1 || true
done
echo "Stopped. Nothing is billing by the hour."
