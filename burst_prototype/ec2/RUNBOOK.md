# Burst prototype: EC2 GPU server

Prototype for sending the gateway's overflow to AWS **without changing the
model**. One EC2 server with the pilot's GPU (1× RTX PRO 6000, `g7e.2xlarge`)
runs the pilot's exact `qwen4-35b-a3b`: same weights (RadixArk NVFP4
checkpoint), same pinned vLLM nightly image, same vLLM arguments.

This replaced the [SageMaker prototype](../sagemaker/RUNBOOK.md) after
SageMaker couldn't get a GPU big enough for this model. Why, and what else
was tried: [FINDINGS.md](../FINDINGS.md). Connecting it to the gateway:
[GATEWAY.md](../gateway/GATEWAY.md).

How it works:

```
gateway ──HTTPS 443──▶ front door (t4g.micro, always on, fixed IP) ──HTTPS 8000──▶ GPU server (g7e.2xlarge, on demand)
```

- **The front door** is the only thing the gateway talks to. It's tiny and
  always on, holds the fixed IP and a TLS certificate the gateway pins, and
  checks the vLLM API key on every request.
  - GPU server up: it forwards the request and streams the answer back.
  - GPU server asleep or booting: it answers `503` at once, so the gateway
    fails fast instead of hanging.
  - `WAKE_REQUESTS` (3) such requests within `WAKE_WINDOW_S` (2 min)
    launch the GPU server. So does `./frontdoor.sh wake`.
- **The GPU server only runs when needed.** The front door (or `start.sh`)
  launches a fresh one, and it deletes itself (terminates) after 20 idle
  minutes. It only accepts connections from the front door's IP.
- **Any zone, any region, any size, then spot.** g7e GPUs are scarce: in
  Dec 2026, 1 of 14 zone attempts got one. Each launch tries every zone in
  every region in `REGIONS`, for each of `INSTANCE_TYPES` (same GPU,
  cheapest first), on demand and then as spot (`MARKETS`), until one is
  free. A spot server can be taken back by AWS at 2 minutes' notice; its
  in-flight requests then fail over to the pilot.
- **Weights load at boot** from S3 to the GPU server's own fast disk (about
  1–2 min), while the image downloads in parallel. Then vLLM starts.
  Launch to ready took 7 min on the first run.
- **Every wake is logged.** The front door records each launch attempt
  (which zones had no GPU), cold-start time, GPU uptime and requests
  forwarded or refused. `./frontdoor.sh events` summarises it.
- **No SSH, no open ports for testing.** `test.sh`, `logs.sh` and
  `frontdoor.sh` run commands on the servers through AWS Systems Manager.
  The front door's port 443 stays closed until `./setup.sh --gateway` names
  the gateway's IP. That IP is kept in SSM, not in this public repo.

## What keeps it from running up a bill

- **Idle shutdown.** The GPU server terminates itself after `IDLE_MINUTES`
  (default 20) with no requests. A server whose vLLM never comes up counts
  as idle too, so a broken start also goes away.
- **Lifetime.** The GPU server terminates itself `LIFETIME_HOURS` (default
  4) after boot. `./extend.sh 2` pushes that to 2 hours from now. If
  overflow continues, the front door launches a new one.
- **AWS-side dead-man's switch.** An AWS schedule terminates the GPU server
  10 minutes after its lifetime, in case the server itself hangs.
- **Nightly backstop.** The GPU server shuts down at 2:00 Central every
  night.
- **Shutting down = terminating.** Nothing is left behind stopped and
  billing for disk.
- **One GPU server at a time.** `start.sh` refuses to start a second.
- **The front door can only launch this one instance type, tagged as
  ours.** Its role allows nothing else.
- **Budget email**, if you set one up with `../sagemaker/00_budget.sh`.

Costs:

- GPU server: `g7e.2xlarge` is $3.36/h on demand, so a full 4-hour run is
  about $13. When none is free it falls back to `g7e.4xlarge` ($4.00/h) and
  `g7e.8xlarge` ($5.27/h): same GPU, more CPU and memory.
- Every wake also pays for the 7 min cold start and the 20 idle minutes
  before it shuts down: about 0.45 h, roughly $1.50 on a `g7e.2xlarge`,
  however few requests it served. A wake that finds no GPU costs nothing.
- Always on: front door about $6/month, its fixed IP about $3.60/month,
  weights in S3 about $1–2/month per region, the vLLM image in ECR about
  $1–2/month per region (estimate). About $15–20/month with three regions.
  Data transfer is negligible (text only).

## Before you start (one time)

1. **The SageMaker prototype's storage.** The weights bucket and image repo
   come from `../sagemaker` (`01_iam.sh`, `02_image.sh` and the weight
   upload in its steps 1–4), in every region in `REGIONS` (see "Adding a
   region" below). Ohio and Oregon
   already have both.
2. **EC2 GPU quota.** **Service Quotas > Amazon EC2 > Running On-Demand G
   and VT instances** must cover the largest of `INSTANCE_TYPES` (32 vCPUs
   for `g7e.8xlarge`) in each region. Ohio and Oregon were raised to 64 in
   Dec 2026. With spot in `MARKETS`, **All G and VT Spot Instance Requests**
   needs the same. `setup.sh` shows both.

## Adding a region

For example Virginia (`us-east-1`), already in `REGIONS`. The SageMaker
scripts make the bucket and image repo; the weights are copied AWS-to-AWS
from Ohio (about $1, then about $2/month to keep):

```bash
cd ~/BadgerInfer/burst_prototype/sagemaker && sed -i 's/^REGION=.*/REGION=us-east-1/' burst.env && ./01_iam.sh && ./02_image.sh && A=$(aws sts get-caller-identity --query Account --output text) && aws s3 sync s3://badgerinfer-burst-$A-us-east-2/qwen4-35b-a3b-nvfp4/ s3://badgerinfer-burst-$A-us-east-1/qwen4-35b-a3b-nvfp4/ --source-region us-east-2 --region us-east-1 && sed -i 's/^REGION=.*/REGION=us-east-2/' burst.env
```

Request the G and VT quotas there too (Before you start, step 2), then
`./setup.sh && ./frontdoor.sh update` here. Until the weights are there,
launches skip the region.

## Step 1 — Open CloudShell and get the scripts

Log in to the AWS account, open **CloudShell** (the `>_` icon; any region),
then:

```bash
cd ~/BadgerInfer && git pull && cd burst_prototype/ec2
```

If `~/BadgerInfer` doesn't exist in this region's CloudShell, clone it
first: `git clone https://github.com/qualiaMachine/BadgerInfer.git ~/BadgerInfer`.

## Step 2 — Setup

```bash
./setup.sh
```

Creates:

- the GPU server's role and the front door's role;
- the front door's fixed IP, TLS certificate (kept in SSM) and security
  group;
- in each region, the GPU server's security group (front door only) and the
  vLLM API key (in SSM Parameter Store, never printed).

It also checks the weights, image and quota in each region, and copies the
scripts the front door runs to S3. Fix anything marked MISSING.

Re-run it after changing `REGIONS` or any script here, then
`./frontdoor.sh update`. To let the gateway in (see `../gateway/GATEWAY.md`):
`./setup.sh --gateway "x.x.x.x/32"`; later runs reuse it.

## Step 3 — Front door

The first time:

```bash
./frontdoor.sh up
```

It launches the front door, attaches the fixed IP and installs itself
(about 2 min). It ends with the address the gateway uses,
`https://<fixed IP>/v1`. Then:

```bash
./frontdoor.sh check
```

`"gpu": null, "ready": false` means the front door is up and the GPU
server is asleep. That's the normal resting state.

## Step 4 — Wake the GPU server and test it

Through the front door, the way the gateway will call it (minus the campus
network). While asleep, each `selftest` gets an instant 503 and counts as
demand; the third within 2 minutes launches the GPU server:

```bash
./frontdoor.sh selftest && ./frontdoor.sh selftest && ./frontdoor.sh selftest && ./frontdoor.sh check
```

`check` should show `"launching": true`, then a `gpu`. About 8 minutes
later, `./frontdoor.sh selftest` should answer `200 ... answered by AWS`.

Or launch it directly:

```bash
./frontdoor.sh wake && sleep 480 && ./frontdoor.sh check
```

`wake` launches the GPU server, as overflow would. After about 8 minutes,
`check` should show `"ready": true`. If not, `./frontdoor.sh logs` shows the
launch (which zones had no GPU) and `./logs.sh` the GPU server's boot.

Then call vLLM on the GPU server itself:

```bash
./test.sh && ./test.sh long && ./test.sh stream
```

Each prints output tokens/s; `stream` also prints time to the first token.
First run (Dec 17): 135 tokens/s short, 154 tokens/s long, close to the
pilot's ~160. There's no 60-second limit here, unlike SageMaker.

`./start.sh` also launches the GPU server, and follows its boot in the
terminal. CloudShell dropping doesn't matter: the server keeps booting on
its own.

## Step 5 — Stop

```bash
./stop.sh
```

Or walk away: it terminates itself after 20 idle minutes. `stop.sh` leaves
the front door running. `./frontdoor.sh down` stops that too; only do that
once the gateway config no longer points at it, or overflow hangs until it
times out.

## Step 6 — Gateway

[GATEWAY.md](../gateway/GATEWAY.md): the one-user test, then the
production config.

## Watching it

```bash
./frontdoor.sh events
```

Counts for the last 30 days, then a timeline:

- wakes, and how many got a GPU or found none;
- GPU hours and their approximate cost;
- requests answered on AWS, and requests refused while it was asleep or
  booting;
- cold-start times, and which zones said `InsufficientInstanceCapacity`.

`./frontdoor.sh events 7` covers the last 7 days. The raw log is
`/var/lib/frontdoor/events.jsonl` on the front door.

How much overflow the pilot absorbed before AWS took any is in the
gateway's logs: see [GATEWAY.md](../gateway/GATEWAY.md#watching-it).

A request with the wrong API key gets a `401` and is not logged as an
event. If the gateway sends overflow but `events` shows no refusals, check
the `BURST_VLLM_API_KEY` variable in `se-litellm` first.

## Rotating the API key

If the key leaks (pasted somewhere, printed in a shared terminal), make a
new one. The front door only accepts the gateway's IP, so a leaked key
alone doesn't let anyone in, but rotate anyway:

```bash
for r in $(grep '^REGIONS=' ec2.env | cut -d'"' -f2); do aws ssm delete-parameter --region $r --name /badgerinfer-burst/vllm-api-key; done; ./setup.sh && ./frontdoor.sh update
```

`setup.sh` generates a new key and stores it in every region;
`frontdoor.sh update` restarts the front door so it loads it. A GPU
server that is running keeps the old key until it stops (`./stop.sh`).
Then update `BURST_VLLM_API_KEY` in `se-litellm` (**Settings > CI/CD >
Variables**) and re-run the `deploy:vm` job. Do the two close together:
until both match, overflow gets `401` from the front door, and whether
LiteLLM then falls back to the pilot or returns the error hasn't been
tested.

## Files

| File | When | What it does |
|------|------|--------------|
| `ec2.env` | edit as needed | Regions, instance types, vLLM args, safety timers, wake settings |
| `setup.sh` | once, and after changes | Roles, security groups, fixed IP, certificate, API key; checks prerequisites; uploads scripts |
| `frontdoor.sh` | as needed | Front door: `up`, `update`, `check`, `wake`, `selftest`, `events`, `logs`, `cert`, `down` |
| `frontdoor.py` | (runs on the front door) | Checks the key, forwards or answers 503, launches the GPU server, logs events |
| `frontdoor_events.py` | (runs on the front door) | Summary for `frontdoor.sh events` |
| `frontdoor_userdata.sh` | (runs on the front door) | Installs and starts `frontdoor.py` |
| `start.sh` | by hand, or the front door | Tries every zone, size and market until it gets a GPU; follows the boot unless `--no-follow` |
| `userdata.sh` | (runs on the GPU server) | Safety timers, weights, image, vLLM over HTTPS, idle watchdog |
| `test.sh` | testing | Calls vLLM on the GPU server; reports tokens/s |
| `logs.sh` | troubleshooting | GPU server boot log, vLLM log, GPU memory |
| `status.sh` | any time | What's running (GPU server and front door) and when it gets terminated |
| `extend.sh` | as needed | Pushes the GPU server's shutdown deadlines out |
| `stop.sh` | end of session | Terminates the GPU server |
| `destroy.sh` | end of prototype | Removes everything this folder created |
