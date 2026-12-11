#!/usr/bin/env bash
# Copies the pilot's vLLM image to ECR and changes only its entrypoint.
#
# SageMaker starts containers as `docker run <image> serve` and expects port
# 8080. vLLM already answers /ping and /invocations, so the only change is the
# entrypoint: sh runs vllm on /opt/ml/model (where SageMaker puts the S3
# weights), and the "serve" argument lands in $0, where it is ignored.
# No docker build; layers are copied byte for byte.
source "$(dirname "$0")/common.sh"

if ! command -v crane >/dev/null; then
  log "Installing crane to ~/bin"
  mkdir -p ~/bin
  curl -sL https://github.com/google/go-containerregistry/releases/download/v0.20.2/go-containerregistry_Linux_x86_64.tar.gz \
    | tar xz -C ~/bin crane
  export PATH="$HOME/bin:$PATH"
fi

aws ecr get-login-password | crane auth login "$ECR_HOST" -u AWS --password-stdin

log "Original entrypoint of ${VLLM_IMAGE}"
crane config --platform linux/amd64 "$VLLM_IMAGE" | jq -c '.config.Entrypoint, .config.Cmd'

log "Copying ${VLLM_IMAGE} (amd64) to ECR"
crane copy --platform linux/amd64 "$VLLM_IMAGE" "${ECR_HOST}/${ECR_REPO}:${VLLM_TAG}"

log "Setting the SageMaker entrypoint"
crane mutate "${ECR_HOST}/${ECR_REPO}:${VLLM_TAG}" \
  --entrypoint='/bin/sh,-c,exec vllm serve /opt/ml/model --host 0.0.0.0 --port 8080 $VLLM_ARGS' \
  -t "$SM_IMAGE"

log "New entrypoint"
crane config "$SM_IMAGE" | jq -c '.config.Entrypoint'
echo "Image ready: ${SM_IMAGE}"
