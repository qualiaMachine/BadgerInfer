#!/usr/bin/env python3
"""Overflow test through the gateway. Standard library only.

Sends PARALLEL streaming requests at once to a model whose pilot deployment
is capped (see README.md), and reports which server answered each one:
the pilot, or AWS through the burst front door. Repeats every EVERY seconds
for ROUNDS rounds, so you can watch the AWS server wake up: while it's
asleep the overflow requests fail fast with "burst server is starting",
and once it's ready they're answered on AWS.

    $env:OPENAI_API_KEY = "<your gateway key>"
    python burst_prototype/burst_test.py
    python burst_prototype/burst_test.py --rounds 20 --every 30

Needs your own gateway key in OPENAI_API_KEY. Prints no keys.
"""
import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

PROMPT = "Write a short paragraph about badgers."


def one(base, key, model, max_tokens, out, i, ignore_eos=False):
    body = {"model": model, "stream": True, "max_tokens": max_tokens,
            "stream_options": {"include_usage": True},
            "messages": [{"role": "user", "content": PROMPT}]}
    if ignore_eos:
        body["ignore_eos"] = True
    req = urllib.request.Request(base.rstrip("/") + "/chat/completions", json.dumps(body).encode(),
                                 {"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    t0 = time.time()
    first = None
    tokens = 0
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            served = r.headers.get("x-litellm-model-api-base") or r.headers.get("x-litellm-model-id") or "?"
            for line in r:
                if not line.startswith(b"data: ") or line.strip() == b"data: [DONE]":
                    continue
                d = json.loads(line[6:])
                if d.get("choices") and first is None:
                    first = time.time() - t0
                if d.get("usage"):
                    tokens = d["usage"].get("completion_tokens", 0)
        dt = time.time() - t0
        out[i] = (served, f"200  first token {first or 0:4.1f} s  {tokens:4d} tokens  {tokens / dt:5.0f} tok/s")
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error", {}).get("message", "")
        except Exception:
            msg = ""
        out[i] = ("-", f"{e.code}  {time.time() - t0:4.1f} s  {msg[:110]}")
    except Exception as e:
        out[i] = ("-", f"ERR  {time.time() - t0:4.1f} s  {type(e).__name__}: {str(e)[:100]}")


def find_aws_host(base, key, model):
    """The host of the model's AWS entry, read from the gateway: the entry
    with order 2 (see README.md, Gateway setup). None if it can't be read."""
    req = urllib.request.Request(base.rstrip("/") + "/model/info", headers={"Authorization": "Bearer " + key})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            for m in json.load(r).get("data", []):
                lp = m.get("litellm_params") or {}
                if m.get("model_name") == model and lp.get("order") == 2 and lp.get("api_base"):
                    return urllib.parse.urlparse(lp["api_base"]).netloc
    except Exception:
        pass
    return None


def label(served, aws_ip):
    if served == "-":
        return "failed"
    if aws_ip:
        return "AWS" if aws_ip in served else "pilot"
    return served


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--gateway", default="https://llm-gw01.doit.wisc.edu/v1")
    p.add_argument("--model", default="qwen4-35b-a3b-burst-test")
    p.add_argument("--parallel", type=int, default=4, help="requests sent at once per round (default 4)")
    p.add_argument("--max-tokens", type=int, default=300)
    p.add_argument("--ignore-eos", action="store_true",
                   help="make every request generate the full --max-tokens (for load tests)")
    p.add_argument("--rounds", type=int, default=1)
    p.add_argument("--every", type=int, default=30, help="seconds between rounds (default 30)")
    p.add_argument("--aws-ip", default="", help="the front door's fixed IP. Not needed: by default it is read "
                                                "from the gateway, to label answers AWS or pilot")
    a = p.parse_args()
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        sys.exit("Set OPENAI_API_KEY to your gateway key first.")

    if not a.aws_ip:
        a.aws_ip = find_aws_host(a.gateway, key, a.model) or ""
        if not a.aws_ip:
            print("Couldn't read the model's AWS entry from the gateway, so answers are labelled with the "
                  "address that served them. Pass --aws-ip to label them AWS or pilot.")

    start = time.time()
    for rnd in range(1, a.rounds + 1):
        out = [None] * a.parallel
        threads = [threading.Thread(target=one, args=(a.gateway, key, a.model, a.max_tokens, out, i, a.ignore_eos))
                   for i in range(a.parallel)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        print(f"== round {rnd}  (+{(time.time() - start) / 60:.1f} min)  {a.parallel} at once to {a.model}")
        for i, (served, line) in enumerate(out):
            print(f"  req{i}  {label(served, a.aws_ip):7s} {line}")
        if rnd < a.rounds:
            time.sleep(a.every)


if __name__ == "__main__":
    main()
