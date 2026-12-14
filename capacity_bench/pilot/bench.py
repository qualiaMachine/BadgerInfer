#!/usr/bin/env python3
"""Measure how many requests at once a BadgerInfer model can serve.

Steps up the number of requests in flight for each request type and records,
for every request, time to first token, generation speed and token counts.
Uses the same request types as the B300 simulation in capacity_sim/b300, so
measured and simulated numbers can be compared row for row.

Writes a self-contained results folder: run_info.json (every setting),
requests.csv (one row per request), summary.csv (one row per load level),
BENCH_REPORT.md and, if matplotlib is installed, two plots.

    uv run --with httpx --with matplotlib bench.py --model qwen4-35b-a3b

See BENCH_README.md for how to run it safely on the shared pilot GPUs.
"""
import argparse
import asyncio
import csv
import json
import os
import platform
import random
import statistics
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx

# name: (tokens in, tokens out, share of the input already cached)
# Same request types as capacity_sim/b300/SIM_README.md.
SHAPES = {
    "chat": (1000, 500, 0.0),
    "long_requests": (8000, 2000, 0.0),
    "agents_92k": (92000, 1200, 0.9),
    "agents_128k": (128000, 1200, 0.9),
}

VOCAB = (
    "the of and to in is was for on that with as by at from his her this which or an be had not are "
    "but were have one all their there been has when who will more no if out so said what up its about "
    "into than them can only other new some could time these two may then do first any my now such like "
    "our over man me even most made after also did many before must through back years where much your "
    "way well down should because each just those people how too little state good very make world still "
    "own see men work long get here between both life being under never day same another know while last "
    "might us great old year off come since against go came right used take three river garden window "
    "engine market signal pattern harvest lantern meadow circuit compass anchor ladder orbit canyon"
).split()

STOP_INSTRUCTION = (
    "\n\nContinue the text above as a long, detailed essay. Keep writing until you are told to stop."
)


def percentile(values, p):
    if not values:
        return None
    s = sorted(values)
    k = max(0, min(len(s) - 1, round(p / 100 * (len(s) - 1))))
    return s[k]


def filler(n_words, rng):
    return " ".join(rng.choice(VOCAB) for _ in range(max(1, int(n_words))))


class Bench:
    def __init__(self, args):
        self.args = args
        self.base = args.base_url.rstrip("/")
        key = os.environ.get(args.api_key_env, "")
        self.headers = {"Authorization": f"Bearer {key}"} if key else {}
        self.words_per_token = 0.75  # replaced by calibrate()
        self.run_nonce = uuid.uuid4().hex[:8]
        self.extra_body = json.loads(args.extra_body) if args.extra_body else {}

    def words_for(self, tokens):
        return tokens * self.words_per_token

    async def preflight(self, client):
        r = await client.get(f"{self.base}/models", headers=self.headers)
        r.raise_for_status()
        ids = [m.get("id") for m in r.json().get("data", [])]
        if self.args.model not in ids:
            sys.exit(f"Model {self.args.model!r} not listed by {self.base}/models: {ids}")
        return ids

    async def calibrate(self, client):
        """Send one short request to learn how many words make one token."""
        rng = random.Random(0)
        n_words = 2000
        body = {
            "model": self.args.model,
            "messages": [{"role": "user", "content": filler(n_words, rng)}],
            "max_tokens": 1,
            **self.extra_body,
        }
        r = await client.post(f"{self.base}/chat/completions", json=body, headers=self.headers)
        r.raise_for_status()
        prompt_tokens = r.json().get("usage", {}).get("prompt_tokens")
        if prompt_tokens:
            self.words_per_token = n_words / prompt_tokens
        return {"calibration_words": n_words, "calibration_prompt_tokens": prompt_tokens,
                "words_per_token": round(self.words_per_token, 4)}

    async def one_request(self, client, prompt, max_tokens):
        body = {
            "model": self.args.model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens,
            "stream": True,
            "stream_options": {"include_usage": True},
            **self.extra_body,
        }
        if self.args.ignore_eos:
            body["ignore_eos"] = True
        rec = {"ttft_s": None, "e2e_s": None, "prompt_tokens": None, "completion_tokens": None,
               "cached_tokens": None, "chunks": 0, "finish_reason": None, "error": ""}
        t0 = time.perf_counter()
        try:
            async with client.stream("POST", f"{self.base}/chat/completions", json=body,
                                     headers=self.headers) as r:
                if r.status_code != 200:
                    text = (await r.aread()).decode(errors="replace")
                    rec["error"] = f"HTTP {r.status_code}: {text[:300]}"
                    rec["e2e_s"] = time.perf_counter() - t0
                    return rec
                async for line in r.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    for choice in chunk.get("choices") or []:
                        delta = choice.get("delta") or {}
                        if any(delta.get(k) for k in ("content", "reasoning_content", "reasoning")):
                            rec["chunks"] += 1
                            if rec["ttft_s"] is None:
                                rec["ttft_s"] = time.perf_counter() - t0
                        if choice.get("finish_reason"):
                            rec["finish_reason"] = choice["finish_reason"]
                    usage = chunk.get("usage")
                    if usage:
                        rec["prompt_tokens"] = usage.get("prompt_tokens")
                        rec["completion_tokens"] = usage.get("completion_tokens")
                        rec["cached_tokens"] = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
        except Exception as e:  # timeouts, dropped connections
            rec["error"] = f"{type(e).__name__}: {e}"[:300]
        rec["e2e_s"] = time.perf_counter() - t0
        return rec

    async def run_level(self, client, shape, conc):
        isl, osl, cached = SHAPES[shape]
        n_timed = max(self.args.min_requests, self.args.rounds * conc)
        level_nonce = uuid.uuid4().hex[:8]
        rows = []
        queue = asyncio.Queue()
        for i in range(n_timed):
            queue.put_nowait(i)

        async def worker(w):
            rng = random.Random(f"{self.run_nonce}-{shape}-{conc}-{w}")
            # Agents reuse one long prefix per worker, so turns after the first hit the cache.
            prefix = ""
            if cached > 0:
                prefix = f"[agent {w} {self.run_nonce} {level_nonce}] " + filler(self.words_for(isl * cached), rng)

            def make_prompt():
                fresh_tokens = isl * (1 - cached)
                head = f"[request {uuid.uuid4().hex}] "
                return (prefix + "\n\n" if prefix else "") + head + filler(self.words_for(fresh_tokens), rng) + STOP_INSTRUCTION

            if cached > 0:  # warm-up turn fills this agent's prefix cache; not counted
                rec = await self.one_request(client, make_prompt(), osl)
                rows.append({"shape": shape, "concurrency": conc, "worker": w, "seq": -1, "warmup": True, **rec})
            await warm_barrier.wait()
            if not level_start[0]:
                level_start[0] = time.perf_counter()
            while True:
                try:
                    i = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                start = time.perf_counter() - level_start[0]
                rec = await self.one_request(client, make_prompt(), osl)
                rows.append({"shape": shape, "concurrency": conc, "worker": w, "seq": i, "warmup": False,
                             "start_s": round(start, 3), **rec})

        warm_barrier = asyncio.Barrier(conc + 1)
        level_start = [0.0]
        tasks = [asyncio.create_task(worker(w)) for w in range(conc)]
        await warm_barrier.wait()
        if not level_start[0]:
            level_start[0] = time.perf_counter()
        await asyncio.gather(*tasks)
        wall = time.perf_counter() - level_start[0]
        return rows, wall

    def summarize(self, shape, conc, rows, wall):
        timed = [r for r in rows if not r["warmup"]]
        ok = [r for r in timed if not r["error"] and r["ttft_s"] is not None]
        tps = []
        for r in ok:
            n = r["completion_tokens"] or 0
            gen = r["e2e_s"] - r["ttft_s"]
            if n > 1 and gen > 0:
                r["tok_s_user"] = (n - 1) / gen
                tps.append(r["tok_s_user"])
        ttft = [r["ttft_s"] for r in ok]
        out_tokens = sum(r["completion_tokens"] or 0 for r in ok)
        mean = lambda xs: round(statistics.fmean(xs), 1) if xs else None
        s = {
            "shape": shape, "concurrency": conc,
            "requests_ok": len(ok), "requests_failed": len(timed) - len(ok),
            "tok_s_user_median": round(statistics.median(tps), 1) if tps else None,
            "tok_s_user_p10": round(percentile(tps, 10), 1) if tps else None,
            "ttft_s_p50": round(percentile(ttft, 50), 2) if ttft else None,
            "ttft_s_p95": round(percentile(ttft, 95), 2) if ttft else None,
            "output_tok_s_total": round(out_tokens / wall, 1) if wall > 0 else None,
            "prompt_tokens_mean": mean([r["prompt_tokens"] for r in ok if r["prompt_tokens"]]),
            "cached_tokens_mean": mean([r["cached_tokens"] for r in ok if r["cached_tokens"] is not None]),
            "completion_tokens_mean": mean([r["completion_tokens"] for r in ok if r["completion_tokens"]]),
            "wall_s": round(wall, 1),
        }
        s["passes"] = bool(
            s["requests_failed"] == 0 and s["tok_s_user_median"] is not None
            and s["tok_s_user_median"] >= self.args.target_tok_s
            and s["ttft_s_p95"] is not None and s["ttft_s_p95"] <= self.args.ttft_max_s
        )
        if not s["passes"]:
            why = []
            if s["requests_failed"]:
                why.append("errors")
            if s["tok_s_user_median"] is None or s["tok_s_user_median"] < self.args.target_tok_s:
                why.append("speed per person")
            if s["ttft_s_p95"] is None or s["ttft_s_p95"] > self.args.ttft_max_s:
                why.append("time to first token")
            s["fails_on"] = ", ".join(why)
        else:
            s["fails_on"] = ""
        return s


def write_csv(path, rows):
    if not rows:
        return
    keys = []
    for r in rows:
        for k in r:
            if k not in keys:
                keys.append(k)
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)


def plot(out, summaries, args):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        return []
    files = []
    for metric, ylabel, fname, line in (
        ("tok_s_user_median", "tokens a second per person (median)", "speed_per_person.png", args.target_tok_s),
        ("ttft_s_p95", "time to first token, p95 (s)", "time_to_first_token.png", args.ttft_max_s),
    ):
        fig, ax = plt.subplots(figsize=(7, 4.5))
        for shape in dict.fromkeys(s["shape"] for s in summaries):
            pts = [(s["concurrency"], s[metric]) for s in summaries if s["shape"] == shape and s[metric] is not None]
            if pts:
                ax.plot(*zip(*pts), marker="o", label=shape.replace("_", " "))
        ax.axhline(line, color="grey", linestyle="--", linewidth=1)
        ax.set_xscale("log", base=2)
        ticks = sorted({s["concurrency"] for s in summaries})
        ax.set_xticks(ticks, [str(t) for t in ticks])
        ax.minorticks_off()
        ax.set_xlabel("requests at once")
        ax.set_ylabel(ylabel)
        ax.set_title(f"{args.model}, measured")
        ax.spines[["top", "right"]].set_visible(False)
        ax.legend(frameon=False)
        fig.tight_layout()
        fig.savefig(out / fname, dpi=150)
        plt.close(fig)
        files.append(fname)
    return files


def write_report(out, info, summaries, plots, args):
    L = []
    L.append(f"# Measured capacity: {args.model}\n")
    L.append(f"Measured on {info['started_utc'][:10]} by `bench.py`. These are real requests to the "
             "running service, not a simulation. Every setting is in `run_info.json`, every request in "
             "`requests.csv` and every load level in `summary.csv`.\n")
    L.append("## Settings\n")
    L.append("| Setting | Value |\n|---|---|")
    for k in ("base_url", "model", "shapes", "concurrency", "rounds", "min_requests", "target_tok_s",
              "ttft_max_s", "ignore_eos", "extra_body", "timeout_s", "patience", "note"):
        L.append(f"| {k} | `{info['args'].get(k)}` |")
    L.append(f"| models listed by the server | `{', '.join(info['models_listed'])}` |")
    L.append(f"| words per token (calibrated) | {info['calibration']['words_per_token']} |")
    L.append(f"| client | Python {info['python']}, httpx {info['httpx']}, {info['platform']} |")
    L.append(f"| started / finished (UTC) | {info['started_utc']} / {info['finished_utc']} |\n")
    L.append("## Most requests at once that meet the targets\n")
    L.append(f"A load level passes when no request fails, the median speed per person is at least "
             f"{args.target_tok_s} tokens a second, and 95% of requests get their first token within "
             f"{args.ttft_max_s} s.\n")
    L.append("| Request type | Most requests at once that pass | Speed per person there | What fails at the next level |\n|---|---|---|---|")
    for shape in dict.fromkeys(s["shape"] for s in summaries):
        ss = [s for s in summaries if s["shape"] == shape]
        passing = [s for s in ss if s["passes"]]
        best = max(passing, key=lambda s: s["concurrency"]) if passing else None
        nxt = next((s for s in ss if best and s["concurrency"] > best["concurrency"]), None) if best else (ss[0] if ss else None)
        L.append(f"| {shape} | {best['concurrency'] if best else 'none'} | "
                 f"{best['tok_s_user_median'] if best else '-'} | "
                 f"{(nxt['fails_on'] if nxt else 'not reached: highest level tested passed')} |")
    L.append("")
    for p in plots:
        L.append(f"![{p}]({p})\n")
    L.append("## Every load level\n")
    cols = ["shape", "concurrency", "requests_ok", "requests_failed", "tok_s_user_median", "tok_s_user_p10",
            "ttft_s_p50", "ttft_s_p95", "output_tok_s_total", "prompt_tokens_mean", "cached_tokens_mean",
            "completion_tokens_mean", "passes"]
    L.append("| " + " | ".join(cols) + " |")
    L.append("|" + "---|" * len(cols))
    for s in summaries:
        L.append("| " + " | ".join(str(s.get(c)) for c in cols) + " |")
    L.append("\n## Caveats\n")
    L.append("- **Shared GPUs.** Other users' traffic during the run slows these requests too. Run off-hours "
             "and check the Logs page for other activity in the same window.")
    L.append("- **Path measured.** Timings include everything between this client and the model: network, "
             "VPN and, if `base_url` is the gateway, LiteLLM.")
    L.append("- **Reasoning tokens count as output.** Speed per person counts every generated token, "
             "including thinking.")
    L.append("- **Output length.** `ignore_eos` asks the server to always write `max_tokens`; if the gateway "
             "drops it, replies can end early. `completion_tokens_mean` shows what was actually generated.")
    L.append("- **Prompt length is approximate.** Prompts are random words sized with the calibrated "
             "words-per-token ratio; `prompt_tokens_mean` is the real count.")
    L.append("- **Closed loop.** Each simulated user sends its next request as soon as the last one finishes, "
             "so this is a steady worst case, not bursty real traffic.")
    (out / "BENCH_REPORT.md").write_text("\n".join(L) + "\n")


async def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-url", default="https://llm-gw01.doit.wisc.edu/v1")
    ap.add_argument("--model", required=True, help="model name as the server lists it, e.g. qwen4-35b-a3b")
    ap.add_argument("--api-key-env", default="OPENAI_API_KEY", help="environment variable holding the key")
    ap.add_argument("--shapes", default="chat,long_requests,agents_92k", help=f"comma list of {', '.join(SHAPES)}")
    ap.add_argument("--concurrency", default="1,2,4,8,12,16", help="comma list of requests at once")
    ap.add_argument("--rounds", type=int, default=2, help="timed requests per level = max(min-requests, rounds x concurrency)")
    ap.add_argument("--min-requests", type=int, default=8)
    ap.add_argument("--target-tok-s", type=float, default=50.0)
    ap.add_argument("--ttft-max-s", type=float, default=3.0)
    ap.add_argument("--patience", type=int, default=2, help="stop a request type after this many failing levels in a row")
    ap.add_argument("--ignore-eos", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--extra-body", default="", help='JSON merged into every request, e.g. \'{"temperature":0.7}\'')
    ap.add_argument("--timeout-s", type=float, default=900)
    ap.add_argument("--cooldown-s", type=float, default=10)
    ap.add_argument("--note", default="", help="free text saved with the run, e.g. what else was running")
    ap.add_argument("--out", default="", help="results folder (default results/<time>_<model>)")
    args = ap.parse_args()

    shapes = [s.strip() for s in args.shapes.split(",") if s.strip()]
    for s in shapes:
        if s not in SHAPES:
            sys.exit(f"Unknown request type {s!r}; choose from {', '.join(SHAPES)}")
    levels = [int(c) for c in args.concurrency.split(",")]
    started = datetime.now(timezone.utc)
    out = Path(args.out or f"results/{started:%Y%m%d-%H%M%S}_{args.model.replace('/', '_')}")
    out.mkdir(parents=True, exist_ok=True)

    bench = Bench(args)
    limits = httpx.Limits(max_connections=max(levels) + 4, max_keepalive_connections=max(levels) + 4)
    all_rows, summaries = [], []
    async with httpx.AsyncClient(timeout=args.timeout_s, limits=limits) as client:
        models = await bench.preflight(client)
        calib = await bench.calibrate(client)
        print(f"Model found. Calibrated {calib['words_per_token']} words per token.", flush=True)
        for shape in shapes:
            fails = 0
            for conc in levels:
                rows, wall = await bench.run_level(client, shape, conc)
                s = bench.summarize(shape, conc, rows, wall)
                all_rows += rows
                summaries.append(s)
                print(f"{shape:14s} conc={conc:3d} ok={s['requests_ok']:3d} fail={s['requests_failed']:2d} "
                      f"tok/s/user={s['tok_s_user_median']} ttft_p95={s['ttft_s_p95']}s "
                      f"{'PASS' if s['passes'] else 'fail: ' + s['fails_on']}", flush=True)
                write_csv(out / "requests.csv", all_rows)  # save as we go
                write_csv(out / "summary.csv", summaries)
                fails = 0 if s["passes"] else fails + 1
                if fails >= args.patience:
                    break
                await asyncio.sleep(args.cooldown_s)

    info = {
        "started_utc": started.isoformat(timespec="seconds"),
        "finished_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "args": {k: v for k, v in vars(args).items()},
        "shape_definitions": {k: {"tokens_in": v[0], "tokens_out": v[1], "cached_share": v[2]} for k, v in SHAPES.items()},
        "models_listed": models,
        "calibration": calib,
        "python": platform.python_version(),
        "httpx": httpx.__version__,
        "platform": platform.platform(),
        "api_key_env_set": bool(os.environ.get(args.api_key_env)),
    }
    (out / "run_info.json").write_text(json.dumps(info, indent=2))
    plots = plot(out, summaries, args)
    write_report(out, info, summaries, plots, args)
    print(f"\nDone. Report: {out / 'BENCH_REPORT.md'}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
