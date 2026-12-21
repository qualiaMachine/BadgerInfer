# shellcheck shell=bash
# Boot script for the front door. frontdoor.sh prepends REGION and BUCKET
# as shell variables. Runs once, at first boot, as root.
set -euo pipefail
exec >>/var/log/frontdoor-boot.log 2>&1
trap 'echo "$(date -u +%H:%M:%S) INSTALL FAILED (line $LINENO)"' ERR
echo "$(date -u +%H:%M:%S) booted"

# 2 GB of swap: dnf alone gets killed for lack of memory on 1 GB.
if ! swapon --show | grep -q /swapfile; then
  [ -f /swapfile ] || { dd if=/dev/zero of=/swapfile bs=1M count=2048 status=none; chmod 600 /swapfile; mkswap /swapfile >/dev/null; }
  swapon /swapfile
  grep -q /swapfile /etc/fstab || echo '/swapfile none swap defaults 0 0' >> /etc/fstab
fi
echo "$(date -u +%H:%M:%S) installing packages"

dnf install -y -q python3.11 python3.11-pip jq || dnf install -y -q python3-pip jq
PY="$(command -v python3.11 || command -v python3)"
"$PY" -m pip install -q aiohttp boto3
echo "$(date -u +%H:%M:%S) packages installed"

# The launch scripts and frontdoor.py, from setup.sh's upload.
mkdir -p /opt/burst/ec2
aws s3 cp "s3://${BUCKET}/frontdoor/ec2.tgz" /tmp/ec2.tgz --region "$REGION" --only-show-errors
tar -xzf /tmp/ec2.tgz -C /opt/burst/ec2

# TLS certificate for the fixed IP, from setup.sh. The gateway pins it.
# shellcheck disable=SC1090,SC1091
source <(grep -E '^(PREFIX|FD_CERT_PARAM|FD_TLSKEY_PARAM)=' /opt/burst/ec2/ec2.env)
mkdir -p /etc/frontdoor-tls && chmod 700 /etc/frontdoor-tls
aws ssm get-parameter --region "$REGION" --name "$FD_CERT_PARAM" --query Parameter.Value --output text > /etc/frontdoor-tls/cert.pem
( umask 077; aws ssm get-parameter --region "$REGION" --name "$FD_TLSKEY_PARAM" --with-decryption \
  --query Parameter.Value --output text > /etc/frontdoor-tls/key.pem )

cat > /etc/systemd/system/frontdoor.service <<UNIT
[Unit]
Description=BadgerInfer burst front door
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=/opt/burst/ec2
Environment=AWS_REGION=${REGION} AWS_DEFAULT_REGION=${REGION}
ExecStart=/bin/bash -c 'set -a; source ./ec2.env; exec ${PY} ./frontdoor.py'
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now frontdoor
echo "$(date -u +%H:%M:%S) front door running"
