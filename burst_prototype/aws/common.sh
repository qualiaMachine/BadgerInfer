# shellcheck shell=bash
# Sourced by the other scripts. Loads ec2.env and derives account values.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "$HERE/ec2.env"
export AWS_PAGER=""

ACCOUNT_ID="$(aws sts get-caller-identity --query Account --output text)"
ROLE_ARN="arn:aws:iam::${ACCOUNT_ID}:role/${ROLE}"
SCHED_ROLE_ARN="arn:aws:iam::${ACCOUNT_ID}:role/${SCHED_ROLE}"

log() { printf '\n== %s UTC  %s\n' "$(date -u +%H:%M)" "$*"; }

# Point every following aws call at one region. CloudShell sets AWS_REGION
# to its own region, which beats AWS_DEFAULT_REGION, so set both.
in_region() {
  R="$1"
  export AWS_REGION="$R" AWS_DEFAULT_REGION="$R"
  BUCKET="${PREFIX}-${ACCOUNT_ID}-${R}"
  ECR_HOST="${ACCOUNT_ID}.dkr.ecr.${R}.amazonaws.com"
  IMAGE="${ECR_HOST}/${ECR_REPO}:${VLLM_TAG}"
}
in_region "${REGIONS%% *}"

FD_REGION="${REGIONS%% *}"   # the front door lives in the first region

# Our instances that aren't gone yet, in the current region. Role is gpu
# (default) or frontdoor.
our_instances() {
  aws ec2 describe-instances \
    --filters "Name=tag:Project,Values=${PREFIX}" "Name=tag:Role,Values=${1:-gpu}" \
      "Name=instance-state-name,Values=pending,running,stopping,stopped" \
    --query 'Reservations[].Instances[].InstanceId' --output text
}

# The front door's fixed IP (allocation id and address), in FD_REGION.
fd_address() {
  aws ec2 describe-addresses --region "$FD_REGION" --filters "Name=tag:Project,Values=${PREFIX}" \
    --query 'Addresses[0].[AllocationId,PublicIp]' --output text
}

# The scripts the front door runs to launch the GPU server, copied to S3.
upload_scripts() {
  local t; t="$(mktemp -d)"
  tar -czf "$t/ec2.tgz" -C "$HERE" ec2.env common.sh start.sh userdata.sh deadman.sh frontdoor.py frontdoor_events.py
  aws s3 cp "$t/ec2.tgz" "s3://${PREFIX}-${ACCOUNT_ID}-${FD_REGION}/frontdoor/ec2.tgz" \
    --region "$FD_REGION" --only-show-errors
  rm -rf "$t"
}

# Find a live GPU server in any region; sets ID and switches to its region.
# With several running it takes the first found, or the one named in
# BURST_INSTANCE (e.g. BURST_INSTANCE=i-0abc ./logs.sh; ./status.sh lists them).
find_instance() {
  local r id
  for r in $REGIONS; do
    in_region "$r"
    for id in $(our_instances); do
      if [ -z "${BURST_INSTANCE:-}" ] || [ "$id" = "$BURST_INSTANCE" ]; then ID="$id"; return 0; fi
    done
  done
  echo "No burst instance${BURST_INSTANCE:+ $BURST_INSTANCE} is running (checked: ${REGIONS})."; return 1
}

# The dead-man's schedules in the current region.
deadman_names() {
  aws scheduler list-schedules --group-name "$SCHED_GROUP" --name-prefix ec2-deadman \
    --query 'Schedules[].Name' --output text 2>/dev/null || true
}

# Run a bash script on the instance through AWS Systems Manager and print
# its output. No open ports or SSH needed. Args: instance id, script text,
# max seconds to wait (default 120).
on_instance() {
  local id="$1" script="$2" max="${3:-120}" b64 params cmd st waited=0
  b64="$(printf '%s' "$script" | base64 -w0)"
  params="$(jq -cn --arg c "echo $b64 | base64 -d | bash" --arg t "$max" \
    '{commands:[$c], executionTimeout:[$t]}')"
  cmd="$(aws ssm send-command --instance-ids "$id" --document-name AWS-RunShellScript \
    --parameters "$params" --query Command.CommandId --output text 2>/dev/null)" || return 1
  while :; do
    sleep 3; waited=$((waited + 3))
    st="$(aws ssm get-command-invocation --command-id "$cmd" --instance-id "$id" \
      --query Status --output text 2>/dev/null || echo Pending)"
    case "$st" in Success|Failed|TimedOut|Cancelled) break ;; esac
    [ "$waited" -ge $((max + 30)) ] && break
  done
  aws ssm get-command-invocation --command-id "$cmd" --instance-id "$id" \
    --query StandardOutputContent --output text 2>/dev/null
  [ "$st" = Success ] && return 0
  aws ssm get-command-invocation --command-id "$cmd" --instance-id "$id" \
    --query StandardErrorContent --output text 2>/dev/null | tail -15 >&2
  return 1
}

# AWS-side dead-man's switch: terminate this instance at a UTC time. One
# schedule per instance, in the instance's region; it deletes itself after
# it fires. Moves an existing schedule in place; if that isn't possible,
# replaces it.
arm_deadman() {  # instance id, "YYYY-MM-DDTHH:MM:SS"
  local a=(--group-name "$SCHED_GROUP" --name "ec2-deadman-$1"
    --schedule-expression "at($2)" --schedule-expression-timezone UTC
    --flexible-time-window Mode=OFF --action-after-completion DELETE
    --target "$(jq -cn --arg role "$SCHED_ROLE_ARN" --arg input "{\"InstanceIds\":[\"$1\"]}" \
      '{Arn:"arn:aws:scheduler:::aws-sdk:ec2:terminateInstances", RoleArn:$role, Input:$input,
        RetryPolicy:{MaximumRetryAttempts:5, MaximumEventAgeInSeconds:3600}}')")
  aws scheduler update-schedule "${a[@]}" >/dev/null 2>&1 && return 0
  aws scheduler delete-schedule --group-name "$SCHED_GROUP" --name "ec2-deadman-$1" >/dev/null 2>&1 || true
  aws scheduler create-schedule "${a[@]}" >/dev/null
}

# Set an instance's dead-man's switch to DEADMAN_MINUTES from now (in the
# current region). Sets DEADMAN_AT.
renew_deadman() {  # instance id
  DEADMAN_AT="$(date -u -d "+${DEADMAN_MINUTES} minutes" +%Y-%m-%dT%H:%M:%S)"
  arm_deadman "$1" "$DEADMAN_AT"
}
