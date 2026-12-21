#!/usr/bin/env bash
# One time, and again after changing REGIONS or any script (the front door
# runs copies of start.sh and friends from S3).
#   ./setup.sh --gateway "x.x.x.x/32"   also sets who may call the front door
#     (the gateway's outbound IP; several CIDRs separated by spaces). It is
#     kept in SSM, not in this public repo, and reused on later runs.
# Creates:
#   - GPU server role: read the weights, pull the image, read the API key, SSM
#   - front door role: launch the GPU server, read the API key, SSM
#   - scheduler role: may only terminate instances tagged Project=<PREFIX>
#   - the front door's fixed IP and security group (443 from --gateway only)
#   - per region: GPU security group (PORT from the front door only), API key
# Checks each region already has the weights and the image (storage.sh).
# Safe to re-run.
source "$(dirname "$0")/common.sh"
NEW_CIDRS=""
case "${1:-}" in
  --gateway) NEW_CIDRS="${2:?--gateway needs CIDRs, e.g. \"x.x.x.x/32\"}" ;;
  "") ;;
  *) sed -n '2,7p' "$0"; exit 1 ;;
esac
T="$(mktemp -d)"
trust() { echo "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Principal\":{\"Service\":\"$1\"},\"Action\":\"sts:AssumeRole\"}]}"; }
ec2_role() {  # name, policy file: role + instance profile + SSM access
  aws iam get-role --role-name "$1" >/dev/null 2>&1 \
    || aws iam create-role --role-name "$1" --assume-role-policy-document "$(trust ec2.amazonaws.com)" >/dev/null
  aws iam put-role-policy --role-name "$1" --policy-name "$1" --policy-document "file://$2"
  # Lets test.sh/logs.sh run commands on the server without SSH or open ports.
  aws iam attach-role-policy --role-name "$1" --policy-arn arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore
  if ! aws iam get-instance-profile --instance-profile-name "$1" >/dev/null 2>&1; then
    aws iam create-instance-profile --instance-profile-name "$1" >/dev/null
    aws iam add-role-to-instance-profile --instance-profile-name "$1" --role-name "$1"
    echo "  (new instance profile: wait ~10 s before using it)"
  fi
}

log "Role ${ROLE} (the GPU server's own permissions)"
cat > "$T/gpu.json" <<J
{"Version":"2012-10-17","Statement":[
 {"Effect":"Allow","Action":["s3:GetObject"],"Resource":"arn:aws:s3:::${PREFIX}-${ACCOUNT_ID}-*/${WEIGHTS_DIR}/*"},
 {"Effect":"Allow","Action":["s3:ListBucket"],"Resource":"arn:aws:s3:::${PREFIX}-${ACCOUNT_ID}-*"},
 {"Effect":"Allow","Action":["ecr:GetAuthorizationToken"],"Resource":"*"},
 {"Effect":"Allow","Action":["ecr:BatchGetImage","ecr:GetDownloadUrlForLayer","ecr:BatchCheckLayerAvailability"],"Resource":"arn:aws:ecr:*:${ACCOUNT_ID}:repository/${ECR_REPO}"},
 {"Effect":"Allow","Action":["ssm:GetParameter"],"Resource":"arn:aws:ssm:*:${ACCOUNT_ID}:parameter${KEY_PARAM}"}
]}
J
ec2_role "$ROLE" "$T/gpu.json"

log "Role ${FD_ROLE} (the front door: may launch the GPU server and save its event log)"
types_json="$(printf '%s\n' $INSTANCE_TYPES | jq -R . | jq -cs .)"
cat > "$T/fd.json" <<J
{"Version":"2012-10-17","Statement":[
 {"Effect":"Allow","Action":"ec2:RunInstances","Resource":"arn:aws:ec2:*:${ACCOUNT_ID}:instance/*",
  "Condition":{"StringEquals":{"ec2:InstanceType":${types_json},"aws:RequestTag/Project":"${PREFIX}","aws:RequestTag/Role":"gpu"}}},
 {"Effect":"Allow","Action":"ec2:RunInstances","Resource":["arn:aws:ec2:*::image/*","arn:aws:ec2:*:${ACCOUNT_ID}:subnet/*",
  "arn:aws:ec2:*:${ACCOUNT_ID}:network-interface/*","arn:aws:ec2:*:${ACCOUNT_ID}:security-group/*","arn:aws:ec2:*:${ACCOUNT_ID}:volume/*",
  "arn:aws:ec2:*:${ACCOUNT_ID}:spot-instances-request/*"]},
 {"Effect":"Allow","Action":"ec2:CreateTags","Resource":"*","Condition":{"StringEquals":{"ec2:CreateAction":"RunInstances"}}},
 {"Effect":"Allow","Action":["ec2:DescribeInstances","ec2:DescribeImages","ec2:DescribeSecurityGroups","ec2:DescribeInstanceTypeOfferings","ec2:DescribeSubnets"],"Resource":"*"},
 {"Effect":"Allow","Action":"iam:PassRole","Resource":["arn:aws:iam::${ACCOUNT_ID}:role/${ROLE}","arn:aws:iam::${ACCOUNT_ID}:role/${SCHED_ROLE}"]},
 {"Effect":"Allow","Action":"ssm:GetParameter","Resource":["arn:aws:ssm:*:${ACCOUNT_ID}:parameter${KEY_PARAM}","arn:aws:ssm:*::parameter/aws/service/*",
  "arn:aws:ssm:*:${ACCOUNT_ID}:parameter${FD_CERT_PARAM}","arn:aws:ssm:*:${ACCOUNT_ID}:parameter${FD_TLSKEY_PARAM}"]},
 {"Effect":"Allow","Action":["scheduler:CreateSchedule","scheduler:UpdateSchedule","scheduler:DeleteSchedule"],"Resource":"arn:aws:scheduler:*:${ACCOUNT_ID}:schedule/${SCHED_GROUP}/*"},
 {"Effect":"Allow","Action":"s3:GetObject","Resource":"arn:aws:s3:::${PREFIX}-${ACCOUNT_ID}-${FD_REGION}/frontdoor/*"},
 {"Effect":"Allow","Action":"s3:PutObject","Resource":"arn:aws:s3:::${PREFIX}-${ACCOUNT_ID}-${FD_REGION}/frontdoor/events.jsonl"},
 {"Effect":"Allow","Action":"s3:ListBucket","Resource":"arn:aws:s3:::${PREFIX}-${ACCOUNT_ID}-*"}
]}
J
ec2_role "$FD_ROLE" "$T/fd.json"

# Spot launches need AWS's own spot role, made once per account.
case " $MARKETS " in *" spot "*)
  aws iam get-role --role-name AWSServiceRoleForEC2Spot >/dev/null 2>&1 \
    || { aws iam create-service-linked-role --aws-service-name spot.amazonaws.com >/dev/null \
         && echo "  created AWS's spot role (AWSServiceRoleForEC2Spot)"; } ;;
esac

log "Role ${SCHED_ROLE} (dead-man's switch)"
aws iam get-role --role-name "$SCHED_ROLE" >/dev/null 2>&1 \
  || aws iam create-role --role-name "$SCHED_ROLE" --assume-role-policy-document "$(trust scheduler.amazonaws.com)" >/dev/null
aws iam put-role-policy --role-name "$SCHED_ROLE" --policy-name "$SCHED_ROLE" --policy-document \
  "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Action\":\"ec2:TerminateInstances\",\"Resource\":\"*\",\"Condition\":{\"StringEquals\":{\"aws:ResourceTag/Project\":\"${PREFIX}\"}}}]}"

default_sg() {  # name, description: the group's id in the default VPC, created if missing
  local vpc sg
  vpc="$(aws ec2 describe-vpcs --filters Name=is-default,Values=true --query 'Vpcs[0].VpcId' --output text)"
  sg="$(aws ec2 describe-security-groups --filters "Name=group-name,Values=$1" "Name=vpc-id,Values=${vpc}" \
    --query 'SecurityGroups[0].GroupId' --output text)"
  [ "$sg" = None ] && sg="$(aws ec2 create-security-group --group-name "$1" --vpc-id "$vpc" \
    --description "$2" --query GroupId --output text)"
  echo "$sg"
}
open_only() {  # security group, port, CIDRs...: reset ingress to exactly these
  local sg="$1" port="$2" old c; shift 2
  old="$(aws ec2 describe-security-groups --group-ids "$sg" --query 'SecurityGroups[0].IpPermissions' --output json)"
  [ "$old" != "[]" ] && aws ec2 revoke-security-group-ingress --group-id "$sg" --ip-permissions "$old" >/dev/null
  for c in "$@"; do
    aws ec2 authorize-security-group-ingress --group-id "$sg" --protocol tcp --port "$port" --cidr "$c" >/dev/null
  done
}

in_region "$FD_REGION"
log "Front door (${R})"
read -r alloc fdip <<<"$(fd_address)"
if [ "$alloc" = None ]; then
  alloc="$(aws ec2 allocate-address --domain vpc \
    --tag-specifications "ResourceType=elastic-ip,Tags=[{Key=Project,Value=${PREFIX}}]" --query AllocationId --output text)"
  read -r alloc fdip <<<"$(fd_address)"
fi
echo "  fixed IP: ${fdip}"
# TLS certificate for the fixed IP, made once and kept in SSM so it survives
# front door replacements. The gateway pins this exact certificate.
cert_ip="$(aws ssm get-parameter --name "$FD_CERT_PARAM" --query Parameter.Value --output text 2>/dev/null \
  | openssl x509 -noout -ext subjectAltName 2>/dev/null | grep -o 'IP Address:[0-9.]*' | cut -d: -f2 || true)"
if [ "$cert_ip" != "$fdip" ]; then
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 3650 \
    -subj "/CN=${PREFIX}" -addext "subjectAltName=IP:${fdip}" -keyout "$T/key.pem" -out "$T/cert.pem" 2>/dev/null
  aws ssm put-parameter --name "$FD_TLSKEY_PARAM" --type SecureString --value="$(cat "$T/key.pem")" --overwrite >/dev/null
  aws ssm put-parameter --name "$FD_CERT_PARAM" --type String --value="$(cat "$T/cert.pem")" --overwrite >/dev/null
  rm -f "$T/key.pem"
  echo "  new TLS certificate (the gateway's copy must be replaced: ./frontdoor.sh cert)"
else
  echo "  TLS certificate: ok (./frontdoor.sh cert prints it)"
fi
sg="$(default_sg "$FD_SG_NAME" "BadgerInfer burst front door")"
if [ -n "$NEW_CIDRS" ]; then
  for c in $NEW_CIDRS; do
    [[ "$c" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}/[0-9]{1,2}$ ]] || { echo "  not a CIDR: $c (want x.x.x.x/32)"; exit 1; }
  done
  aws ssm put-parameter --name "$FD_ALLOW_PARAM" --type String --value "$NEW_CIDRS" --overwrite >/dev/null
fi
cidrs="$(aws ssm get-parameter --name "$FD_ALLOW_PARAM" --query Parameter.Value --output text 2>/dev/null || true)"
# shellcheck disable=SC2086  # one CIDR per word
open_only "$sg" 443 $cidrs
echo "  security group ${sg}: port 443 open to: ${cidrs:-nobody yet (./setup.sh --gateway \"x.x.x.x/32\")}"
upload_scripts
echo "  scripts copied to s3://${BUCKET}/frontdoor/ (./frontdoor.sh update loads them)"

KEY=""
for r in $REGIONS; do
  in_region "$r"
  log "Region ${R}"

  # Prerequisites from storage.sh.
  aws s3 ls "s3://${BUCKET}/${WEIGHTS_DIR}/config.json" >/dev/null 2>&1 \
    && echo "  weights: ok" || echo "  weights: MISSING in s3://${BUCKET}/${WEIGHTS_DIR}/ (run ./storage.sh)"
  aws ecr describe-images --repository-name "$ECR_REPO" --image-ids "imageTag=${VLLM_TAG}" >/dev/null 2>&1 \
    && echo "  image: ok" || echo "  image: MISSING ${IMAGE} (run ./storage.sh)"
  q="$(aws service-quotas get-service-quota --service-code ec2 --quota-code L-DB2E81BA --query Quota.Value --output text 2>/dev/null || echo '?')"
  need="$(aws ec2 describe-instance-types --instance-types $INSTANCE_TYPES --query 'max(InstanceTypes[].VCpuInfo.DefaultVCpus)' --output text 2>/dev/null || echo '?')"
  [ "$need" = '?' ] || need=$(( need * ${MAX_GPU_INSTANCES:-1} ))
  echo "  G/VT vCPU quota: ${q} (need ${need} for ${MAX_GPU_INSTANCES:-1} of the largest of ${INSTANCE_TYPES})"
  case " $MARKETS " in *" spot "*)
    q="$(aws service-quotas get-service-quota --service-code ec2 --quota-code L-3819A6DF --query Quota.Value --output text 2>/dev/null || echo '?')"
    echo "  G/VT spot vCPU quota: ${q} (need ${need})" ;;
  esac

  # API key: one key for all regions, so the gateway config never changes.
  if [ -z "$KEY" ]; then
    KEY="$(aws ssm get-parameter --name "$KEY_PARAM" --with-decryption --query Parameter.Value --output text 2>/dev/null || true)"
  fi
  if [ -z "$KEY" ]; then KEY="sk-burst-$(openssl rand -hex 24)"; echo "  new API key generated"; fi
  aws ssm put-parameter --name "$KEY_PARAM" --type SecureString --value "$KEY" --overwrite >/dev/null
  echo "  API key: stored in SSM ${KEY_PARAM}"

  # GPU server: only the front door may reach vLLM.
  sg="$(default_sg "$SG_NAME" "BadgerInfer burst vLLM")"
  open_only "$sg" "$PORT" "${fdip}/32"
  echo "  GPU security group ${sg}: port ${PORT} open to the front door (${fdip}) only"

  # Fixed IPs used to belong to the GPU server; only the front door needs one now.
  if [ "$R" != "$FD_REGION" ]; then
    for a in $(aws ec2 describe-addresses --filters "Name=tag:Project,Values=${PREFIX}" \
        --query 'Addresses[?AssociationId==null].AllocationId' --output text); do
      aws ec2 release-address --allocation-id "$a" && echo "  released unused fixed IP ${a}"
    done
  fi

  aws scheduler get-schedule-group --name "$SCHED_GROUP" >/dev/null 2>&1 \
    || aws scheduler create-schedule-group --name "$SCHED_GROUP" >/dev/null
done

rm -rf "$T"
echo
echo "Done. Fix anything marked MISSING. Then ./frontdoor.sh up (first time) or ./frontdoor.sh update."
