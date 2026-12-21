# shellcheck shell=bash
# Boot script for the burst server. start.sh prepends the settings
# (REGION, BUCKET, IMAGE, ...) as shell variables. Runs once, as root.
# Progress goes to /var/log/burst-boot.log, which start.sh and logs.sh read.
set -uo pipefail
L=/var/log/burst-boot.log
say() { echo "$(date -u +%H:%M:%S) $*" | tee -a "$L"; }
say "booted"

# Safety first. Shutting down terminates this instance (start.sh sets that),
# so each of these ends all billing for it.
shutdown -h "+$((LIFETIME_HOURS * 60))" "burst lifetime reached" 2>/dev/null
systemd-run --unit=burst-backstop --on-calendar="*-*-* ${BACKSTOP_TIME} ${BACKSTOP_TZ}" /sbin/shutdown -h now >/dev/null
say "safety: lifetime ${LIFETIME_HOURS} h, nightly shutdown ${BACKSTOP_TIME} ${BACKSTOP_TZ}"

# Fast local disk for the weights: the instance's NVMe drive if it has one.
DIR=/opt/dlami/nvme
if ! mountpoint -q "$DIR"; then
  dev="$(lsblk -dpno NAME,MODEL | awk '/Instance Storage/ {print $1; exit}')"
  if [ -n "$dev" ] && [ -z "$(lsblk -no MOUNTPOINT "$dev" | tr -d '[:space:]')" ]; then
    mkfs.xfs -f "$dev" >/dev/null && mkdir -p /mnt/fast && mount "$dev" /mnt/fast && DIR=/mnt/fast
  else
    DIR=/var/lib/burst
  fi
fi
W="$DIR/model"; mkdir -p "$W"
say "weights go to $W"

# API key, readable by root only. vLLM reads VLLM_API_KEY.
KEY="$(aws ssm get-parameter --region "$REGION" --name "$KEY_PARAM" --with-decryption --query Parameter.Value --output text)"
install -m 600 /dev/null /etc/burst.env
echo "VLLM_API_KEY=$KEY" > /etc/burst.env

# vLLM speaks HTTPS, so the API key and prompts are encrypted between the
# front door and here. Self-signed: the front door checks the API key, not
# the certificate, and only it can connect (security group).
mkdir -p /etc/burst-tls && chmod 700 /etc/burst-tls
openssl req -x509 -newkey rsa:2048 -nodes -days 30 -subj "/CN=${PREFIX:-burst}-gpu" \
  -keyout /etc/burst-tls/key.pem -out /etc/burst-tls/cert.pem 2>/dev/null

systemctl start docker
aws ecr get-login-password --region "$REGION" | docker login -u AWS --password-stdin "$ECR_HOST" >/dev/null
say "pulling image and downloading weights in parallel"
( docker pull -q "$IMAGE" >/var/log/burst-pull.log 2>&1 && say "image pulled" || say "IMAGE PULL FAILED (see /var/log/burst-pull.log)" ) &
pull=$!
aws configure set default.s3.max_concurrent_requests 64
if aws s3 sync "s3://${BUCKET}/${WEIGHTS_DIR}/" "$W/" --exclude '.cache/*' --only-show-errors --region "$REGION"; then
  say "weights downloaded ($(du -sh "$W" | cut -f1))"
else
  say "WEIGHT DOWNLOAD FAILED"
fi
wait "$pull"
nvidia-smi --query-gpu=name,driver_version,memory.total --format=csv,noheader | sed 's/^/GPU: /' | tee -a "$L"

# shellcheck disable=SC2086  # VLLM_ARGS is meant to split into arguments
docker run -d --name vllm --gpus all --ipc=host --restart unless-stopped \
  -p "${PORT}:8000" -v "$W:/model:ro" -v /etc/burst-tls:/tls:ro -e HF_HUB_OFFLINE=1 --env-file /etc/burst.env \
  "$IMAGE" /model --host 0.0.0.0 --port 8000 --ssl-keyfile /tls/key.pem --ssl-certfile /tls/cert.pem $VLLM_ARGS >/dev/null \
  && say "vLLM starting" || say "DOCKER RUN FAILED"

# Idle watchdog: shut down after IDLE_MINUTES straight minutes with no
# running or waiting requests. While vLLM is still starting it doesn't
# count, for up to 30 min; after that an unresponsive vLLM counts as idle,
# so a server that never comes up still goes away.
cat > /usr/local/bin/burst-idle <<W
#!/bin/bash
idle=0; start=\$(date +%s)
while sleep 60; do
  if m=\$(curl -skf https://localhost:${PORT}/metrics); then
    busy=\$(echo "\$m" | awk '/^vllm:num_requests_(running|waiting)[{ ]/ {s+=\$NF} END {printf "%d", s}')
  else
    [ \$(( \$(date +%s) - start )) -lt 1800 ] && continue
    busy=0
  fi
  if [ "\$busy" -gt 0 ]; then idle=0; else idle=\$((idle + 1)); fi
  if [ \$idle -ge ${IDLE_MINUTES} ]; then
    echo "\$(date -u +%H:%M:%S) idle ${IDLE_MINUTES} min, shutting down" >> $L
    /sbin/shutdown -h now
  fi
done
W
chmod +x /usr/local/bin/burst-idle
systemd-run --unit=burst-idle /usr/local/bin/burst-idle >/dev/null
say "idle watchdog on (${IDLE_MINUTES} min)"

for _ in $(seq 1 180); do
  if curl -skf "https://localhost:${PORT}/health" >/dev/null; then say "READY"; exit 0; fi
  if [ "$(docker inspect -f '{{.State.Running}}' vllm 2>/dev/null)" != true ]; then
    say "VLLM EXITED (./logs.sh shows why)"; exit 1
  fi
  sleep 10
done
say "VLLM NOT READY AFTER 30 MIN (./logs.sh shows why)"
