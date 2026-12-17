#!/usr/bin/env bash
# One time (and again after changing ALLOWED_CIDRS or REGIONS). Creates:
#   - instance role: read the weights, pull the image, read the API key, SSM
#   - scheduler role: may only terminate instances tagged Project=<PREFIX>
#   - per region: security group, fixed public IP, API key in SSM
# Checks each region already has the weights and the image from ../sagemaker.
# Safe to re-run.
source "$(dirname "$0")/common.sh"
T="$(mktemp -d)"

log "Role ${ROLE} (the server's own permissions)"
cat > "$T/role.json" <<J
{"Version":"2012-10-17","Statement":[
 {"Effect":"Allow","Action":["s3:GetObject"],"Resource":"arn:aws:s3:::${PREFIX}-${ACCOUNT_ID}-*/${WEIGHTS_DIR}/*"},
 {"Effect":"Allow","Action":["s3:ListBucket"],"Resource":"arn:aws:s3:::${PREFIX}-${ACCOUNT_ID}-*"},
 {"Effect":"Allow","Action":["ecr:GetAuthorizationToken"],"Resource":"*"},
 {"Effect":"Allow","Action":["ecr:BatchGetImage","ecr:GetDownloadUrlForLayer","ecr:BatchCheckLayerAvailability"],"Resource":"arn:aws:ecr:*:${ACCOUNT_ID}:repository/${ECR_REPO}"},
 {"Effect":"Allow","Action":["ssm:GetParameter"],"Resource":"arn:aws:ssm:*:${ACCOUNT_ID}:parameter${KEY_PARAM}"}
]}
J
aws iam get-role --role-name "$ROLE" >/dev/null 2>&1 || aws iam create-role --role-name "$ROLE" \
  --assume-role-policy-document '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"ec2.amazonaws.com"},"Action":"sts:AssumeRole"}]}' >/dev/null
aws iam put-role-policy --role-name "$ROLE" --policy-name "$ROLE" --policy-document "file://$T/role.json"
# Lets test.sh/logs.sh run commands on the server without SSH or open ports.
aws iam attach-role-policy --role-name "$ROLE" --policy-arn arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore
if ! aws iam get-instance-profile --instance-profile-name "$ROLE" >/dev/null 2>&1; then
  aws iam create-instance-profile --instance-profile-name "$ROLE" >/dev/null
  aws iam add-role-to-instance-profile --instance-profile-name "$ROLE" --role-name "$ROLE"
  echo "  (new instance profile: wait ~10 s before the first start.sh)"
fi

log "Role ${SCHED_ROLE} (dead-man's switch)"
aws iam get-role --role-name "$SCHED_ROLE" >/dev/null 2>&1 || aws iam create-role --role-name "$SCHED_ROLE" \
  --assume-role-policy-document '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"scheduler.amazonaws.com"},"Action":"sts:AssumeRole"}]}' >/dev/null
aws iam put-role-policy --role-name "$SCHED_ROLE" --policy-name "$SCHED_ROLE" --policy-document \
  "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Action\":\"ec2:TerminateInstances\",\"Resource\":\"*\",\"Condition\":{\"StringEquals\":{\"aws:ResourceTag/Project\":\"${PREFIX}\"}}}]}"

KEY=""
for r in $REGIONS; do
  in_region "$r"
  log "Region ${R}"

  # Prerequisites from ../sagemaker.
  aws s3 ls "s3://${BUCKET}/${WEIGHTS_DIR}/config.json" >/dev/null 2>&1 \
    && echo "  weights: ok" || echo "  weights: MISSING in s3://${BUCKET}/${WEIGHTS_DIR}/ (see RUNBOOK)"
  aws ecr describe-images --repository-name "$ECR_REPO" --image-ids "imageTag=${VLLM_TAG}" >/dev/null 2>&1 \
    && echo "  image: ok" || echo "  image: MISSING ${IMAGE} (run ../sagemaker/02_image.sh with REGION=${R})"
  q="$(aws service-quotas get-service-quota --service-code ec2 --quota-code L-DB2E81BA --query Quota.Value --output text 2>/dev/null || echo '?')"
  echo "  G/VT vCPU quota: ${q} (need 8 or more)"

  # API key: one key for all regions, so the gateway config never changes.
  if [ -z "$KEY" ]; then
    KEY="$(aws ssm get-parameter --name "$KEY_PARAM" --with-decryption --query Parameter.Value --output text 2>/dev/null || true)"
  fi
  if [ -z "$KEY" ]; then KEY="sk-burst-$(openssl rand -hex 24)"; echo "  new API key generated"; fi
  aws ssm put-parameter --name "$KEY_PARAM" --type SecureString --value "$KEY" --overwrite >/dev/null
  echo "  API key: stored in SSM ${KEY_PARAM}"

  # Security group in the default VPC: only ALLOWED_CIDRS may reach PORT.
  vpc="$(aws ec2 describe-vpcs --filters Name=is-default,Values=true --query 'Vpcs[0].VpcId' --output text)"
  sg="$(aws ec2 describe-security-groups --filters "Name=group-name,Values=${SG_NAME}" "Name=vpc-id,Values=${vpc}" \
    --query 'SecurityGroups[0].GroupId' --output text)"
  if [ "$sg" = None ]; then
    sg="$(aws ec2 create-security-group --group-name "$SG_NAME" --vpc-id "$vpc" \
      --description "BadgerInfer burst vLLM" --query GroupId --output text)"
  fi
  # Reset ingress to exactly ALLOWED_CIDRS.
  old="$(aws ec2 describe-security-groups --group-ids "$sg" --query 'SecurityGroups[0].IpPermissions' --output json)"
  [ "$old" != "[]" ] && aws ec2 revoke-security-group-ingress --group-id "$sg" --ip-permissions "$old" >/dev/null
  for c in $ALLOWED_CIDRS; do
    aws ec2 authorize-security-group-ingress --group-id "$sg" --protocol tcp --port "$PORT" --cidr "$c" >/dev/null
  done
  echo "  security group ${sg}: port ${PORT} open to: ${ALLOWED_CIDRS:-nobody (SSM only)}"

  # Fixed public IP so the gateway's address never changes between starts.
  alloc="$(aws ec2 describe-addresses --filters "Name=tag:Project,Values=${PREFIX}" --query 'Addresses[0].AllocationId' --output text)"
  if [ "$alloc" = None ]; then
    alloc="$(aws ec2 allocate-address --domain vpc \
      --tag-specifications "ResourceType=elastic-ip,Tags=[{Key=Project,Value=${PREFIX}}]" --query AllocationId --output text)"
  fi
  echo "  fixed IP: $(aws ec2 describe-addresses --allocation-ids "$alloc" --query 'Addresses[0].PublicIp' --output text)"

  aws scheduler get-schedule-group --name "$SCHED_GROUP" >/dev/null 2>&1 \
    || aws scheduler create-schedule-group --name "$SCHED_GROUP" >/dev/null
done

rm -rf "$T"
echo
echo "Done. Fix anything marked MISSING before ./start.sh."
