# Burst prototype: running the AWS side

How to set up, run and look after the AWS half of cloud bursting: the front
door and the on-demand GPU server. What the whole thing is, what it costs
and what's left before production: [README](../README.md). The gateway
half: [GATEWAY.md](../gateway/GATEWAY.md).

Everything here runs from AWS CloudShell in the burst account. No secrets
are in this repo: the API key, TLS key and the gateway's IP live in AWS
(SSM Parameter Store).

## The pieces

```
gateway ──HTTPS 443──▶ front door (t4g.micro, always on, fixed IP) ──HTTPS 8000──▶ GPU server (g7e, on demand)
```

- **Front door** (`frontdoor.py`). The only thing the gateway talks to. It
  holds the fixed IP and a TLS certificate the gateway pins, and checks the
  API key on every request. Its firewall only lets in the gateway's IP.
  - GPU server ready: passes the request through and streams the answer.
  - GPU server asleep or starting: answers `503` at once, so the gateway
    moves on to the pilot without waiting.
  - 3 such requests within 2 minutes (`WAKE_REQUESTS`, `WAKE_WINDOW_S`)
    launch a GPU server. So does `./frontdoor.sh wake`.
  - Logs every launch attempt, cold start, GPU hour and refused request.
- **GPU server** (`start.sh` launches it, `userdata.sh` sets it up). Runs
  the pilot's exact image, weights and vLLM arguments (`ec2.env`). It only
  accepts connections from the front door, and deletes itself when idle.
  - Launching tries each size in `INSTANCE_TYPES` (same single GPU, cheapest
    first) in every zone of every region in `REGIONS`, on demand and then
    spot (`MARKETS`), until one is free. AWS can take a spot server back at
    2 minutes' notice; requests in flight then go back to the pilot.
  - Startup: weights from S3 to local disk while the image downloads, then
    vLLM loads. About 7 minutes from launch to ready.
- **No SSH, no test ports.** `test.sh`, `logs.sh` and `frontdoor.sh` run
  commands on the servers through AWS Systems Manager.

## What stops it running up a bill

- **Idle:** the GPU server deletes itself after `IDLE_MINUTES` (20) with no
  requests. A server whose vLLM never comes up counts as idle, so a broken
  start goes away too.
- **Lifetime:** it deletes itself `LIFETIME_HOURS` (4) after boot, whatever
  it's doing. `./extend.sh 2` pushes that to 2 hours from now. If overflow
  continues, the front door launches a fresh one.
- **Dead-man's switch:** an AWS schedule deletes it 10 minutes after its
  lifetime, in case the server itself hangs.
- **Nightly:** it shuts down at 2:00 Central.
- **Nothing left behind:** shutting down deletes the server and its disk.
- **One at a time:** `start.sh` refuses to start a second GPU server.
- **Limited permissions:** the front door may only launch the `g7e` sizes in
  `INSTANCE_TYPES`, tagged as this project's. Nothing else.
- **Budget email**, if set up with `../sagemaker/00_budget.sh`.

Costs: [README](../README.md#costs). GPU servers are tagged
`Project=badgerinfer-burst`, `Role=gpu`, `Model=<served model>` and the
front door `Role=frontdoor`, so Cost Explorer can split them.

## Setting it up

### Before you start (one time per region)

1. **Weights and image.** The S3 bucket and ECR image come from the
   SageMaker prototype's steps 1–4 (`../sagemaker`). Ohio, Oregon and
   Virginia have them. New region: [Adding a region](#adding-a-region).
2. **GPU quota.** **Service Quotas > Amazon EC2 > Running On-Demand G and VT
   instances** must cover the largest of `INSTANCE_TYPES` (32 vCPUs for
   `g7e.8xlarge`), and **All G and VT Spot Instance Requests** the same if
   `MARKETS` includes spot. Current values: [FINDINGS](../FINDINGS.md#account-facts).
   `setup.sh` shows them.

### Step 1: get the scripts

Log in to the AWS account and open **CloudShell** (the `>_` icon, any
region):

```bash
cd ~/BadgerInfer && git pull && cd burst_prototype/ec2
```

If `~/BadgerInfer` doesn't exist in this region's CloudShell, clone it
first: `git clone https://github.com/qualiaMachine/BadgerInfer.git ~/BadgerInfer`.

### Step 2: setup

```bash
./setup.sh
```

Creates (or checks) the roles, the front door's fixed IP, TLS certificate
and firewall, and in each region the GPU server's firewall and the API key.
Checks weights, image and quota per region, and copies the front door's
scripts to S3. Fix anything marked MISSING.

Re-run it after changing `ec2.env` or any script here, then
`./frontdoor.sh update`. To let the gateway in, add its IP once:
`./setup.sh --gateway "x.x.x.x/32"` ([GATEWAY.md, step 1](../gateway/GATEWAY.md#step-1-let-the-gateway-in)).
Later runs reuse it.

### Step 3: front door

```bash
./frontdoor.sh up && ./frontdoor.sh check
```

Launches the front door, attaches the fixed IP and installs it (about 2
min). It prints the address the gateway uses, `https://<fixed IP>/v1`.
`"gpu": null, "ready": false` is the normal resting state: front door up,
GPU server asleep.

### Step 4: test it

Launch a GPU server and wait for it:

```bash
./frontdoor.sh wake && until ./frontdoor.sh check | grep -q '"ready": true'; do sleep 20; done; echo READY
```

That prints nothing until the server is ready (7–10 min), then `READY`.
If it's still silent after 15 minutes, press Ctrl+C and run
`./frontdoor.sh check`. A launch that found no GPU shows `"gpu": null` and
the reason in `last_launch_result`.

Then:

```bash
./frontdoor.sh selftest && ./test.sh && ./test.sh long && ./test.sh stream
```

- `selftest` calls through the front door, as the gateway does, and should
  say `200 ... answered by AWS`.
- `test.sh` calls vLLM on the GPU server directly and prints tokens/s
  (`stream` also prints time to first token). Dec 17: 135 tokens/s short,
  154 long, close to the pilot.

`./start.sh` launches a GPU server too, and follows its boot in the
terminal. If CloudShell drops, the server keeps booting.

### Step 5: stop

```bash
./stop.sh
```

Or leave it: it deletes itself after 20 idle minutes. `stop.sh` leaves the
front door running. `./frontdoor.sh down` removes that too; only do that
once the gateway config no longer points at it, or overflow requests hang
until they time out.

### Step 6: the gateway

[GATEWAY.md](../gateway/GATEWAY.md).

## Day to day

### What happened

```bash
./frontdoor.sh events
```

Last 30 days (`events 7` for 7): wakes and whether they got a GPU, which
zones had none, cold-start times, GPU hours and cost, and requests answered
on AWS or refused while it was asleep or starting. The raw log is
`/var/lib/frontdoor/events.jsonl` on the front door.

How much overflow the pilot kept versus AWS is in the gateway's logs:
[GATEWAY.md](../gateway/GATEWAY.md#watching-it).

A request with the wrong API key gets a `401` and isn't logged as an event.
If the gateway sends overflow but `events` shows no refusals, check
`BURST_VLLM_API_KEY` in `se-litellm` first.

### When something's wrong

- `./frontdoor.sh check`: front door state, current GPU server, last launch
  result.
- `./frontdoor.sh logs`: the front door's log, including each zone tried.
- `./logs.sh`: the GPU server's boot log, vLLM log and GPU memory.
- `./status.sh`: what's running and when it gets deleted.

### Updating to match the pilot

The AWS server must run exactly what the pilot runs. When the pilot's vLLM
image, arguments or weights change:

1. Match the pilot's `qwen4-35b-vllm` workload: `VLLM_ARGS` in `ec2.env`,
   and `VLLM_TAG` in both `ec2.env` and `../sagemaker/burst.env`.
2. New image: run `../sagemaker/02_image.sh` once per region, setting
   `REGION` in `burst.env` each time as in [Adding a region](#adding-a-region).
   New weights: upload them to Ohio, then copy them to the other regions
   the same way.
3. `./setup.sh && ./frontdoor.sh update`, then `./stop.sh` so the next
   launch picks it up.

### Rotating the API key

If the key leaks (pasted somewhere, printed in a shared terminal), make a
new one. The front door only lets in the gateway's IP, so the key alone
doesn't let anyone in, but rotate anyway:

```bash
for r in $(grep '^REGIONS=' ec2.env | cut -d'"' -f2); do aws ssm delete-parameter --region $r --name /badgerinfer-burst/vllm-api-key; done; ./setup.sh && ./frontdoor.sh update
```

`setup.sh` makes a new key and stores it in every region; `frontdoor.sh
update` restarts the front door with it. A running GPU server keeps the old
key until it stops (`./stop.sh`). Then update `BURST_VLLM_API_KEY` in
`se-litellm` (**Settings > CI/CD > Variables**) and re-run its `deploy:vm`
job. Do both close together: until they match, overflow gets `401`, and
whether the gateway then falls back to the pilot is untested.

### Adding a region

For example Virginia (`us-east-1`), which is already set up. The SageMaker
scripts make the bucket and image repo; the weights are copied AWS-to-AWS
from Ohio (about $1, then $1–2/month to keep):

```bash
cd ~/BadgerInfer/burst_prototype/sagemaker && sed -i 's/^REGION=.*/REGION=us-east-1/' burst.env && ./01_iam.sh && ./02_image.sh && A=$(aws sts get-caller-identity --query Account --output text) && aws s3 sync s3://badgerinfer-burst-$A-us-east-2/qwen4-35b-a3b-nvfp4/ s3://badgerinfer-burst-$A-us-east-1/qwen4-35b-a3b-nvfp4/ --source-region us-east-2 --region us-east-1 && sed -i 's/^REGION=.*/REGION=us-east-2/' burst.env
```

Request the GPU quotas there too, add the region to `REGIONS` in `ec2.env`,
then `./setup.sh && ./frontdoor.sh update`. Launches skip a region until its
weights are there.

## Files

| File | When | What it does |
|------|------|--------------|
| `ec2.env` | edit as needed | Regions, instance types, vLLM image and args, safety timers, wake settings |
| `setup.sh` | once, and after changes | Roles, firewalls, fixed IP, certificate, API key; checks prerequisites; uploads the front door's scripts |
| `frontdoor.sh` | as needed | Front door: `up`, `update`, `check`, `wake`, `selftest`, `events`, `logs`, `cert`, `down` |
| `frontdoor.py` | runs on the front door | Checks the key, forwards or answers 503, launches the GPU server, logs events |
| `frontdoor_events.py` | runs on the front door | The summary behind `frontdoor.sh events` |
| `frontdoor_userdata.sh` | runs on the front door | Installs and starts `frontdoor.py` |
| `start.sh` | by hand, or the front door | Tries every zone, size and market until it gets a GPU; follows the boot unless `--no-follow` |
| `userdata.sh` | runs on the GPU server | Safety timers, weights, image, vLLM over HTTPS, idle watchdog |
| `test.sh` | testing | Calls vLLM on the GPU server; reports tokens/s |
| `logs.sh` | troubleshooting | GPU server boot log, vLLM log, GPU memory |
| `status.sh` | any time | What's running and when it gets deleted |
| `extend.sh` | as needed | Pushes the GPU server's shutdown deadlines out |
| `stop.sh` | end of a session | Deletes the GPU server |
| `destroy.sh` | end of the project | Removes everything this folder created |
