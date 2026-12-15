#!/usr/bin/env bash
# Prints 1-hour credentials for the uploader or gateway role.
#   ./creds.sh uploader   export lines to paste into the upload workspace
#   ./creds.sh gateway    values for the three BURST_AWS_* GitLab variables
# They expire after 1 hour (AWS's limit when one role assumes another), and
# can't be revoked early, which is why each role can do only one thing.
source "$(dirname "$0")/common.sh"

case "${1:-}" in
  uploader) role="$UPLOADER_ROLE" ;;
  gateway)  role="$GATEWAY_ROLE" ;;
  *) echo "usage: $0 uploader|gateway"; exit 1 ;;
esac

read -r id secret token expires < <(aws sts assume-role \
  --role-arn "arn:aws:iam::${ACCOUNT_ID}:role/${role}" \
  --role-session-name "${role}-$(date +%s)" --duration-seconds 3600 \
  --query 'Credentials.[AccessKeyId,SecretAccessKey,SessionToken,Expiration]' --output text)

if [ "$1" = uploader ]; then
  echo "# Paste into the upload workspace. Expires ${expires}."
  echo "export AWS_ACCESS_KEY_ID=${id}"
  echo "export AWS_SECRET_ACCESS_KEY=${secret}"
  echo "export AWS_SESSION_TOKEN=${token}"
  echo "export AWS_DEFAULT_REGION=${REGION}"
  echo "BUCKET=${BUCKET}"
else
  echo "GitLab CI/CD variables (Protected, Masked). Expire ${expires}."
  echo
  echo "BURST_AWS_ACCESS_KEY_ID      ${id}"
  echo "BURST_AWS_SECRET_ACCESS_KEY  ${secret}"
  echo "BURST_AWS_SESSION_TOKEN      ${token}"
  echo "BURST_AWS_REGION_NAME        ${REGION}"
fi
