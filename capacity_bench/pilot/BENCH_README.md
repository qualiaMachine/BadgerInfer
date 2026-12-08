# How many requests can the pilot serve at once? (measured)

`bench.py` measures it on the running service. It steps up the number of
requests in flight and records, for every request, the time to first
token, the generation speed and the token counts. It writes a full report
with every setting, so a run can be committed here as-is and rechecked
later.

It uses the same request types and limits as the B300 simulation in
[`capacity_sim/b300`](../../capacity_sim/b300/SIM_README.md), so the
measured pilot numbers can be set beside the simulated ones. The
simulator's RTX PRO 6000 data has been well off for the pilot: it
predicted about 50 tokens a second for a single Qwen request, where the
vLLM log showed about 118. Measured numbers are the ones to plan
invitations against.

## Request types

| Name | Tokens in | Tokens out | Already cached | Stands for |
|---|---|---|---|---|
| `chat` | 1,000 | 500 | 0 | Typical chat |
| `long_requests` | 8,000 | 2,000 | 0 | Summarizing reports, batch scripts |
| `agents_92k` | 92,000 | 1,200 | 90% | A coding agent step at the pilot's average context |
| `agents_128k` | 128,000 | 1,200 | 90% | Long coding agent sessions (not run by default) |

For the agent types, each simulated user keeps one long prefix across its
requests, so later turns hit the server's prefix cache the way a real
agent's do. One warm-up turn per user fills the cache and isn't counted.

## How a load level passes

The same limits as the simulation, with the speed target configurable:

- median speed per person of at least 50 tokens a second (`--target-tok-s`);
- 95% of requests get their first token within 3 s (`--ttft-max-s`);
- no request fails.

The report gives, for each request type, the most requests at once that
pass and what fails at the next level. A request type stops after two
failing levels in a row (`--patience`), so the run doesn't keep loading
the GPUs once it's past the limit.

## Running it

The pilot GPUs are shared, so the run slows everyone else's requests
while it lasts, and their traffic slows the run. Do it off-hours, and
check the model's vLLM log first. If the
`Running: … reqs` lines show other work, wait.

Use a separate gateway key for the benchmark, for example one with the
alias `capacity-benchmark`, so its usage stays apart from real users on
the dashboard.

From PowerShell, in your clone of this repo:

```powershell
cd capacity_bench\pilot
```

```powershell
$env:OPENAI_API_KEY = op read "op://<vault>/<benchmark key item>/credential"
```

```powershell
uv run --python 3.12 --with httpx --with matplotlib bench.py --model qwen3.8-27b --note "off-hours, nothing else in the vLLM log"
```

Then the same for Inkling:

```powershell
uv run --python 3.12 --with httpx --with matplotlib bench.py --model inkling-2-mini --note "off-hours"
```

Each model takes roughly 15 to 30 minutes with the defaults. Progress
prints one line per load level, and the CSVs are saved after every level,
so a stopped run keeps what it measured.

Python 3.11 or later is needed. `uv run --python 3.12` takes care of it.

### Useful options

| Option | Default | Use |
|---|---|---|
| `--shapes` | `chat,long_requests,agents_92k` | Add `agents_128k`, or run one type |
| `--concurrency` | `1,2,4,8,12,16` | Requests at once to try |
| `--rounds`, `--min-requests` | 2, 8 | Timed requests per level: the larger of the two, with rounds multiplied by the requests at once |
| `--target-tok-s` | 50 | Speed per person a level must reach |
| `--ttft-max-s` | 3 | Time to first token 95% of requests must beat |
| `--base-url` | the gateway | Point at a workload's in-cluster address to leave out the gateway and VPN |
| `--extra-body` | none | JSON added to every request |
| `--note` | none | Free text saved with the run, such as what else was running |

To measure the model without the gateway in the path, run it from a
Run:ai workspace in the `shared-models` project. Use the workload's
in-cluster address, for example
`http://qwen38-27b-vllm.runai-shared-models.svc.cluster.local/v1`, and
the model name the workload serves, which for Qwen is
`/mnt/shared-models/qwen3.8-27b-fp8`. That name stays even though the
weights are 4-bit.

## What it writes

Each run gets its own folder, `results/<date-time>_<model>/`:

| File | Contents |
|---|---|
| `BENCH_REPORT.md` | Settings, the most requests at once per request type, plots, every load level and caveats |
| `run_info.json` | Every option, the request type definitions, the models the server listed, the calibrated words per token, client versions and start and end times |
| `summary.csv` | One row per load level |
| `requests.csv` | One row per request, including warm-ups and any errors |
| `speed_per_person.png`, `time_to_first_token.png` | Median speed per person and 95th-percentile time to first token against requests at once |

Commit the whole folder.

## Things to know when reading the results

- **Prompts are random words.** Their length is set from a one-off
  calibration request that counts how many words make a token. The real
  prompt length is in `prompt_tokens_mean`.
- **Reasoning counts as output.** Both pilot models think before
  answering. Speed per person counts every generated token, thinking
  included.
- **Replies may end early.** The script asks the server to always write
  the full number of output tokens (`ignore_eos`), but the gateway may
  drop that option. `completion_tokens_mean` shows what was actually
  generated.
- **Closed loop.** Each simulated user sends its next request the moment
  the last one finishes. That's a steady worst case, not bursty real
  traffic.
- **The path counts.** Through the gateway, times include the network,
  the VPN and LiteLLM. That's what users see, but it's not the model
  alone.
- **The pilot setup differs from the simulation.** The pilot serves Qwen
  3.8 27B with 4-bit weights on 0.85 of a card, with speculative
  decoding on. The simulation modelled Qwen 3.5 27B at 8-bit on whole
  B300 GPUs, without speculative decoding.
