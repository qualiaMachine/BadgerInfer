#!/usr/bin/env bash
# The front door runs this; not for use by hand.
#   ./deadman.sh REGION INSTANCE_ID           push the instance's AWS-side
#                                             deletion out to DEADMAN_MINUTES from now
#   ./deadman.sh REGION INSTANCE_ID --delete  remove the schedule (the instance is gone)
source "$(dirname "$0")/common.sh"
in_region "${1:?region}"
id="${2:?instance id}"
if [ "${3:-}" = --delete ]; then
  aws scheduler delete-schedule --group-name "$SCHED_GROUP" --name "ec2-deadman-${id}" >/dev/null 2>&1 || true
else
  renew_deadman "$id" && echo "$DEADMAN_AT"
fi
