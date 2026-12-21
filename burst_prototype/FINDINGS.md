# Cloud bursting: findings (Dec 2026)

Admin notes on sending the gateway's overflow to AWS when the two pilot GPUs
are busy. What was tried, what AWS allowed, and why. Read this before
picking the project back up.

**Goal:** when the pilot is saturated, serve the *same* model
(`qwen4-35b-a3b`: same weights, same vLLM version and args) from AWS, paying
only while it runs. Bursting to a *different* model was ruled out.

**Where it stands:** the [EC2 prototype](ec2/RUNBOOK.md) works end to end
(Dec 17): a g7e in Ohio, `READY` 7 min after launch, about 150 tokens/s for
one request, the same as the pilot. A [front door](ec2/RUNBOOK.md) now
wakes it on overflow, and the [gateway design](gateway/GATEWAY.md) works
on the real gateway: on Dec 21 a test model's overflow was answered on AWS
(see below). Not yet on the real `qwen4-35b-a3b`. The [SageMaker prototype](sagemaker/RUNBOOK.md) works
as far as AWS lets it, but AWS never gave it a GPU big enough for this
model.

## The model's hardware needs

- Weights are 47 GB (RadixArk NVFP4 checkpoint), so one GPU needs more than
  48 GB: RTX PRO 6000 96 GB (`g7e`), H100 80 GB (`p5.4xlarge`), or the
  weights split across several smaller GPUs.
- The pinned vLLM runs this checkpoint (`modelopt_mixed`) on any NVIDIA GPU
  from SM75 (Turing) up. Blackwell runs the 4-bit layers natively; older
  GPUs use vLLM's Marlin kernels. Same model either way, outputs not
  bit-identical across GPU types.
- KV cache is small: only 10 of 40 layers keep one, about 10 KB/token in
  FP8, so a full 262K-token context needs about 3 GB.

## Options

| Option | Same model? | Status | Main problem |
|---|---|---|---|
| SageMaker scale-to-zero | ✅ | Built, can't get GPUs | No capacity for any big-enough GPU; 60 s request limit; hourly credentials |
| **EC2 server, launched on demand** | ✅ | **Works (Dec 17)** | g7e scarce (1 of 14 zones); 7 min cold start |
| EC2/SageMaker reserved capacity | ✅ | Not tried | Pay for the whole reservation, used or not |
| Bedrock Custom Model Import | ❌ | Ruled out | No Qwen4 architecture, no quantized weights, max 128K context |
| Bedrock's own hosted models | ❌ | Ruled out | Different models (Qwen3, GPT-OSS) |
| More on-prem GPUs | ✅ | Not this project | Capital cost, lead time |

### SageMaker scale-to-zero ([prototype](sagemaker/RUNBOOK.md))

An inference component that scales to zero copies when idle and wakes on the
first request. The gateway (LiteLLM `sagemaker_chat`) sends overflow there
and falls back to the pilot while it wakes.

- ✅ Fully managed: scale-to-zero, wake-on-request, instance fallbacks
  (instance pools) all built in.
- ✅ $2–3/month asleep (S3 + ECR).
- ❌ **Couldn't get a GPU.** Every attempt for a box big enough for this
  model failed with `InsufficientInstanceCapacity` after a 15–20 min wait
  (table below). Only small single GPUs (1× L40S, too small) came up.
- ❌ Hard 60-second limit per request. Long reasoning answers at ~160
  tokens/s pass that; never tested, for lack of a GPU.
- ❌ 20–30 min cold start: new machine plus a 47 GB download every wake.
- ❌ The gateway would need AWS credentials. The UW org blocks IAM users, and
  assumed-role credentials last 1 hour, so production needs IAM Roles
  Anywhere or an exception from the UW AWS team.

### EC2 server, launched on demand ([prototype](ec2/RUNBOOK.md))

`start.sh` launches a fresh `g7e.2xlarge` in whichever zone has one, loads
the weights from S3, and runs vLLM. The server terminates itself when idle.

- ✅ EC2's pool is much bigger than SageMaker's: got a g7e in Ohio when
  SageMaker never did.
- ✅ The pilot's exact GPU and args. No request time limit.
- ✅ The gateway calls it as a hidden second deployment of
  `qwen4-35b-a3b` (`order: 2`), so users can't call it by name. Overflow
  only, with fairness left to the existing per-key limiter. No AWS
  credentials on the gateway. Details: [gateway/GATEWAY.md](gateway/GATEWAY.md).
- ✅ Gateway to front door works end to end, tested Dec 17 with a hidden
  test model (`qwen4-35b-a3b-burst-test`, access group `burst-test`):
  4 requests at once all answered `200` by the pilot within 0.5 s, the
  overflow reached the front door over the pinned certificate with the
  right key, was refused as "asleep", and woke the GPU server.
- ✅ Overflow answered on AWS through the gateway, Dec 21: with a
  g7e.2xlarge ready in Oregon, 4 requests at once gave 1 on the pilot
  (first token 0.3 s, 127 tokens/s) and 3 on AWS (first token 0.8–1.6 s,
  83–100 tokens/s), all `200`. The extra first-token time is the hops
  (gateway → front door in Ohio → GPU in Oregon).
- ✅ Wakes on demand: an always-on front door (t4g.micro, ~$10/month with its
  IP) answers 503 at once while the GPU server sleeps, and launches it
  after 3 overflow requests in 2 minutes. Every wake, failed launch, cold
  start and GPU hour is logged (`./frontdoor.sh events`).
- ✅ Cold start 7 min, measured Dec 17: boot 0.5 min, 44 GB of weights
  from S3 in 1.2 min (image pull alongside, 2 min), vLLM load and warm-up
  4 min. About $6/month asleep.
- ✅ Speed matches the pilot: 135 tokens/s on a short answer, 154 tokens/s
  over a 16,000-token answer (one request at a time).
- ❌ Still scarce: 1 of 14 zone attempts got a g7e. `start.sh` tries every
  zone, but on a bad day none may have one.
- ❌ Overflow during the 7 min cold start isn't helped: it goes back to the
  pilot's queue (an `order: 3` copy of the pilot), as today. Anything
  reaching the front door counts as demand; it doesn't check pilot load
  itself.
- ❌ We own the servers: front door, certificate, firewall, image updates.

### Reserved capacity

AWS sells guaranteed capacity: EC2 On-Demand Capacity Reservations (can be
created on the spot when capacity exists, cancelled any time, billed while
held), EC2 Capacity Blocks for ML, and SageMaker training plans. Turns "may
fail when needed" into "paid whether used or not". Worth it for predictable
crunches (e.g. finals week), not as the default.

### Bedrock Custom Model Import

Checked against the [AWS docs](https://docs.aws.amazon.com/bedrock/latest/userguide/model-customization-import-model.html)
in Dec 2026. Supports Llama, Mistral/Mixtral, Qwen2/2.5/2.5-VL, Qwen3,
GPT-OSS; transformers 4.51.3; no quantized models; under 128K context; no
embedding models. Of our models only `churro-3b` (Qwen2.5-VL, BF16)
qualifies, and it's low-traffic and already wakes on demand on the pilot.
New architectures arrive only when AWS adds them.

## Capacity tests

All `InsufficientInstanceCapacity` failures took 15–20 min on SageMaker and
seconds on EC2.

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
| Dec 17 | EC2 | burst | us-east-2, us-west-2 | g6e.12xlarge, every zone (7) | ❌ |
| Dec 17 | EC2 | burst | us-west-2 | g7e.2xlarge, every zone (4) | ❌ |
| Dec 17 | EC2 | burst | us-east-2 | g7e.2xlarge, every zone (3) | ✅ **us-east-2c**, ❌ 2a, 2b |
| Dec 17 15:38 | EC2 (`start.sh`) | burst | us-east-2 | g7e.2xlarge | ✅ us-east-2c first try, `READY` in 7 min |
| Dec 17 18:09 | EC2 (front door wake on demand) | burst | us-east-2, us-west-2 | g7e.2xlarge | ❌ all 7 zones `InsufficientInstanceCapacity`, tried in 46 s; wake, refusal and log all worked |
| Dec 17 19:27 | EC2 (front door, by hand) | burst | us-east-2, us-west-2 | g7e.2xlarge, 4xlarge, 8xlarge | ❌ all 21 type × zone attempts `InsufficientInstanceCapacity`, 114 s |
| Dec 17 20:01 | EC2 (front door, by hand) | burst | us-east-2, us-west-2, us-east-1 | g7e.2xlarge, 4xlarge, 8xlarge; on-demand then spot | ❌ Ohio and Oregon on-demand `InsufficientInstanceCapacity` again; Virginia `VcpuLimitExceeded` and spot `MaxSpotInstanceCountExceeded` (quotas still 0, increases pending) |
| Dec 17 21:46 | EC2 (front door wake, from the gateway test) | burst | us-east-2, us-west-2, us-east-1 | g7e.2xlarge, 4xlarge, 8xlarge | ✅ **got a g7e.8xlarge on demand in us-west-2d.** But us-west-2d's subnet gave it no public IP, so the front door couldn't reach it and it couldn't download anything; stopped by hand. Fixed: `start.sh` now always asks for a public IP |
| Dec 17 21:55 | EC2 (front door, by hand, to test the public-IP fix) | burst | us-east-2, us-west-2, us-east-1 | g7e.2xlarge, 4xlarge, 8xlarge; on-demand then spot | ❌ all 60 zone/size/market tries failed: on-demand `InsufficientInstanceCapacity` in Ohio and Oregon, Virginia and spot still blocked by quota. A full pass took 341 s. The public-IP fix is still untested on a real launch |
| Dec 17 22:03 | EC2 (front door, by hand) | burst | us-east-2, us-west-2, us-east-1 | g7e.2xlarge, 4xlarge, 8xlarge | ✅ g7e.8xlarge on demand in us-west-2d after 162 s, **with a public IP** (fix confirmed), `READY` 6.5 min after launch. Nobody sent requests, so it shut itself down after 20 idle min (0.44 h, about $2.30) |
| Dec 21 20:02 | EC2 (front door, by hand) | burst | us-east-2, us-west-2, us-east-1 | g7e.2xlarge, 4xlarge, 8xlarge | ✅ g7e.2xlarge on demand in us-west-2d; served the first gateway overflow on AWS |

What this showed:

- The burst account isn't blocked from GPUs: the same single L40S came up in
  3 min on it and on an older account.
- g7e was refused on both accounts. Scarcity, not the account.
- Small single GPUs are easy; anything newer or bigger (4-GPU boxes, H100)
  was not, at least that week.
- EC2 had a g7e when SageMaker didn't. Their pools are separate.

### Checking capacity without launching anything

EC2 Spot placement scores (1–10, per region) are the closest thing AWS
publishes. They're for Spot and EC2, so only a hint for on-demand and
SageMaker: on Dec 16, g7e scored 9 in Oregon, where SageMaker and EC2 both
failed the next day.

```bash
for t in g7e.2xlarge g6e.12xlarge; do echo "== $t"; aws ec2 get-spot-placement-scores --instance-types $t --target-capacity 1 --region-names us-east-1 us-east-2 us-west-2 --region us-east-2 --query 'SpotPlacementScores[].[Region,Score]' --output text; done
```

The real test is cheap: `../sagemaker/probe.sh <type>` (SageMaker, a few
cents if it gets one), or an EC2 launch-and-terminate per zone (seconds,
cents).

## Account facts

- Account `doit-rci-model-gateway`, under the UW AWS
  organization.
- The org blocks creating IAM users (`iam:CreateUser`). Roles work; assumed
  roles last 1 hour.
- Quotas raised: SageMaker endpoint usage 1 for each g7e/g6e/g6 size tried;
  EC2 G and VT on-demand 64 vCPUs and G and VT spot 32 vCPUs in us-east-2,
  us-west-2 and us-east-1; EC2 P on-demand 16 vCPUs (one p5.4xlarge, 1×
  H100) in us-east-2 and us-west-2 (approved by Dec 21). SageMaker H100
  (`ml.p5.4xlarge`) endpoint quota is 0. Multi-GPU sizes (g7e.12xlarge and
  up, for larger models) would need G and VT raised to 192.
- SageMaker hourly prices in Ohio: ml.g7e.2xlarge $4.20, ml.g6e.12xlarge
  $13.12, ml.g6.12xlarge $5.75, ml.p5.4xlarge $7.91.
- Weights and image live in Ohio, Oregon and Virginia
  (`badgerinfer-burst-<account>-<region>` buckets, `badgerinfer-burst/vllm-openai` ECR repos).

## Practical lessons

- CloudShell ends sessions after 20–30 min without keystrokes, which kills
  running scripts. Everything here is safe to re-run, and the EC2 start
  doesn't depend on CloudShell after launch.
- Not every default subnet hands out public IPs (us-west-2d didn't, Dec
  17). An EC2 server without one can't be reached from another region and
  can't reach S3 or Docker Hub without a NAT, so it bills while doing
  nothing. `start.sh` now sets `AssociatePublicIpAddress=true` on every
  launch.
- CloudShell's home folder is per region: switching the console region
  shows a different (maybe empty) home.
- `aws service-quotas list-service-quotas` gets throttled if called a lot;
  `get-service-quota` with a quota code doesn't.

## Open questions

1. ~~EC2 cold start time and tokens/s on g7e.~~ 7 min; ~150 tokens/s per request (Dec 17).
2. ~~How the gateway link is secured and how the server gets woken.~~ Front
   door with a pinned certificate, gateway IP only; wakes on overflow
   (Dec 17). Tested on the real gateway with a hidden test model (Dec 21).
3. Is a g7e there on the days we actually need it? Repeat the EC2 zone check
   at busy times before relying on it. Since Dec 17 the launch also falls
   back to `g7e.4xlarge` and `g7e.8xlarge` (same single GPU, $4.00 and
   $5.27/h against $3.36/h), which may be separate capacity. When none of
   those is free on demand, it tries spot, and Virginia (us-east-1) was
   added as a third region.
4. Would reserved capacity for known crunch weeks be worth the cost?
5. ~~Does `max_parallel_requests` on the pilot need dividing by the gateway's
   worker count?~~ No: `se-litellm` runs one worker (`--num_workers 1`).
6. Campus network, for production: once the gateway moves to the RBN (not
   yet, Dec 2026), its stateless ACLs mean both directions to the front
   door (out to its TCP 443, and the replies back in) need explicit ACL
   entries from Network Services. Details to come. Any other cloud endpoint
   the gateway calls would need the same.
7. Spot as a fallback (added Dec 17, not yet run): spot placement scores
   were 9/10 for g7e.2xlarge in Oregon and the larger sizes in Ohio while
   on demand failed in every zone. How often does a spot server get taken
   back mid-burst?
8. Before production: rotate the burst API key (steps in
   [ec2/RUNBOOK.md](ec2/RUNBOOK.md#rotating-the-api-key)). The test-era key
   was shown in a chat transcript; low risk, since the front door only
   accepts the gateway's IP.
9. Cost model for billing back. AWS cost isn't proportional to tokens: a
   fixed ~$15–20/month (front door, IP, weights and image in three
   regions) plus GPU hours per burst, each burst carrying ~0.45 h of cold
   start and idle tail. One option: fixed costs as service overhead, and
   each burst's GPU cost split by each team's share of the tokens AWS
   served in it (front door `events` gives the windows; the gateway's
   spend logs give who was served on AWS). Not built. Cost tags must be
   UW–Madison's generic billing tags, activated at the payer account
   ([KB 72454](https://kb.wisc.edu/72454); keys are case-sensitive). The
   prototype's `Project=badgerinfer-burst`, `Role` (`frontdoor` or `gpu`)
   and `Name` are all on that list, so instances already report, split
   into always-on and burst cost. To do: tag the instances' disks, the S3
   buckets and the ECR repos too; add `Model` (the served model, to bill
   per model) and `Environment` (prototype or production) to GPU servers.
