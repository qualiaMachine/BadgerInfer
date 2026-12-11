#!/usr/bin/env bash
# One time. Creates the S3 bucket, the ECR repo, two roles and two users:
#   - SageMaker execution role: read the weights, pull the image, write logs
#   - Scheduler role: may only delete this endpoint and its inference component
#   - Gateway user: may only invoke this endpoint (its keys go in GitLab)
#   - Uploader user: may only write the weights prefix (keys deleted after upload)
# Safe to re-run; existing items are skipped.
source "$(dirname "$0")/common.sh"
T="$(mktemp -d)"

log "S3 bucket s3://${BUCKET}"
if ! aws s3api head-bucket --bucket "$BUCKET" 2>/dev/null; then
  if [ "$REGION" = us-east-1 ]; then aws s3api create-bucket --bucket "$BUCKET" >/dev/null
  else aws s3api create-bucket --bucket "$BUCKET" --create-bucket-configuration LocationConstraint="$REGION" >/dev/null; fi
fi
aws s3api put-public-access-block --bucket "$BUCKET" \
  --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true

log "ECR repo ${ECR_REPO}"
aws ecr describe-repositories --repository-names "$ECR_REPO" >/dev/null 2>&1 \
  || aws ecr create-repository --repository-name "$ECR_REPO" >/dev/null

make_role() {  # name, service principal, policy file
  aws iam get-role --role-name "$1" >/dev/null 2>&1 || aws iam create-role --role-name "$1" \
    --assume-role-policy-document "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Principal\":{\"Service\":\"$2\"},\"Action\":\"sts:AssumeRole\"}]}" >/dev/null
  aws iam put-role-policy --role-name "$1" --policy-name "$1" --policy-document "file://$3"
}
make_user() {  # name, policy file
  aws iam get-user --user-name "$1" >/dev/null 2>&1 || aws iam create-user --user-name "$1" >/dev/null
  aws iam put-user-policy --user-name "$1" --policy-name "$1" --policy-document "file://$2"
}

log "Role ${EXEC_ROLE}"
cat > "$T/exec.json" <<EOF
{"Version":"2012-10-17","Statement":[
 {"Effect":"Allow","Action":["s3:GetObject"],"Resource":"arn:aws:s3:::${BUCKET}/${WEIGHTS_DIR}/*"},
 {"Effect":"Allow","Action":["s3:ListBucket","s3:GetBucketLocation"],"Resource":"arn:aws:s3:::${BUCKET}"},
 {"Effect":"Allow","Action":["ecr:GetAuthorizationToken"],"Resource":"*"},
 {"Effect":"Allow","Action":["ecr:BatchGetImage","ecr:GetDownloadUrlForLayer","ecr:BatchCheckLayerAvailability"],"Resource":"arn:aws:ecr:${REGION}:${ACCOUNT_ID}:repository/${ECR_REPO}"},
 {"Effect":"Allow","Action":["logs:CreateLogGroup","logs:CreateLogStream","logs:PutLogEvents","logs:DescribeLogStreams"],"Resource":"arn:aws:logs:${REGION}:${ACCOUNT_ID}:log-group:/aws/sagemaker/*"},
 {"Effect":"Allow","Action":["cloudwatch:PutMetricData"],"Resource":"*"}
]}
EOF
make_role "$EXEC_ROLE" sagemaker.amazonaws.com "$T/exec.json"

log "Role ${SCHED_ROLE}"
cat > "$T/sched.json" <<EOF
{"Version":"2012-10-17","Statement":[
 {"Effect":"Allow","Action":["sagemaker:DeleteInferenceComponent"],"Resource":"${SM_ARN}:inference-component/${IC}"},
 {"Effect":"Allow","Action":["sagemaker:DeleteEndpoint"],"Resource":"${SM_ARN}:endpoint/${ENDPOINT}"}
]}
EOF
make_role "$SCHED_ROLE" scheduler.amazonaws.com "$T/sched.json"

log "User ${GATEWAY_USER}"
cat > "$T/gw.json" <<EOF
{"Version":"2012-10-17","Statement":[
 {"Effect":"Allow","Action":["sagemaker:InvokeEndpoint","sagemaker:InvokeEndpointWithResponseStream"],
  "Resource":["${SM_ARN}:endpoint/${ENDPOINT}","${SM_ARN}:inference-component/${IC}"]}
]}
EOF
make_user "$GATEWAY_USER" "$T/gw.json"

log "User ${UPLOADER_USER}"
cat > "$T/up.json" <<EOF
{"Version":"2012-10-17","Statement":[
 {"Effect":"Allow","Action":["s3:PutObject","s3:GetObject","s3:AbortMultipartUpload"],"Resource":"arn:aws:s3:::${BUCKET}/${WEIGHTS_DIR}/*"},
 {"Effect":"Allow","Action":["s3:ListBucket"],"Resource":"arn:aws:s3:::${BUCKET}"}
]}
EOF
make_user "$UPLOADER_USER" "$T/up.json"

log "Scheduler group ${SCHED_GROUP}"
aws scheduler get-schedule-group --name "$SCHED_GROUP" >/dev/null 2>&1 \
  || aws scheduler create-schedule-group --name "$SCHED_GROUP" >/dev/null

log "Nightly backstop: ${BACKSTOP_CRON} ${BACKSTOP_TZ}"
for pair in "backstop-ic deleteInferenceComponent {\"InferenceComponentName\":\"$IC\"}" \
            "backstop-endpoint deleteEndpoint {\"EndpointName\":\"$ENDPOINT\"}"; do
  read -r name action input <<<"$pair"
  expr="$BACKSTOP_CRON"
  # The endpoint delete runs 10 minutes after the inference component delete.
  [ "$name" = backstop-endpoint ] && expr="$(sed -E 's/^cron\(0 /cron(10 /' <<<"$BACKSTOP_CRON")"
  aws scheduler delete-schedule --group-name "$SCHED_GROUP" --name "$name" >/dev/null 2>&1 || true
  aws scheduler create-schedule --group-name "$SCHED_GROUP" --name "$name" \
    --schedule-expression "$expr" --schedule-expression-timezone "$BACKSTOP_TZ" \
    --flexible-time-window Mode=OFF \
    --target "$(jq -cn --arg arn "arn:aws:scheduler:::aws-sdk:sagemaker:$action" \
      --arg role "$SCHED_ROLE_ARN" --arg input "$input" \
      '{Arn:$arn, RoleArn:$role, Input:$input, RetryPolicy:{MaximumRetryAttempts:5, MaximumEventAgeInSeconds:3600}}')" >/dev/null
done

rm -rf "$T"
echo
echo "Done. Bucket: s3://${BUCKET}   Image will be: ${SM_IMAGE}"
