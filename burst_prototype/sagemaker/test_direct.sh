#!/usr/bin/env bash
# Calls the endpoint directly, bypassing the gateway.
#   ./test_direct.sh           short chat request
#   ./test_direct.sh long      long reasoning answer, to probe the 60 s limit
#   ./test_direct.sh stream    same long answer, streamed
source "$(dirname "$0")/common.sh"
T="$(mktemp -d)"

case "${1:-short}" in
  short)  prompt="Say hello in five words."; max=2000; stream=false ;;
  # Qwen4 writes ~160 tokens/s, so 16000 tokens takes well over 60 s.
  long)   prompt="Write a detailed 5000-word explanation of how TCP congestion control works."; max=16000; stream=false ;;
  stream) prompt="Write a detailed 5000-word explanation of how TCP congestion control works."; max=16000; stream=true ;;
  *) echo "usage: $0 [short|long|stream]"; exit 1 ;;
esac

jq -n --arg m "$SERVED_NAME" --arg p "$prompt" --argjson max "$max" --argjson s "$stream" \
  '{model:$m, max_tokens:$max, stream:$s, messages:[{role:"user", content:$p}]}' > "$T/req.json"

start=$(date +%s)
if [ "$stream" = true ]; then
  aws sagemaker-runtime invoke-endpoint-with-response-stream \
    --endpoint-name "$ENDPOINT" --inference-component-name "$IC" \
    --content-type application/json --body "fileb://$T/req.json" "$T/out.txt" \
    && echo "Streamed $(wc -c < "$T/out.txt") bytes. Last lines:" && tail -c 600 "$T/out.txt"
else
  aws sagemaker-runtime invoke-endpoint \
    --endpoint-name "$ENDPOINT" --inference-component-name "$IC" \
    --content-type application/json --body "fileb://$T/req.json" "$T/out.json" >/dev/null \
    && jq '{finish: .choices[0].finish_reason, usage, answer: .choices[0].message.content[0:400]}' "$T/out.json"
fi
echo "Took $(( $(date +%s) - start )) s"
rm -rf "$T"
