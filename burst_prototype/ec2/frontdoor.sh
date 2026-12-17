#!/usr/bin/env bash
# The front door: the always-on server the gateway calls.
#   ./frontdoor.sh up       launch it (once) and give it the fixed IP
#   ./frontdoor.sh update   load new scripts from S3 (after ./setup.sh) and restart
#   ./frontdoor.sh check    what it sees: GPU server, ready, launching
#   ./frontdoor.sh wake     ask it to launch the GPU server now
#   ./frontdoor.sh selftest one chat request through the front door, from itself
#                           (asleep: a 503 that counts as demand; 3 in 2 min wake it)
#   ./frontdoor.sh events   summary: wakes, GPU found or not, cold starts, GPU hours, requests
#   ./frontdoor.sh logs     its log and the last launch attempts
#   ./frontdoor.sh cert     its TLS certificate (public), for the gateway to pin
#   ./frontdoor.sh down     terminate it (the fixed IP stays, for next time)
source "$(dirname "$0")/common.sh"
in_region "$FD_REGION"
fd_id() { our_instances frontdoor | awk '{print $1}'; }
on_fd() {  # script: run on the front door through Systems Manager
  local id; id="$(fd_id)"
  [ -n "$id" ] || { echo "No front door. ./frontdoor.sh up"; exit 1; }
  on_instance "$id" "$1" "${2:-60}" || echo "(Systems Manager can't reach it yet: it registers 1-2 min after boot.)"
}
# Calls the front door from itself, with the API key, without printing the key.
local_call() {
  on_fd "set -o pipefail; K=\$(aws ssm get-parameter --region ${R} --name ${KEY_PARAM} --with-decryption --query Parameter.Value --output text)
curl -sk -m 10 -H \"Authorization: Bearer \$K\" https://localhost$1 | jq . && exit 0
echo 'The front door is not answering. Service and install log:'
systemctl status frontdoor --no-pager -n 15 2>&1 | head -25; echo; tail -15 /var/log/frontdoor-boot.log"
}

case "${1:-}" in
up)
  if [ -n "$(fd_id)" ]; then echo "Front door already exists: $(fd_id)"; exit 0; fi
  read -r alloc fdip <<<"$(fd_address)"
  [ "$alloc" = None ] && { echo "No fixed IP: run ./setup.sh"; exit 1; }
  sg="$(aws ec2 describe-security-groups --filters "Name=group-name,Values=${FD_SG_NAME}" --query 'SecurityGroups[0].GroupId' --output text)"
  [ "$sg" = None ] && { echo "No security group: run ./setup.sh"; exit 1; }
  ami="$(aws ssm get-parameter --name "$FD_AMI_PARAM" --query Parameter.Value --output text)"
  T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
  { echo '#!/bin/bash'; printf 'REGION=%q\nBUCKET=%q\n' "$R" "$BUCKET"; cat "$HERE/frontdoor_userdata.sh"; } > "$T/ud.sh"
  log "Launching the front door (${FD_TYPE}) in ${R}"
  id="$(aws ec2 run-instances --instance-type "$FD_TYPE" --image-id "$ami" --security-group-ids "$sg" \
    --iam-instance-profile "Name=${FD_ROLE}" --metadata-options HttpTokens=required \
    --user-data "file://$T/ud.sh" \
    --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=${FD_NAME}},{Key=Project,Value=${PREFIX}},{Key=Role,Value=frontdoor}]" \
    --query 'Instances[0].InstanceId' --output text)"
  echo "  ${id}"
  aws ec2 wait instance-running --instance-ids "$id"
  aws ec2 associate-address --allocation-id "$alloc" --instance-id "$id" >/dev/null
  echo "  fixed IP ${fdip} attached"
  log "Installing (about 2 min)"
  for _ in $(seq 1 40); do
    sleep 15
    out="$(on_instance "$id" "tail -1 /var/log/frontdoor-boot.log 2>/dev/null; systemctl is-active frontdoor" 30 2>/dev/null || true)"
    case "$out" in
      *"front door running"*active*) echo "  running"; break ;;
      *"INSTALL FAILED"*) echo "  install failed:"; on_instance "$id" "tail -15 /var/log/frontdoor-boot.log" 30; exit 1 ;;
    esac
  done
  echo
  echo "Gateway address: https://${fdip}/v1"
  echo "Next: ./frontdoor.sh check"
  ;;
update)
  upload_scripts
  on_fd "aws s3 cp s3://${BUCKET}/frontdoor/ec2.tgz /tmp/ec2.tgz --region ${R} --only-show-errors && tar -xzf /tmp/ec2.tgz -C /opt/burst/ec2 && systemctl restart frontdoor && sleep 3 && systemctl is-active frontdoor"
  ;;
check) local_call /frontdoor/status ;;
cert)  aws ssm get-parameter --name "$FD_CERT_PARAM" --query Parameter.Value --output text ;;
wake)  local_call /frontdoor/wake ;;
selftest)
  # The same path the gateway takes, minus the campus network: key check,
  # forward to the GPU server or 503, demand counting.
  on_fd "K=\$(aws ssm get-parameter --region ${R} --name ${KEY_PARAM} --with-decryption --query Parameter.Value --output text) python3 - <<'X'
import json, os, ssl, time, urllib.request, urllib.error
body = {'model': '${SERVED_NAME}', 'max_tokens': 2000,
        'messages': [{'role': 'user', 'content': 'Say hello in five words.'}]}
req = urllib.request.Request('https://localhost/v1/chat/completions', json.dumps(body).encode(),
                             {'Authorization': 'Bearer ' + os.environ['K'], 'Content-Type': 'application/json'})
t0 = time.time()
try:
    r = json.load(urllib.request.urlopen(req, timeout=300, context=ssl._create_unverified_context()))
    print('200 in %.1f s, answered by AWS: %s' % (time.time() - t0, (r['choices'][0]['message'].get('content') or '').strip()[:200]))
except urllib.error.HTTPError as e:
    print('%d in %.2f s: %s' % (e.code, time.time() - t0, e.read().decode()[:200]))
except urllib.error.URLError as e:
    print('front door not answering:', e.reason)
X" 330 ;;
events) on_fd "python3 /opt/burst/ec2/frontdoor_events.py /var/lib/frontdoor/events.jsonl --days ${2:-30}" ;;
logs)  on_fd "tail -5 /var/log/frontdoor-boot.log; echo; journalctl -u frontdoor -n ${2:-60} --no-pager -o cat" ;;
down)
  id="$(fd_id)"; [ -n "$id" ] || { echo "No front door."; exit 0; }
  aws ec2 terminate-instances --instance-ids "$id" --query 'TerminatingInstances[0].CurrentState.Name' --output text
  echo "Front door terminated. The gateway now gets connection errors for overflow; ./frontdoor.sh up brings it back."
  ;;
*) sed -n '2,10p' "$0"; exit 1 ;;
esac
