# Cloud bursting: findings (Dec 2026)

What was tried for sending the gateway's overflow to AWS, what AWS allowed,
and what was measured. For what the current setup is and what's left to do,
start at the [README](README.md).

The constraint throughout: AWS must serve the **same** model as the pilot
(`qwen4-35b-a3b`: same weights, same vLLM version and arguments). Sending
overflow to a different model was ruled out, so users get the same answers
whichever server responds.

## The model's hardware needs

- The weights are 47 GB (RadixArk NVFP4 checkpoint), so a single GPU needs
  more than 48 GB: an RTX PRO 6000 96 GB (`g7e`, the pilot's GPU), an H100
  80 GB (`p5.4xlarge`), or the weights split across several smaller GPUs.
- The pinned vLLM runs this checkpoint (`modelopt_mixed`) on any NVIDIA GPU
  from Turing (SM75) up. Blackwell runs the 4-bit layers natively; older
  GPUs use vLLM's Marlin kernels. Same model either way, but outputs aren't
  bit-identical across GPU types.
- The KV cache is small: only 10 of 40 layers keep one, about 10 KB per
  token in FP8, so a full 262K-token context needs about 3 GB.

## Options

| Option | Same model? | Outcome |
|---|---|---|
| **EC2 server, launched on demand** | ✅ | **Chosen.** Works through the real gateway (Dec 21). GPUs scarce; 7 min cold start |
| SageMaker scale-to-zero | ✅ | Built, but never got a GPU big enough |
| Reserved capacity (EC2 or SageMaker) | ✅ | Not tried. Guaranteed, but paid whether used or not |
| Bedrock Custom Model Import | ❌ | Ruled out: no Qwen4 architecture, no quantized weights, 128K context max |
| Bedrock's own hosted models | ❌ | Ruled out: different models (Qwen3, GPT-OSS) |
| More on-prem GPUs | ✅ | Outside this project: capital cost and lead time |

### EC2 server, launched on demand ([runbook](ec2/RUNBOOK.md))

A fresh `g7e` server with the pilot's GPU, launched in whichever zone has
one, loads the weights from S3 and runs vLLM. An always-on front door holds
the fixed address the gateway calls, launches the GPU server on overflow,
and the GPU server deletes itself when idle.

What worked:

- EC2 had a `g7e` when SageMaker didn't: their capacity pools are separate.
- The pilot's exact GPU, image and arguments. No per-request time limit.
- Cold start 7 min (Dec 17): boot 0.5 min, 47 GB of weights from S3 in
  1.2 min with the image pulling alongside (2 min), vLLM load and warm-up
  4 min.
- Speed matches the pilot, one request at a time: 135 tokens/s on a short
  answer, 154 tokens/s over a 16,000-token answer.
- Through the real gateway (Dec 21), 4 requests at once to a hidden test
  model: 1 answered by the pilot (first token 0.3 s, 127 tokens/s) and 3 by
  AWS (first token 0.8–1.6 s, 83–100 tokens/s), all `200`. The extra
  first-token time is the network path: gateway → front door in Ohio → GPU
  in Oregon.
- No AWS credentials on the gateway: it calls the front door with an API
  key, over HTTPS with a pinned certificate, and the front door only
  accepts the gateway's IP.

What didn't, or isn't solved:

- `g7e` is scarce. Most launch attempts in Dec 2026 found none free in any
  zone (see [Capacity tests](#capacity-tests)). Each launch now tries three
  sizes in three regions, on demand and then spot.
- Overflow during the cold start isn't helped: it waits for the pilot.
- The front door treats every request it gets as demand. It doesn't check
  how busy the pilot really is, so a misconfigured gateway could start a GPU
  server for normal traffic.
- We run the servers ourselves: front door, certificate, firewall, image
  updates.

### SageMaker scale-to-zero ([runbook](sagemaker/RUNBOOK.md))

An inference component that scales to zero when idle and wakes on the first
request, with the gateway calling it through LiteLLM's `sagemaker_chat`.

- ✅ Managed: scale-to-zero, wake-on-request and instance fallbacks built in.
  About $2–3/month asleep.
- ❌ **Never got a GPU.** Every attempt for a server big enough for this
  model failed with `InsufficientInstanceCapacity`, each after a 15–20 min
  wait. Only a single L40S, too small, came up.
- ❌ A hard 60-second limit per request, which long reasoning answers
  exceed.
- ❌ 20–30 min cold start: a new machine plus a 47 GB download every wake.
- ❌ The gateway would need AWS credentials. The UW organization blocks IAM
  users and assumed-role credentials last an hour, so production would need
  IAM Roles Anywhere or an exception from the UW AWS team.

### Reserved capacity

AWS sells guaranteed capacity: On-Demand Capacity Reservations (created when
capacity exists, cancelled any time, billed while held), Capacity Blocks for
ML (booked ahead for set dates), and SageMaker training plans. That turns
"may not get a GPU when needed" into "paid whether used or not". Worth
pricing for predictable crunches such as finals week, not as the default.

### Bedrock Custom Model Import

Checked against the [AWS docs](https://docs.aws.amazon.com/bedrock/latest/userguide/model-customization-import-model.html)
in Dec 2026: Llama, Mistral/Mixtral, Qwen2/2.5/2.5-VL, Qwen3 and GPT-OSS;
transformers 4.51.3; no quantized models; under 128K context; no embedding
models. Of our models only `churro-3b` (Qwen2.5-VL, BF16) qualifies, and
it's low-traffic and already wakes on demand on the pilot. New architectures
arrive only when AWS adds them.

## Capacity tests

`InsufficientInstanceCapacity` means AWS had no server of that type free in
that zone. It took 15–20 min to come back on SageMaker and seconds on EC2.

| Date (UTC) | Service | Account | Region | Instance | Result |
|---|---|---|---|---|---|
| Dec 15 | SageMaker | burst | us-east-2 | ml.g7e.2xlarge | ❌ ×2 |
| Dec 16 15:42 | SageMaker | burst | us-east-2 | g7e 2xl → 4xl → 8xl pools | ❌ |
| Dec 16 16:39 | SageMaker | burst | us-west-2 | g7e 2xl → 4xl → 8xl pools | ❌ |
| Dec 16 17:20 | SageMaker | burst | us-west-2 | ml.g6e.2xlarge (1× L40S) | ❌ |
| Dec 16 17:39 | SageMaker | burst | us-west-2 | ml.m5.large (CPU) | ✅ 3 min |
| Dec 16 18:13 | SageMaker | older account | us-east-2 | ml.g6e.2xlarge | ✅ 3 min |
| Dec 16 18:17 | SageMaker | older account | us-east-2 | ml.g7e.2xlarge | ❌ |
| Dec 16 18:37 | SageMaker | burst | us-east-2 | ml.g6e.2xlarge | ✅ 3 min |
| Dec 16 18:47 | SageMaker | burst | us-east-2 | g6e 12xl → 24xl pools (4× L40S) | ❌ |
| Dec 16 19:14 | SageMaker | burst | us-east-2 | ml.g6.12xlarge (4× L4) | ❌ |
| Dec 16 19:30 | SageMaker | burst | us-east-2 | ml.p5.4xlarge (1× H100) | quota 0 |
| Dec 17 | EC2 | burst | us-east-2, us-west-2 | g6e.12xlarge, all 7 zones | ❌ |
| Dec 17 | EC2 | burst | us-west-2 | g7e.2xlarge, all 4 zones | ❌ |
| Dec 17 | EC2 | burst | us-east-2 | g7e.2xlarge, all 3 zones | ✅ us-east-2c; ❌ 2a, 2b |
| Dec 17 15:38 | EC2 | burst | us-east-2 | g7e.2xlarge | ✅ us-east-2c, ready in 7 min |
| Dec 17 18:09 | EC2 (front door) | burst | Ohio, Oregon | g7e.2xlarge | ❌ all 7 zones, 46 s |
| Dec 17 19:27 | EC2 (front door) | burst | Ohio, Oregon | g7e 2xl, 4xl, 8xl | ❌ all 21 tries, 114 s |
| Dec 17 20:01 | EC2 (front door) | burst | Ohio, Oregon, Virginia | g7e 2xl, 4xl, 8xl; on demand, spot | ❌ no capacity in Ohio and Oregon; Virginia and spot blocked by quota |
| Dec 17 21:46 | EC2 (front door) | burst | Ohio, Oregon, Virginia | g7e 2xl, 4xl, 8xl | ✅ g7e.8xlarge in us-west-2d, but no public IP, so unusable. Fixed in `start.sh` |
| Dec 17 21:55 | EC2 (front door) | burst | Ohio, Oregon, Virginia | g7e 2xl, 4xl, 8xl; on demand, spot | ❌ all 60 tries, 341 s |
| Dec 17 22:03 | EC2 (front door) | burst | Ohio, Oregon, Virginia | g7e 2xl, 4xl, 8xl | ✅ g7e.8xlarge in us-west-2d after 162 s, ready 6.5 min later |
| Dec 21 20:02 | EC2 (front door) | burst | Ohio, Oregon, Virginia | g7e 2xl, 4xl, 8xl; on demand, spot | ✅ g7e.2xlarge in us-west-2d; served the gateway test |

What this showed:

- The burst account isn't blocked: the same single L40S came up in 3 min on
  it and on an older account. `g7e` was refused on both. It's scarcity.
- Small single GPUs are easy to get; newer or bigger ones (4-GPU servers,
  H100, `g7e`) mostly weren't, at least that week.
- EC2 and SageMaker draw on separate pools.
- Every `g7e` EC2 got after Dec 17 morning was in us-west-2d.

### Checking capacity without launching anything

There's no AWS API for on-demand capacity. Spot placement scores (1–10 per
region) are the nearest thing, and only a hint: on Dec 16 `g7e` scored 9 in
Oregon, where both SageMaker and EC2 failed the next day.

```bash
for t in g7e.2xlarge g6e.12xlarge; do echo "== $t"; aws ec2 get-spot-placement-scores --instance-types $t --target-capacity 1 --region-names us-east-1 us-east-2 us-west-2 --region us-east-2 --query 'SpotPlacementScores[].[Region,Score]' --output text; done
```

The real test is cheap: `./frontdoor.sh wake` (EC2; costs nothing if no GPU
is free) or `../sagemaker/probe.sh <type>` (SageMaker, a few cents).

## Account facts

- Account `doit-rci-model-gateway`, under the UW AWS organization. It holds
  only this project.
- The organization blocks creating IAM users. Roles work; assumed roles last
  an hour.
- EC2 GPU quotas, approved by Dec 21:
  - G and VT on demand: 64 vCPUs in Ohio, Oregon and Virginia. A raise to
    192 (8-GPU servers, for larger models) is pending in all three.
  - G and VT spot: 32 vCPUs in all three.
  - P on demand: 16 vCPUs (one 1× H100 `p5.4xlarge`) in Ohio and Oregon.
- SageMaker: endpoint quota 1 for each `g7e`/`g6e`/`g6` size tried; H100
  (`ml.p5.4xlarge`) 0. Hourly prices in Ohio: ml.g7e.2xlarge $4.20,
  ml.g6e.12xlarge $13.12, ml.g6.12xlarge $5.75, ml.p5.4xlarge $7.91.
- Weights and image are in Ohio, Oregon and Virginia
  (`badgerinfer-burst-<account>-<region>` buckets, `badgerinfer-burst/vllm-openai`
  ECR repos).
- Billing tags must be from UW–Madison's approved list
  ([KB 72454](https://kb.wisc.edu/72454)); they're activated centrally and
  are case-sensitive.

## Practical lessons

- CloudShell ends sessions after 20–30 min without keystrokes, killing
  running scripts. Everything here is safe to re-run, and a GPU server keeps
  booting after CloudShell goes.
- CloudShell's home folder is per region: switching the console region shows
  a different, maybe empty, home.
- Not every default subnet gives out public IPs (us-west-2d didn't). A server
  without one can't be reached from another region and can't reach S3 or
  Docker Hub, so it bills while doing nothing. `start.sh` now always asks for
  one.
- `aws service-quotas list-service-quotas` gets throttled if called a lot;
  `get-service-quota` with a quota code doesn't.
- A support case marked `CASE_CLOSED` doesn't say whether a quota was
  approved. `get-service-quota` shows the value now in force.

## Open questions

1. **Is a GPU there when we need it?** Repeat launches at busy times
   (weekday afternoons, finals) before relying on bursting. How often does
   spot get a server when on demand doesn't, and how often does AWS take a
   spot server back mid-burst?
2. **Is reserved capacity worth it** for known crunch weeks? Needs prices
   for Capacity Blocks against expected overflow.
3. **Billing back:** which split teams accept (see the
   [README](README.md#costs)), and building the report.
4. **What happens on a `401`?** If the gateway's key and the front door's
   stop matching (for example mid-rotation), it isn't tested whether LiteLLM
   falls back to the pilot or returns the error.
