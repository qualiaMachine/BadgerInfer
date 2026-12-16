#!/usr/bin/env bash
# One time. Creates the S3 bucket, the ECR repo and four roles:
#   - SageMaker execution role: read the weights, pull the image, write logs
#   - Scheduler role: may only delete this endpoint and its inference component
#   - Gateway role: may only invoke this endpoint
#   - Uploader role: may only write the weights prefix
# The gateway and uploader are roles, not IAM users: the UW organization
# blocks creating IAM users (no long-lived keys). creds.sh hands out
# 1-hour credentials for them. Safe to re-run; existing items are skipped.
source "$(dirname "$0")/common.sh"
T="$(mktemp -d)"
# Role policies cover this setup's resources in ANY region, so running this
# again for a second region (when the first is out of GPUs) doesn't cut off
# the first. Names still pin them to this prototype's bucket/repo/endpoint.
ANY_BUCKETS="arn:aws:s3:::${PREFIX}-${ACCOUNT_ID}-*"
SM_ANY="arn:aws:sagemaker:*:${ACCOUNT_ID}"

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
# A role people in this account can assume (with their own permission to
# call sts:AssumeRole), for short-lived credentials from creds.sh.
make_account_role() {  # name, policy file
  aws iam get-role --role-name "$1" >/dev/null 2>&1 || aws iam create-role --role-name "$1" \
    --assume-role-policy-document "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Principal\":{\"AWS\":\"arn:aws:iam::${ACCOUNT_ID}:root\"},\"Action\":\"sts:AssumeRole\"}]}" >/dev/null
  aws iam put-role-policy --role-name "$1" --policy-name "$1" --policy-document "file://$2"
}

log "Role ${EXEC_ROLE}"
cat > "$T/exec.json" <<EOF
{"Version":"2012-10-17","Statement":[
 {"Effect":"Allow","Action":["s3:GetObject"],"Resource":"${ANY_BUCKETS}/${WEIGHTS_DIR}/*"},
 {"Effect":"Allow","Action":["s3:ListBucket","s3:GetBucketLocation"],"Resource":"${ANY_BUCKETS}"},
 {"Effect":"Allow","Action":["ecr:GetAuthorizationToken"],"Resource":"*"},
 {"Effect":"Allow","Action":["ecr:BatchGetImage","ecr:GetDownloadUrlForLayer","ecr:BatchCheckLayerAvailability"],"Resource":"arn:aws:ecr:*:${ACCOUNT_ID}:repository/${ECR_REPO}"},
 {"Effect":"Allow","Action":["logs:CreateLogGroup","logs:CreateLogStream","logs:PutLogEvents","logs:DescribeLogStreams"],"Resource":"arn:aws:logs:*:${ACCOUNT_ID}:log-group:/aws/sagemaker/*"},
 {"Effect":"Allow","Action":["cloudwatch:PutMetricData"],"Resource":"*"}
]}
EOF
make_role "$EXEC_ROLE" sagemaker.amazonaws.com "$T/exec.json"

log "Role ${SCHED_ROLE}"
cat > "$T/sched.json" <<EOF
{"Version":"2012-10-17","Statement":[
 {"Effect":"Allow","Action":["sagemaker:DeleteInferenceComponent"],"Resource":"${SM_ANY}:inference-component/${IC}"},
 {"Effect":"Allow","Action":["sagemaker:DeleteEndpoint"],"Resource":"${SM_ANY}:endpoint/${ENDPOINT}"}
]}
EOF
make_role "$SCHED_ROLE" scheduler.amazonaws.com "$T/sched.json"

log "Role ${GATEWAY_ROLE}"
cat > "$T/gw.json" <<EOF
{"Version":"2012-10-17","Statement":[
 {"Effect":"Allow","Action":["sagemaker:InvokeEndpoint","sagemaker:InvokeEndpointWithResponseStream"],
  "Resource":["${SM_ANY}:endpoint/${ENDPOINT}","${SM_ANY}:inference-component/${IC}"]}
]}
EOF
make_account_role "$GATEWAY_ROLE" "$T/gw.json"

log "Role ${UPLOADER_ROLE}"
cat > "$T/up.json" <<EOF
{"Version":"2012-10-17","Statement":[
 {"Effect":"Allow","Action":["s3:PutObject","s3:GetObject","s3:AbortMultipartUpload"],"Resource":"${ANY_BUCKETS}/${WEIGHTS_DIR}/*"},
 {"Effect":"Allow","Action":["s3:ListBucket"],"Resource":"${ANY_BUCKETS}"}
]}
EOF
make_account_role "$UPLOADER_ROLE" "$T/up.json"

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
