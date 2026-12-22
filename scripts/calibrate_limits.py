#!/usr/bin/env python3
"""Measure a model and work out its gateway rate limits and burst settings.

    python scripts/calibrate_limits.py --model qwen4-35b-a3b

It sends as many requests at once as the model runs (--max-num-seqs, 8
unless you say otherwise), measures output tokens per second over a few
rounds, and prints each number, how it was derived, and the line to paste
where that number lives. It changes nothing.

The key comes from the OPENAI_API_KEY environment variable. Use the
benchmark key (alias capacity-benchmark), which has no rate limits. Run it
when the model is quiet: other traffic during the run lowers the result,
and the script warns when requests had to wait.

Add --burst to also print the cloud-burst settings (burst_prototype/).

To skip the measurement, give the number another way:

  --tok-s 905                    a number you already have
  --vllm-log vllm.log            vLLM log lines copied from Run:ai (- for stdin)
  --bench-summary summary.csv    output of capacity_bench/pilot/bench.py

The rules, in one place (docs/rate-limits.md explains them):

  model tpm        = tok/s x 60, less 10% headroom, rounded
  per-key share    = model tpm / 4
  key concurrency  = --max-num-seqs
  burst threshold  = 2 x --max-num-seqs
  AWS tpm          = model tpm / 2
"""

import argparse
import csv
import json
import math
import os
import re
import statistics
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

HEADROOM = 0.10        # taken off the measured rate before rounding
KEYS_PER_MODEL = 4     # a key's share is the model tpm divided by this
BURST_QUEUE = 2        # burst threshold = this x max-num-seqs

LOG_LINE = re.compile(
    r"Avg generation throughput:\s*([\d.]+)\s*tokens/s.*?Running:\s*(\d+)\s*reqs")


def round_tpm(x):
    """Round to a quarter of the leading power of ten (48,870 -> 50,000),
    stepping down if that would use up the headroom."""
    step = 10 ** math.floor(math.log10(x)) / 4
    return int(round(x / step) * step), int(step)


def from_vllm_log(text, seqs):
    rates = [float(r) for r, running in LOG_LINE.findall(text) if int(running) == seqs]
    if len(rates) < 3:
        sys.exit(f"Found {len(rates)} log lines with Running: {seqs} reqs; need at least 3. "
                 "Copy more of the log from a busy period, or use the benchmark "
                 "(--bench-summary).")
    return statistics.median(rates), f"median of {len(rates)} vLLM log lines with {seqs} running"


def from_bench(path, seqs):
    rows = [r for r in csv.DictReader(open(path, newline=""))
            if r.get("concurrency") and int(float(r["concurrency"])) == seqs
            and r.get("output_tok_s_total")]
    if not rows:
        sys.exit(f"No row with concurrency {seqs} and output_tok_s_total in {path}. "
                 f"Run the benchmark with --concurrency {seqs}.")
    return (max(float(r["output_tok_s_total"]) for r in rows),
            f"benchmark at concurrency {seqs}")


PROMPT = ("Write a long, detailed essay about the history of bridges. "
          "Keep writing until you are told to stop.")


def one_request(base, headers, model, max_tokens, timeout):
    """One streamed chat request. Returns tokens written, seconds to the
    first token and the finish time, or an error."""
    body = {"model": model, "messages": [{"role": "user", "content": PROMPT}],
            "max_tokens": max_tokens, "stream": True,
            "stream_options": {"include_usage": True}, "ignore_eos": True}
    req = urllib.request.Request(f"{base}/chat/completions", data=json.dumps(body).encode(),
                                 headers={**headers, "Content-Type": "application/json"})
    t0, ttft, tokens = time.perf_counter(), None, None
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            for raw in r:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except ValueError:
                    continue
                for choice in chunk.get("choices") or []:
                    delta = choice.get("delta") or {}
                    if ttft is None and any(delta.get(k) for k in
                                            ("content", "reasoning_content", "reasoning")):
                        ttft = time.perf_counter() - t0
                if chunk.get("usage"):
                    tokens = chunk["usage"].get("completion_tokens")
    except urllib.error.HTTPError as e:
        return {"error": f"HTTP {e.code}: {e.read().decode(errors='replace')[:300]}",
                "status": e.code}
    except Exception as e:  # timeouts, dropped connections
        return {"error": f"{type(e).__name__}: {e}"[:300]}
    return {"tokens": tokens, "ttft": ttft, "end": time.perf_counter()}


def fail(result, base):
    hint = ""
    if result.get("status") == 429:
        hint = ("\nThe key is rate-limited. Use the benchmark key (alias "
                "capacity-benchmark), which has no limits.")
    elif result.get("status") in (401, 403):
        hint = "\nCheck the key in OPENAI_API_KEY and that it may call this model."
    sys.exit(f"Request to {base} failed: {result['error']}{hint}")


def measure(a, seqs):
    base = a.base_url.rstrip("/")
    key = os.environ.get(a.api_key_env, "")
    if not key and "llm-gw01" in base:
        sys.exit(f"Set {a.api_key_env} to a gateway key first (the benchmark key, "
                 "alias capacity-benchmark).")
    headers = {"Authorization": f"Bearer {key}"} if key else {}

    first = one_request(base, headers, a.model, 16, a.timeout_s)
    if "error" in first:
        fail(first, base)
    if first["tokens"] is None:
        sys.exit(f"{base} did not report token usage, so the rate can't be measured here. "
                 "Use --vllm-log or --tok-s.")

    print(f"Measuring {a.model} at {base}: {seqs} requests at once, "
          f"{a.max_tokens} tokens each, {a.rounds} round(s)", file=sys.stderr)
    rates, warnings = [], []
    for n in range(1, a.rounds + 1):
        results = [None] * seqs

        def run(i):
            results[i] = one_request(base, headers, a.model, a.max_tokens, a.timeout_s)

        threads = [threading.Thread(target=run, args=(i,)) for i in range(seqs)]
        start = time.perf_counter()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        for r in results:
            if "error" in r:
                fail(r, base)
        ttfts = [r["ttft"] for r in results if r["ttft"] is not None]
        if not ttfts or any(r["tokens"] is None for r in results):
            sys.exit(f"{base} returned a response with no text or no token usage.")
        # Tokens are written from the first token on, so time from there.
        window = max(r["end"] for r in results) - (start + min(ttfts))
        rate = sum(r["tokens"] for r in results) / window
        rates.append(rate)
        print(f"  round {n}: {rate:,.0f} tok/s  (longest wait for a first token "
              f"{max(ttfts):.1f} s)", file=sys.stderr)
        if max(ttfts) > 5 and max(ttfts) > 3 * min(ttfts):
            warnings.append(f"round {n}: some requests waited {max(ttfts):.0f} s to start")
        if min(r["tokens"] for r in results) < 0.9 * a.max_tokens:
            warnings.append(f"round {n}: some responses stopped before {a.max_tokens} tokens")

    tok_s = statistics.median(rates)
    if max(rates) > 1.15 * min(rates):
        warnings.append(f"rounds differ by more than 15% ({min(rates):,.0f} to {max(rates):,.0f} tok/s)")
    if warnings:
        print("\nWARNING: the result is probably low. Either the model was serving other", file=sys.stderr)
        print(f"traffic, or it runs fewer than {seqs} requests at once (--max-num-seqs).", file=sys.stderr)
        for w in warnings:
            print(f"  - {w}", file=sys.stderr)
        print("Run it again when the model is quiet.\n", file=sys.stderr)
    return tok_s, f"measured, median of {a.rounds} round(s)" + (", with warnings" if warnings else "")


def burst_instances():
    """MAX_GPU_INSTANCES from burst_prototype/aws/ec2.env, or 1."""
    try:
        text = (Path(__file__).parent.parent / "burst_prototype" / "aws" / "ec2.env").read_text()
        return max(1, int(re.search(r"^MAX_GPU_INSTANCES=(\d+)", text, re.M).group(1)))
    except (OSError, AttributeError):
        return 1


def key_parallel_in_use():
    """KEY_MAX_PARALLEL from provision_gateway_keys.py, or None."""
    try:
        text = (Path(__file__).parent / "provision_gateway_keys.py").read_text()
        return int(re.search(r"^KEY_MAX_PARALLEL\s*=\s*(\d+)", text, re.M).group(1))
    except (OSError, AttributeError):
        return None


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", required=True, help="model name on the gateway")
    src = ap.add_mutually_exclusive_group()
    src.add_argument("--tok-s", type=float,
                     help="skip the measurement: output tokens/s with every slot busy")
    src.add_argument("--vllm-log", help="file of vLLM log lines, or - for stdin")
    src.add_argument("--bench-summary", help="summary.csv from capacity_bench/pilot/bench.py")
    ap.add_argument("--max-num-seqs", type=int, default=8,
                    help="the vLLM workload's --max-num-seqs (default 8)")
    ap.add_argument("--burst", action="store_true",
                    help="also print the cloud-burst settings")
    ap.add_argument("--base-url", default="https://llm-gw01.doit.wisc.edu/v1",
                    help="where to measure: the gateway (default) or a vLLM endpoint")
    ap.add_argument("--api-key-env", default="OPENAI_API_KEY",
                    help="environment variable holding the key")
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--max-tokens", type=int, default=1500,
                    help="tokens each request writes (default 1500)")
    ap.add_argument("--timeout-s", type=float, default=600)
    a = ap.parse_args()
    seqs = a.max_num_seqs
    if seqs < 1:
        ap.error("--max-num-seqs must be at least 1")

    if a.tok_s is not None:
        tok_s, how = a.tok_s, "as given"
    elif a.vllm_log:
        text = sys.stdin.read() if a.vllm_log == "-" else Path(a.vllm_log).read_text()
        tok_s, how = from_vllm_log(text, seqs)
    elif a.bench_summary:
        tok_s, how = from_bench(a.bench_summary, seqs)
    else:
        if a.rounds < 1 or a.max_tokens < 100:
            ap.error("--rounds must be at least 1 and --max-tokens at least 100")
        tok_s, how = measure(a, seqs)
    if tok_s <= 0:
        ap.error("the measured rate must be above 0")

    per_min = tok_s * 60
    tpm, step = round_tpm(per_min * (1 - HEADROOM))
    while tpm > per_min * 0.97 and tpm > step:
        tpm -= step
    share = tpm // KEYS_PER_MODEL
    m = a.model

    print(f"{m}: {tok_s:,.0f} output tok/s with all {seqs} slots busy ({how})")
    print()
    print("Rate limits")
    print(f"  model tpm           {tpm:>8,}   {tok_s:,.0f} x 60 = {per_min:,.0f}, "
          f"less {HEADROOM:.0%}, rounded")
    print(f"  per-key share       {share:>8,}   model tpm / {KEYS_PER_MODEL}")
    print(f"  key concurrency     {seqs:>8}   --max-num-seqs")
    print()
    print("Where they go")
    print("  1. se-litellm, config/litellm_config.yaml, in the model's litellm_params:")
    print(f"       tpm: {tpm}   # {tok_s:,.0f} output tok/s x 60 with {seqs} slots busy, less {HEADROOM:.0%}")
    print("  2. scripts/provision_gateway_keys.py, in KEY_MODEL_TPM_LIMIT:")
    print(f'       "{m}": {share},   # a quarter of the model\'s tpm ({tpm})')
    print("     then apply it to existing keys (dry run without --apply):")
    print("       python scripts/provision_gateway_keys.py --set-limits '!capacity-benchmark' --apply")
    in_use = key_parallel_in_use()
    if in_use is not None and in_use != seqs:
        print()
        print(f"  Note: keys allow {in_use} concurrent requests (KEY_MAX_PARALLEL), one number for")
        print(f"  every model. This model runs {seqs} at once. Change KEY_MAX_PARALLEL only if")
        print("  that suits the other models too.")

    if a.burst:
        threshold = BURST_QUEUE * seqs
        instances = burst_instances()
        aws_tpm = tpm * instances
        total = tpm + aws_tpm
        print()
        print("Bursting")
        print(f"  burst threshold     {threshold:>8}   {BURST_QUEUE} x --max-num-seqs "
              f"({seqs} running, {seqs} queued)")
        print(f"  AWS tpm             {aws_tpm:>8,}   model tpm x MAX_GPU_INSTANCES ({instances}, from")
        print("                                 burst_prototype/aws/ec2.env): each AWS instance has")
        print("                                 the same GPU and slots. The gateway adds the entries'")
        print(f"                                 tpm into the model's hard cap ({total:,}), so a lower")
        print("                                 value would leave AWS capacity unused.")
        print(f"  saturation_threshold {tpm / 2 / total:>7.2f}   keeps the per-key token limit starting at half of")
        print(f"                                 the on-premises tpm ({tpm // 2:,}), as without bursting:")
        print(f"                                 {tpm // 2:,} / {total:,}. Left at 0.5 the limit would start")
        print(f"                                 at {total // 2:,}, more than on premises alone produces.")
        print("                                 One value for every model with a tpm, under")
        print("                                 litellm_settings: priority_reservation_settings.")
        print()
        print("Where they go")
        print("  3. se-litellm, config/litellm_config.yaml: three entries, same name")
        print("     (burst_prototype/README.md, Gateway setup, step 3):")
        print(f"""
  - model_name: {m}        # 1. on premises, capped
    litellm_params:
      ...                            # unchanged
      tpm: {tpm}
      order: 1
      max_parallel_requests: {threshold}
  - model_name: {m}        # 2. AWS, through the GPU proxy
    litellm_params:
      model: hosted_vllm/{m}
      api_base: https://<GPU proxy IP>/v1
      api_key: os.environ/BURST_VLLM_API_KEY
      ssl_verify: /app/burst-frontdoor-cert.pem
      tpm: {aws_tpm}
      order: 2
  - model_name: {m}        # 3. on premises again, uncapped
    litellm_params:
      model: <same as entry 1>
      api_base: <same as entry 1>
      api_key: <same as entry 1>
      order: 3
""")
        print("  4. burst_prototype/aws/ec2.env:")
        print(f"       SEQS_PER_INSTANCE={seqs}")
        print(f"       VLLM_ARGS must carry --max-num-seqs {seqs} and otherwise match the")
        print("       on-premises workload. Instance sizes and weights are set there by hand.")


if __name__ == "__main__":
    main()
