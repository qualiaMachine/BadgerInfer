#!/usr/bin/env bash
# Calls vLLM on the server itself, through Systems Manager (no open ports).
#   ./test.sh           short answer
#   ./test.sh long      long answer: measures output speed
#   ./test.sh stream    long answer, streamed: also time to first token
source "$(dirname "$0")/common.sh"
find_instance
mode="${1:-short}"
case "$mode" in short|long|stream) ;; *) echo "usage: $0 [short|long|stream]"; exit 1 ;; esac

py="$(cat <<PY
import json, ssl, time, urllib.request
key = open('/etc/burst.env').read().split('=', 1)[1].strip()
mode = '${mode}'
long = mode != 'short'
body = {'model': '${SERVED_NAME}', 'max_tokens': 16000 if long else 2000, 'stream': mode == 'stream',
        'messages': [{'role': 'user', 'content': 'Write a detailed 5000-word explanation of how TCP congestion control works.' if long else 'Say hello in five words.'}]}
if mode == 'stream':
    body['stream_options'] = {'include_usage': True}
ctx = ssl._create_unverified_context()  # vLLM's self-signed cert, on this machine
req = urllib.request.Request('https://localhost:${PORT}/v1/chat/completions', json.dumps(body).encode(),
                             {'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'})
t0 = time.time()
if mode != 'stream':
    r = json.load(urllib.request.urlopen(req, timeout=1800, context=ctx))
    dt = time.time() - t0
    n = r['usage']['completion_tokens']
    print('finish:', r['choices'][0]['finish_reason'])
    print('answer:', (r['choices'][0]['message'].get('content') or '')[:300])
else:
    first = None; n = 0
    for line in urllib.request.urlopen(req, timeout=1800, context=ctx):
        if not line.startswith(b'data: ') or line.strip() == b'data: [DONE]':
            continue
        d = json.loads(line[6:])
        if d.get('choices') and first is None:
            first = time.time() - t0
        if d.get('usage'):
            n = d['usage']['completion_tokens']
    dt = time.time() - t0
    print('first token after %.1f s' % first)
print('%d output tokens in %.0f s = %.0f tokens/s' % (n, dt, n / dt))
PY
)"
on_instance "$ID" "python3 - <<'X'
${py}
X" 1800
