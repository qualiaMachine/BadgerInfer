#!/usr/bin/env python3
"""Work out a model's gateway rate limits and burst settings from one
measurement: output tokens per second with every vLLM slot busy.

It changes nothing. It prints each number, how it was derived, and the
line to paste where that number lives.

Give the measurement one of three ways:

  # a number you already have
  python scripts/calibrate_limits.py --model qwen4-35b-a3b --tok-s 905

  # vLLM log lines copied from the Run:ai UI (file, or - for stdin)
  python scripts/calibrate_limits.py --model qwen4-35b-a3b --vllm-log vllm.log

  # summary.csv from capacity_bench/pilot/bench.py
  python scripts/calibrate_limits.py --model qwen4-35b-a3b --bench-summary summary.csv

Add --burst to also print the cloud-burst settings (burst_prototype/).
Set --max-num-seqs if the model's vLLM workload doesn't use 8.

The rules, in one place (docs/rate-limits.md explains them):

  model tpm        = tok/s x 60, less 10% headroom, rounded
  per-key share    = model tpm / 4
  key concurrency  = --max-num-seqs
  burst threshold  = 2 x --max-num-seqs
  AWS tpm          = model tpm / 2
"""

import argparse
import csv
import math
import re
import statistics
import sys
from pathlib import Path

HEADROOM = 0.10        # taken off the measured rate before rounding
KEYS_PER_MODEL = 4     # a key's share is the model tpm divided by this
BURST_QUEUE = 2        # burst threshold = this x max-num-seqs
AWS_TPM_FRACTION = 0.5
SATURATION = 2 / 3     # where the limiter was seen to start holding keys to their share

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
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--tok-s", type=float,
                     help="output tokens/s with every slot busy")
    src.add_argument("--vllm-log", help="file of vLLM log lines, or - for stdin")
    src.add_argument("--bench-summary", help="summary.csv from capacity_bench/pilot/bench.py")
    ap.add_argument("--max-num-seqs", type=int, default=8,
                    help="the vLLM workload's --max-num-seqs (default 8)")
    ap.add_argument("--burst", action="store_true",
                    help="also print the cloud-burst settings")
    a = ap.parse_args()
    seqs = a.max_num_seqs
    if seqs < 1:
        ap.error("--max-num-seqs must be at least 1")

    if a.tok_s is not None:
        tok_s, how = a.tok_s, "as given"
    elif a.vllm_log:
        text = sys.stdin.read() if a.vllm_log == "-" else Path(a.vllm_log).read_text()
        tok_s, how = from_vllm_log(text, seqs)
    else:
        tok_s, how = from_bench(a.bench_summary, seqs)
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
        aws_tpm = int(tpm * AWS_TPM_FRACTION)
        starts = int((tpm + aws_tpm) * SATURATION)
        print()
        print("Bursting")
        print(f"  burst threshold     {threshold:>8}   {BURST_QUEUE} x --max-num-seqs "
              f"({seqs} running, {seqs} queued)")
        print(f"  AWS tpm             {aws_tpm:>8,}   model tpm / 2, so the token limit starts at")
        print(f"                                 about 2/3 x ({tpm:,} + {aws_tpm:,}) = {starts:,},")
        print("                                 what on premises alone can do")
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
