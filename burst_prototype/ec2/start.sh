#!/usr/bin/env bash
# Starts the burst server: tries every zone of every region in REGIONS until
# AWS has an INSTANCE_TYPE free, then follows the boot until vLLM is ready.
# Only one server at a time. If CloudShell drops, the server keeps booting:
# run ./status.sh or ./logs.sh to check on it. Nothing to resume.
source "$(dirname "$0")/common.sh"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT

for r in $REGIONS; do
  in_region "$r"
  if [ -n "$(our_instances)" ]; then echo "A burst server already exists in ${R}: ./status.sh"; exit 1; fi
done

ID=""
for r in $REGIONS; do
  in_region "$r"
  log "Trying ${INSTANCE_TYPE} in ${R}"
  ami="$(aws ssm get-parameter --name "$AMI_PARAM" --query Parameter.Value --output text 2>/dev/null)" \
    || { echo "  can't resolve the AMI (${AMI_PARAM}); skipping ${R}"; continue; }
  rootdev="$(aws ec2 describe-images --image-ids "$ami" --query 'Images[0].RootDeviceName' --output text)"
  sg="$(aws ec2 describe-security-groups --filters "Name=group-name,Values=${SG_NAME}" \
    --query 'SecurityGroups[0].GroupId' --output text)"
  [ "$sg" = None ] && { echo "  no security group: run ./setup.sh"; continue; }

  { echo '#!/bin/bash'
    for v in R BUCKET ECR_HOST IMAGE WEIGHTS_DIR VLLM_ARGS PORT IDLE_MINUTES LIFETIME_HOURS BACKSTOP_TIME BACKSTOP_TZ KEY_PARAM; do
      printf '%s=%q\n' "$v" "${!v}"
    done
    echo 'REGION=$R'
    cat "$HERE/userdata.sh"
  } > "$T/ud.sh"

  for az in $(aws ec2 describe-instance-type-offerings --location-type availability-zone \
      --filters "Name=instance-type,Values=${INSTANCE_TYPE}" --query 'InstanceTypeOfferings[].Location' --output text); do
    printf '  %-12s ' "$az"
    if out="$(aws ec2 run-instances --instance-type "$INSTANCE_TYPE" --image-id "$ami" \
        --placement "AvailabilityZone=${az}" --security-group-ids "$sg" \
        --iam-instance-profile "Name=${ROLE}" \
        --instance-initiated-shutdown-behavior terminate \
        --metadata-options HttpTokens=required \
        --block-device-mappings "[{\"DeviceName\":\"${rootdev}\",\"Ebs\":{\"VolumeSize\":${ROOT_GB},\"VolumeType\":\"gp3\",\"Throughput\":500,\"DeleteOnTermination\":true}}]" \
        --user-data "file://$T/ud.sh" \
        --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=${NAME}},{Key=Project,Value=${PREFIX}}]" \
        --query 'Instances[0].InstanceId' --output text 2>&1)"; then
      ID="$out"; echo "GOT ONE: ${ID}"; break 2
    fi
    echo "$out" | grep -o 'InsufficientInstanceCapacity\|VcpuLimitExceeded\|[A-Za-z]*Exception\|[A-Za-z.]*Error[A-Za-z]*' | head -1
    case "$out" in *InsufficientInstanceCapacity*|*Unsupported*) ;; *) echo "$out" | tail -3 ;; esac
  done
done
[ -n "$ID" ] || { echo; echo "No zone had a ${INSTANCE_TYPE} free. Nothing is running. Try again later."; exit 1; }
started=$(date +%s)

log "Dead-man's switch"
t="$(date -u -d "+${LIFETIME_HOURS} hours 10 minutes" +%Y-%m-%dT%H:%M:%S)"
arm_deadman "$ID" "$t"
echo "AWS terminates ${ID} at ${t} UTC at the latest (the server itself shuts down ${LIFETIME_HOURS} h after boot, or after ${IDLE_MINUTES} idle minutes)."

log "Fixed IP"
aws ec2 wait instance-running --instance-ids "$ID"
alloc="$(aws ec2 describe-addresses --filters "Name=tag:Project,Values=${PREFIX}" --query 'Addresses[0].AllocationId' --output text)"
if [ "$alloc" != None ]; then
  aws ec2 associate-address --allocation-id "$alloc" --instance-id "$ID" >/dev/null
  echo "http://$(aws ec2 describe-addresses --allocation-ids "$alloc" --query 'Addresses[0].PublicIp' --output text):${PORT}/v1"
else
  echo "No fixed IP in ${R} (run ./setup.sh). Public IP: $(aws ec2 describe-instances --instance-ids "$ID" --query 'Reservations[0].Instances[0].PublicIpAddress' --output text)"
fi

log "Boot progress (Ctrl+C is safe: the server keeps going)"
seen=0
while :; do
  out="$(on_instance "$ID" "cat /var/log/burst-boot.log 2>/dev/null" 30 2>/dev/null || true)"
  n="$(printf '%s\n' "$out" | grep -c . || true)"
  if [ "$n" -gt "$seen" ]; then printf '%s\n' "$out" | grep . | tail -n +$((seen + 1)) | sed 's/^/  /'; seen=$n; fi
  # Failures first: "NOT READY" also contains "READY".
  case "$out" in
    *"FAILED"*|*"EXITED"*|*"NOT READY"*) echo; echo "Startup failed. ./logs.sh shows why; ./stop.sh ends it."; exit 1 ;;
  esac
  grep -q ' READY$' <<<"$out" && break
  [ $(( $(date +%s) - started )) -gt 2700 ] && { echo "Still not ready after 45 min. ./logs.sh, then ./stop.sh."; exit 1; }
  sleep 20
done
echo
echo "Ready $(( ($(date +%s) - started) / 60 )) min after launch. Next: ./test.sh"
