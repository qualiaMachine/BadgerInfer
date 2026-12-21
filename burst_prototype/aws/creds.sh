#!/usr/bin/env bash
# Prints 1-hour credentials that can only upload the model files, plus the
# bucket's name, as lines to paste into the upload workspace on the cluster
# (README.md in this folder, setup step 3). They can't be revoked early, which is why the
# uploader role can do nothing else.
source "$(dirname "$0")/common.sh"

read -r id secret token expires < <(aws sts assume-role \
  --role-arn "arn:aws:iam::${ACCOUNT_ID}:role/${UPLOADER_ROLE}" \
  --role-session-name "${UPLOADER_ROLE}-$(date +%s)" --duration-seconds 3600 \
  --query 'Credentials.[AccessKeyId,SecretAccessKey,SessionToken,Expiration]' --output text)

echo "# Paste into the upload workspace. Expires ${expires}."
echo "export AWS_ACCESS_KEY_ID=${id}"
echo "export AWS_SECRET_ACCESS_KEY=${secret}"
echo "export AWS_SESSION_TOKEN=${token}"
echo "export AWS_DEFAULT_REGION=${FD_REGION}"
echo "BUCKET=${PREFIX}-${ACCOUNT_ID}-${FD_REGION}"
