#!/usr/bin/env bash
# Puts what a GPU server loads at boot inside AWS, in every region in
# REGIONS (ec2.env), so a start takes minutes and runs exactly what the
# pilot runs:
#   - an S3 bucket for the model files
#   - an ECR repository holding a byte-for-byte copy of the pilot's vLLM image
#   - the model files, copied from the first region's bucket (the first
#     region's own copy is uploaded from the cluster: README.md in this folder, setup step 3)
#   - the uploader role creds.sh uses for that upload
# Run it at first setup, after adding a region, and after changing VLLM_TAG.
# Safe to re-run: anything already there is skipped.
source "$(dirname "$0")/common.sh"
T="$(mktemp -d)"
FIRST_BUCKET="${PREFIX}-${ACCOUNT_ID}-${FD_REGION}"

log "Role ${UPLOADER_ROLE} (may only write the model files; for creds.sh)"
cat > "$T/up.json" <<J
{"Version":"2012-10-17","Statement":[
 {"Effect":"Allow","Action":["s3:PutObject","s3:GetObject","s3:AbortMultipartUpload"],"Resource":"arn:aws:s3:::${PREFIX}-${ACCOUNT_ID}-*/${WEIGHTS_DIR}/*"},
 {"Effect":"Allow","Action":["s3:ListBucket"],"Resource":"arn:aws:s3:::${PREFIX}-${ACCOUNT_ID}-*"}
]}
J
# People in this account assume it (the UW organization blocks IAM users,
# so there are no long-lived keys to hand out).
aws iam get-role --role-name "$UPLOADER_ROLE" >/dev/null 2>&1 || aws iam create-role --role-name "$UPLOADER_ROLE" \
  --assume-role-policy-document "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Principal\":{\"AWS\":\"arn:aws:iam::${ACCOUNT_ID}:root\"},\"Action\":\"sts:AssumeRole\"}]}" >/dev/null
aws iam put-role-policy --role-name "$UPLOADER_ROLE" --policy-name "$UPLOADER_ROLE" --policy-document "file://$T/up.json"

have_weights() { aws s3 ls "s3://$1/${WEIGHTS_DIR}/config.json" --region "$2" >/dev/null 2>&1; }

for r in $REGIONS; do
  in_region "$r"
  log "Region ${R}"

  if aws s3api head-bucket --bucket "$BUCKET" 2>/dev/null; then echo "  bucket: ok (s3://${BUCKET})"
  else
    if [ "$R" = us-east-1 ]; then aws s3api create-bucket --bucket "$BUCKET" >/dev/null
    else aws s3api create-bucket --bucket "$BUCKET" --create-bucket-configuration LocationConstraint="$R" >/dev/null; fi
    echo "  bucket: created s3://${BUCKET}"
  fi
  aws s3api put-public-access-block --bucket "$BUCKET" \
    --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true

  aws ecr describe-repositories --repository-names "$ECR_REPO" >/dev/null 2>&1 \
    || aws ecr create-repository --repository-name "$ECR_REPO" >/dev/null
  if aws ecr describe-images --repository-name "$ECR_REPO" --image-ids "imageTag=${VLLM_TAG}" >/dev/null 2>&1; then
    echo "  image: ok"
  else
    if ! command -v crane >/dev/null; then
      echo "  installing crane (copies container images) to ~/bin"
      mkdir -p ~/bin
      curl -sL https://github.com/google/go-containerregistry/releases/download/v0.20.2/go-containerregistry_Linux_x86_64.tar.gz \
        | tar xz -C ~/bin crane
      export PATH="$HOME/bin:$PATH"
    fi
    aws ecr get-login-password | crane auth login "$ECR_HOST" -u AWS --password-stdin
    echo "  image: copying ${VLLM_IMAGE} (several minutes)"
    crane copy --platform linux/amd64 "$VLLM_IMAGE" "$IMAGE"
    echo "  image: copied"
  fi

  if have_weights "$BUCKET" "$R"; then echo "  model files: ok"
  elif [ "$R" = "$FD_REGION" ]; then
    echo "  model files: MISSING. Upload them from the cluster (README.md in this folder, setup step 3), then re-run this."
  elif have_weights "$FIRST_BUCKET" "$FD_REGION"; then
    echo "  model files: copying from ${FD_REGION} (several minutes, about \$1)"
    aws s3 sync "s3://${FIRST_BUCKET}/${WEIGHTS_DIR}/" "s3://${BUCKET}/${WEIGHTS_DIR}/" \
      --source-region "$FD_REGION" --region "$R" --only-show-errors
    echo "  model files: copied"
  else
    echo "  model files: MISSING here and in ${FD_REGION}. Upload to ${FD_REGION} first (README.md in this folder, setup step 3), then re-run this."
  fi
done
echo
echo "Done. Next: ./setup.sh"
