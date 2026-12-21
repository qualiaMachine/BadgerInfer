#!/usr/bin/env bash
# Starts the GPU server: tries each of INSTANCE_TYPES in turn, cheapest
# first, in every zone of every region in REGIONS, on demand and then as spot
# (MARKETS), until AWS has one free. Then follows the boot until vLLM is ready.
# Regions without the weights in S3 yet are skipped.
# At most MAX_GPU_INSTANCES servers at a time. If CloudShell drops, the
# server keeps booting: run ./status.sh or ./logs.sh to check on it.
# Nothing to resume.
#   ./start.sh              launch and follow the boot
#   ./start.sh --no-follow  launch and return (what the front door runs)
#   --hours N               shut down after N hours instead of LIFETIME_HOURS,
#                           if that's sooner (the front door's monthly cap)
# Normally the front door starts it on demand; this is for starting by hand.
source "$(dirname "$0")/common.sh"
FOLLOW=1
while [ $# -gt 0 ]; do
  case "$1" in
    --no-follow) FOLLOW=0 ;;
    --hours) shift; [ "${1:-0}" -ge 1 ] 2>/dev/null && [ "$1" -lt "$LIFETIME_HOURS" ] && LIFETIME_HOURS="$1" ;;
  esac
  shift
done
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT

have=0
for r in $REGIONS; do
  in_region "$r"
  have=$(( have + $(our_instances | wc -w) ))
done
if [ "$have" -ge "${MAX_GPU_INSTANCES:-1}" ]; then
  echo "${have} burst server(s) already exist, the most allowed (MAX_GPU_INSTANCES=${MAX_GPU_INSTANCES:-1}): ./status.sh"; exit 1
fi

ID=""
for MARKET in $MARKETS; do
  market_opts=()
  [ "$MARKET" = spot ] && market_opts=(--instance-market-options \
    'MarketType=spot,SpotOptions={SpotInstanceType=one-time,InstanceInterruptionBehavior=terminate}')
for TYPE in $INSTANCE_TYPES; do
for r in $REGIONS; do
  in_region "$r"
  log "Trying ${TYPE} (${MARKET}) in ${R}"
  aws s3 ls "s3://${BUCKET}/${WEIGHTS_DIR}/config.json" >/dev/null 2>&1 \
    || { echo "  no weights in s3://${BUCKET}/ yet; skipping ${R}"; continue; }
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
      --filters "Name=instance-type,Values=${TYPE}" --query 'InstanceTypeOfferings[].Location' --output text); do
    printf '  %-12s %-12s %-9s ' "$az" "$TYPE" "$MARKET"
    # Launch into the zone's default subnet with a public IP, always. The
    # front door reaches the GPU server over its public IP, and the server
    # pulls the image and weights over the internet; a subnet that doesn't
    # hand out public IPs (seen in us-west-2d, Dec 17) leaves it unreachable
    # and unable to start, billing for nothing.
    subnet="$(aws ec2 describe-subnets --filters "Name=availability-zone,Values=${az}" "Name=default-for-az,Values=true" \
      --query 'Subnets[0].SubnetId' --output text 2>/dev/null)"
    case "$subnet" in subnet-*) ;; *) echo "no default subnet; skipped"; continue ;; esac
    if out="$(aws ec2 run-instances --instance-type "$TYPE" --image-id "$ami" "${market_opts[@]}" \
        --network-interfaces "DeviceIndex=0,SubnetId=${subnet},Groups=${sg},AssociatePublicIpAddress=true,DeleteOnTermination=true" \
        --iam-instance-profile "Name=${ROLE}" \
        --instance-initiated-shutdown-behavior terminate \
        --metadata-options HttpTokens=required \
        --block-device-mappings "[{\"DeviceName\":\"${rootdev}\",\"Ebs\":{\"VolumeSize\":${ROOT_GB},\"VolumeType\":\"gp3\",\"Throughput\":500,\"DeleteOnTermination\":true}}]" \
        --user-data "file://$T/ud.sh" \
        --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=${NAME}},{Key=Project,Value=${PREFIX}},{Key=Role,Value=gpu},{Key=Model,Value=${SERVED_NAME}}]" \
        --query 'Instances[0].InstanceId' --output text 2>&1)"; then
      ID="$out"; echo "GOT ONE: ${ID} (${TYPE}, ${MARKET})"; break 4
    fi
    echo "$out" | grep -o 'An error occurred ([A-Za-z.]*)' | head -1 | sed 's/An error occurred (\(.*\))/\1/' | grep . || echo "$out" | head -1
    case "$out" in *InsufficientInstanceCapacity*|*Unsupported*) ;; *) echo "$out" | tail -3 | sed "s/^/      /" ;; esac
  done
done
done
done
[ -n "$ID" ] || { echo; echo "No zone had any of ${INSTANCE_TYPES} free (${MARKETS}). Nothing is running. Try again later."; exit 1; }
started=$(date +%s)

log "Dead-man's switch"
t="$(date -u -d "+${LIFETIME_HOURS} hours 10 minutes" +%Y-%m-%dT%H:%M:%S)"
arm_deadman "$ID" "$t"
echo "AWS terminates ${ID} at ${t} UTC at the latest (the server itself shuts down ${LIFETIME_HOURS} h after boot, or after ${IDLE_MINUTES} idle minutes)."
echo "The front door forwards to it once vLLM is ready."
[ "$FOLLOW" = 1 ] || exit 0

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
