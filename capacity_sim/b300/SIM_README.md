# How many requests can one DGX B300 node serve at once?

This folder has the simulations behind the BadgerInfer capacity slide (slide 11 of the ACORC deck, Dec 9, 2026). It holds every setting, script and raw tool output, so anyone can rerun or check the numbers.

These are simulated, not measured. NVIDIA's AIConfigurator predicts each step of a serving run from timings NVIDIA measured on B300 GPUs. It doesn't run the models.

## What was run

| Setting | Value |
|---|---|
| Tool | NVIDIA AIConfigurator 0.12.0 (`aiconfigurator` and `aiconfigurator-core` 0.12.0, renamed AISimulate), `cli estimate` |
| Python | 3.13 (full package list in `env_pip_freeze.txt`) |
| Systems files | Package default, plus `src/aiconfigurator/systems` from github.com/ai-dynamo/aiconfigurator at commit `6cd6f9686ab7de6e8fb28171d6e350ee0aa4ed39` (Oct 28, 2026) |
| System | `b300_sxm` (DGX B300, 8 GPUs with 288 GB each) |
| Serving engine modeled | vLLM 0.24.0, aggregated serving (prefill and decode on the same GPUs) |
| Qwen | `Qwen/Qwen3.5-27B`, the nearest Qwen the tool has data for (Qwen3.8-27B isn't in it yet). 8-bit FP8 weights and FP8 KV cache, one copy per GPU, 8 copies per node |
| DeepSeek, as on the slide | `deepseek-ai/DeepSeek-V4-Flash` (284B mixture of experts). FP8 block weights and experts, FP8 KV cache, tensor parallel 4 and expert parallel 4, so one copy per 4 GPUs and 2 copies per node |
| DeepSeek, comparison | Same model at tensor and expert parallel 2, one copy per 2 GPUs and 4 copies per node |
| Batch sizes | 1 to 256 requests per copy, then every size between the last passing and first failing size (`scripts/refine.py`) |

### Request types

| Name | Tokens in | Tokens out | Already cached | Stands for |
|---|---|---|---|---|
| `chat` | 1,000 | 500 | 0 | Typical chat |
| `long_requests` | 8,000 | 2,000 | 0 | Summarizing reports, batch scripts |
| `agents_92k` | 92,000 | 1,200 | 82,800 (90%) | A coding agent step at the pilot's average context |
| `agents_128k` | 128,000 | 1,200 | 115,200 (90%) | Long coding agent sessions |

### How the maximum is picked

For each model setup and request type, the maximum is the largest batch per copy that meets all three of these limits.

- Speed per person of at least 50 tokens a second for Qwen and at least 30 for DeepSeek. Both targets are in `results/summary.csv`.
- First token within 3 s.
- At most 275 GB of memory per GPU, leaving about 13 GB of the 288 GB free.

Requests per node is that batch times the copies per node.

For chat, "people" assumes each person pauses 30 s between messages, so one request slot serves (reply time + 30 s) / reply time people. Qwen replies in about 10.1 s, so one slot covers about 3.96 people. DeepSeek replies in about 16.4 s, so one slot covers about 2.83 people. For agents, one person is one request, because an agent sends its next step right away.

## Results

Requests answered at once by one B300 node:

| Request type | Qwen at 50+ tok/s | DeepSeek at 30+ tok/s, 2 copies | What stops more requests |
|---|---|---|---|
| Chat | 968 (about 3,800 people) | 320 (about 900 people) | Speed per person, for both |
| Long requests | 512 | 224 | Speed per person, for both |
| Coding agents, 92k context | 120 | 96 | Speed per person, for both |
| Coding agents, 128k context | 80 | 64 | Speed per person, for both |

All numbers are in `results/summary.csv`, and every run is in `results/sweep.csv` and `raw/`.

### Changes from the earlier slide

The earlier slide numbers came from quick checks that weren't saved. This rerun replaces them, and slide 11 now uses these numbers.

| | Earlier slide | This rerun |
|---|---|---|
| Qwen chat | 1,000, about 4,000 people | 968, about 3,800 people |
| Qwen long requests | 500 | 512 |
| Qwen agents 92k | 128 | 120 (16 per copy reaches 49.9 tok/s, just under 50) |
| Qwen agents 128k | 80 | 80 |
| DeepSeek chat | 340, about 1,400 people | 320, about 900 people |
| DeepSeek long requests | 250 | 224 |
| DeepSeek agents 92k | 100 | 96 |
| DeepSeek agents 128k | 70 | 64 |

The biggest change is DeepSeek chat in people. The earlier number used Qwen's 4-to-1 people per request for both models. DeepSeek replies more slowly, so each request slot covers fewer people.

## Why Qwen serves more than DeepSeek

![Speed per person against requests per node](figures/speed_per_person.png)

**Speed limits both models before memory does.** In every case, the next batch size up fails the speed target, not the memory limit (`limited_by` in `results/summary.csv`).

**The ceiling is much lower for DeepSeek.** With only a few requests, Qwen reaches about 130 tokens a second per person and DeepSeek about 52. Each DeepSeek copy is spread over 4 GPUs that exchange data at every layer. Qwen starts far above its 50 target, so it can add many requests before slowing to 50. DeepSeek starts close to its 30 target, so it can add fewer.

**It isn't the cache, at least for chat.**

![GPU memory per GPU against requests per node](figures/memory_per_gpu.png)

At the chat maximum, Qwen uses about 54 GB per GPU and DeepSeek about 76 GB per GPU, out of 288. Weights take about 30 GB per Qwen copy and about 155 GB per DeepSeek copy. That leaves roughly 2,000 GB per node for the cache with either model. Memory gets closer to the limit only with long agent contexts. Qwen's cache grows faster per request than DeepSeek's, which compresses its cache.

**Splitting DeepSeek over 2 GPUs instead of 4** fits more copies, so chat rises to 448 requests per node at 30+ tok/s. But it runs out of memory for the 92k and 128k agent contexts, even with one request (`raw/dsv4flash_tp2ep2__agents_*`).

## Caveats

- **Proxy model.** The Qwen numbers use Qwen3.5-27B as a stand-in for Qwen3.8-27B.
- **Lower-fidelity data for DeepSeek attention.** The tool warns that its B300 data for DeepSeek's attention kernels (MLA and DSA) comes from TensorRT-LLM timings, not vLLM. It also says the FP8 attention timings fall back to BF16, which it calls conservative. Treat the DeepSeek numbers as rougher than Qwen's. The warnings are at the top of each DeepSeek raw file. The `low_fidelity_fallback` column is true for every run because the tool loads these files for any model on this system.
- **Bumpy speeds at small batches.** At low batch sizes, speed per person jumps up and down in the simulation, especially for DeepSeek. This comes from how the tool picks kernel timings. The reported maximum is the largest size that passes, even when a slightly smaller size fails.
- **No queueing or traffic patterns.** Every request in a batch is assumed to be at the same stage. Real traffic arrives unevenly, so expect lower numbers in practice.
- **What isn't modeled.** The simulation doesn't include speculative decoding (the multi-token prediction head) or prefix-cache hit rates other than the 90% set for agents.

## Rerunning

```bash
pip install aiconfigurator==0.12.0          # or aisimulate==0.12.0
git clone https://github.com/ai-dynamo/aiconfigurator && git -C aiconfigurator checkout 6cd6f9686ab7de6e8fb28171d6e350ee0aa4ed39
export AIC=$(which aiconfigurator) AIC_SYSTEMS=default,$PWD/aiconfigurator/src/aiconfigurator/systems
python scripts/sweep.py      # about 10 minutes on 8 threads, writes raw/ and results/sweep.csv
python scripts/refine.py     # fills in batch sizes near each cutoff
python scripts/summarize.py  # writes results/summary.csv
python scripts/plots.py      # writes figures/
```

Each file in `raw/` starts with the exact command used for that run.
