#!/usr/bin/env bash
# Boot log, the last vLLM log lines and GPU memory, via Systems Manager.
#   ./logs.sh        last 40 vLLM lines
#   ./logs.sh 200    last 200
source "$(dirname "$0")/common.sh"
find_instance
echo "${ID} in ${R}"
on_instance "$ID" "echo '== boot'; cat /var/log/burst-boot.log; echo '== vLLM'; docker logs --tail ${1:-40} vllm 2>&1; echo '== GPU'; nvidia-smi --query-gpu=name,memory.used,memory.total,utilization.gpu --format=csv,noheader" 60 \
  || echo "(Systems Manager can't reach it yet: it registers 1-2 min after boot.)"
