# Gateway Rate Limits — Admin Notes

How the per-key rate limits on the gateway work, how the numbers were
picked, and how to set them for a new model.

## How it works

Each key has two limits.

**Requests in progress.** A key can have at most 8 requests in progress at
once, counted across every model. A ninth gets a 429 straight away. A
request counts until the model has finished it; if the client drops a
non-streaming request, that is when the model finishes, not when the
client leaves. The number is the model's `--max-num-seqs`, so a key
working alone loses no speed: the model runs 8 at once and more would
only wait. It is also half of the 16 in progress that sends overflow to
AWS, so one key can't start a burst by itself. It is `max_parallel_requests`
on the key, set by `scripts/provision_gateway_keys.py` from
`KEY_MAX_PARALLEL` at the top of the script.

**A share of each busy model**, counted in output tokens per minute. While
the model has spare capacity, any key can go past its share. Once the
model is busy, keys over their share get a 429 until the minute rolls
over, and everyone else keeps their share.

The share takes two numbers per model, kept in two places:

| Number | What it is | Where it lives |
|---|---|---|
| Model `tpm` | Output tokens per minute the model sustains with every slot busy. The limiter treats the model as busy past a fraction of this (`saturation_threshold` in the gateway config: 0.5, or 0.17 once bursting is configured, see [`burst_prototype/README.md`](../burst_prototype/README.md)), and at the full value every key gets 429s (`Model capacity reached`). A model with several entries under one name gets the sum of their `tpm` | `litellm_params` of the model's block in `config/litellm_config.yaml` (`se-litellm` repo). Changes by merge request |
| Per-key share | `model_tpm_limit` on each key | Key rows in the gateway database. Set by `scripts/provision_gateway_keys.py`, from `KEY_MODEL_TPM_LIMIT` at the top of the script |

Give keys a share only for models that have `tpm` in the config. On a
model without it the share is a fixed limit: the key gets 429s past it
even while the model is idle. A key with no share for a model isn't
limited on it.

The gateway settings that turn this on are already in the config
(`dynamic_rate_limiter_v3`, `borrow_idle_capacity: ["key"]`,
`token_rate_limit_type: output`). They need LiteLLM 1.111 or later and
no license. Docs:
[Dynamic rate limiting](https://docs.litellm.ai/docs/proxy/dynamic_rate_limit).

Current values: 8 requests in progress per key, and

| Model | Model `tpm` | Per-key share | Measured |
|---|---|---|---|
| `qwen4-35b-a3b` | 50000 | 12500 (about 208 tok/s) | ~905 output tok/s with all 8 slots busy, vLLM log, Dec 2026 |

## Setting limits for a new model

### 1. Measure the model and work out the two numbers

```powershell
$env:OPENAI_API_KEY = op read "op://<vault>/<benchmark key item>/credential"; python scripts/calibrate_limits.py --model <model name>
```

The script sends as many requests at once as the model runs (8; pass
`--max-num-seqs` if the workload uses another number) through the
gateway, measures generation tokens per second over three rounds, and
prints the two numbers with the lines to paste in steps 2 and 3. It takes
about a minute and changes nothing. Add `--burst` to get the cloud-burst
settings as well (`burst_prototype/README.md`).

- **Use the benchmark key** (alias `capacity-benchmark`). Ordinary keys
  are rate-limited, which would cap the measurement.
- **Run it when the model is quiet.** The pilot GPUs are shared: the run
  slows other users for that minute, and their traffic lowers the result.
  The script warns when requests had to wait, which means the model was
  busy or runs fewer requests at once than you told it.

To skip the measurement and use a number you already have:

- `--vllm-log <file>`: vLLM log lines copied from the workload's logs in
  the Run:ai UI, like

  ```
  Avg prompt throughput: ... tokens/s, Avg generation throughput: 905.2 tokens/s, Running: 8 reqs, Waiting: 0 reqs
  ```

  It uses the lines where `Running` equals `--max-num-seqs` and needs at
  least three.
- `--bench-summary summary.csv`: output of
  [`capacity_bench/pilot/bench.py`](../capacity_bench/pilot/BENCH_README.md)
  run with `--concurrency` set to `--max-num-seqs`.
- `--tok-s <number>`: generation (output) tokens per second with every
  slot busy. Not prompt throughput: prefill runs about ten times faster
  and the limiter doesn't count it.

The rules it applies:

```
model tpm      = generation tok/s × 60, less about 10%, to a round number
per-key share  = model tpm ÷ 4
```

The 10% leaves headroom. A quarter per key means about four heavy users
before anyone is throttled. One request at a time never reaches the
share: a single stream runs at roughly 160 tok/s on the pilot GPUs,
about 10K tokens a minute. Only a key running several requests in
parallel goes over.

For Qwen4: 905 × 60 = 54,300 a minute, so `tpm: 50000`, and the share
is 12500.

### 2. Add the model `tpm` to the gateway config

In the `se-litellm` repo, add `tpm: <number>` to the model's
`litellm_params` in `config/litellm_config.yaml`, with a comment saying
where the number came from and when. Merge, and wait for the pipeline to
finish.

### 3. Give the keys their share

Add the model to `KEY_MODEL_TPM_LIMIT` at the top of
`scripts/provision_gateway_keys.py`, commit it, then apply it to the
keys that already exist. Key values don't change, so nobody needs a new
key.

PowerShell:

```powershell
op signin
```

```powershell
$env:LITELLM_MASTER_KEY = op read "op://BadgerBrain/LITELLM_MASTER_KEY/credential"
```

```powershell
python scripts/provision_gateway_keys.py --set-limits '!capacity-benchmark'
```

That's a dry run: it lists each key and the limits it would get, the
8 requests in progress included. Then:

```powershell
python scripts/provision_gateway_keys.py --set-limits '!capacity-benchmark' --apply
```

`'!capacity-benchmark'` leaves the benchmark key unlimited, so a later
benchmark run measures the model, not the limiter. Add patterns to pick
keys by alias, for example `'MLM26-*'`. It only fills in limits a key
doesn't have, so one you raised by hand stays raised. To change a limit
on every key, edit `KEY_MAX_PARALLEL` or `KEY_MODEL_TPM_LIMIT` and add
`--overwrite`.

App keys, where one key serves everyone using an app, get the same limits
as a person. So do keys for batch work that should be able to send
overflow to AWS by themselves. To let chosen keys run more requests at
once:

```powershell
python scripts/provision_gateway_keys.py --set-limits '<alias pattern>' --parallel 24 --apply
```

If an app starts getting 429s that name the saturated model, raise that
key's share:

```powershell
$body = @{ key_alias = "<app key alias>"; model_tpm_limit = @{ "qwen4-35b-a3b" = 25000 } } | ConvertTo-Json
```

```powershell
Invoke-RestMethod -Method Post -ContentType 'application/json' -Body $body -Uri https://llm-gw01.doit.wisc.edu/key/update -Headers @{ Authorization = "Bearer $env:LITELLM_MASTER_KEY" }
```

`model_tpm_limit` replaces the key's whole list, so include every model
the key has a limit for.

Keys minted after this get both limits automatically.

### 4. Check it

In the dashboard: **Virtual Keys**, click a key, then the **Settings**
tab. Under **Rate Limits**, **Model TPM Limits** should list the model
and its share, and **Metadata** should still show the key's `team` and
`netid`.

Or every key at once from PowerShell:

```powershell
(Invoke-RestMethod "https://llm-gw01.doit.wisc.edu/key/list?return_full_object=true&size=100" -Headers @{ Authorization = "Bearer $env:LITELLM_MASTER_KEY" }).keys | Select-Object key_alias, max_parallel_requests, @{ n = "qwen4_tpm"; e = { $_.metadata.model_tpm_limit."qwen4-35b-a3b" } } | Sort-Object key_alias | Format-Table -AutoSize
```

Or one key in full:

```powershell
$a = "<key alias>"
```

```powershell
(Invoke-RestMethod "https://llm-gw01.doit.wisc.edu/key/list?return_full_object=true&size=100&key_alias=$a" -Headers @{ Authorization = "Bearer $env:LITELLM_MASTER_KEY" }).keys[0].metadata | ConvertTo-Json
```

`model_tpm_limit` should list the new model, next to the key's existing
`team` and `netid`.

## When to re-measure

- `--max-num-seqs`, `--max-model-len`, the GPU share, the checkpoint or
  the vLLM image changes.
- Users report 429s while the vLLM log shows `Running` below
  `--max-num-seqs`: the `tpm` is too low.
- The vLLM log shows `Waiting` above 0 for long stretches with no 429s:
  the `tpm` is too high.

## Testing the limiter without a real model

To check the limiter itself, for example after a LiteLLM upgrade, add a
fake model to the config that answers instantly and uses no GPU:

```yaml
  - model_name: zz-limit-test
    litellm_params:
      model: openai/fake
      api_key: fake
      mock_response: "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty"
      tpm: 1000
```

Mint a key with `model_tpm_limit` `{"zz-limit-test": 200}` and send
requests in a loop. It should keep going past 200 tokens and get a 429
naming the saturated model somewhat past `saturation_threshold` of the
1000: at about 660 with 0.5, about 360 with 0.17. If it
stops at 200, borrowing is off. Remove the model and delete the key
afterwards.
