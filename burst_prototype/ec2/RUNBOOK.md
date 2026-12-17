# Burst prototype: EC2 GPU server

Prototype for sending the gateway's overflow to AWS **without changing the
model**. One EC2 server with the pilot's GPU (1× RTX PRO 6000, `g7e.2xlarge`)
runs the pilot's exact `qwen4-35b-a3b`: same weights (RadixArk NVFP4
checkpoint), same pinned vLLM nightly image, same vLLM arguments.

This replaced the [SageMaker prototype](../sagemaker/RUNBOOK.md) after
SageMaker couldn't get a GPU big enough for this model. Why, and what else
was tried: [FINDINGS.md](../FINDINGS.md).

How it works:

- **Nothing runs between uses.** `start.sh` launches a fresh server and the
  server deletes itself (terminates) when done. Between uses you pay only
  for the weights in S3, the image in ECR and the fixed IP, about $6/month.
- **Any zone, any region.** g7e GPUs are scarce: in Dec 2026, 1 of 14 zone
  attempts got one. `start.sh` tries every zone in every region in
  `REGIONS` until one has a GPU free.
- **Weights load at boot** from S3 to the server's own fast disk (about
  1–2 min), while the image downloads in parallel. Then vLLM starts.
- **Same address every time.** A fixed public IP moves to each new server,
  so the gateway config never changes.
- **No SSH, no open ports for testing.** `test.sh` and `logs.sh` run
  commands on the server through AWS Systems Manager. Port 8000 stays
  closed unless you list addresses in `ALLOWED_CIDRS`.

## What keeps it from running up a bill

- **Idle shutdown.** The server terminates itself after `IDLE_MINUTES`
  (default 20) with no requests. A server whose vLLM never comes up counts
  as idle too, so a broken start also goes away.
- **Lifetime.** The server terminates itself `LIFETIME_HOURS` (default 4)
  after boot. `./extend.sh 2` pushes that to 2 hours from now.
- **AWS-side dead-man's switch.** An AWS schedule terminates the server 10
  minutes after its lifetime, in case the server itself hangs.
- **Nightly backstop.** The server shuts down at 2:00 Central every night.
- **Shutting down = terminating.** Nothing is left behind stopped and
  billing for disk.
- **One server at a time.** `start.sh` refuses to start a second.
- **Budget email**, if you set one up with `../sagemaker/00_budget.sh`.

`g7e.2xlarge` costs a few dollars an hour on demand (the SageMaker version of
the same machine is $4.20/h in Ohio), so a full 4-hour session is under $20.
Run `./stop.sh` when you're done anyway.

## Before you start (one time)

1. **The SageMaker prototype's storage.** The weights bucket and image repo
   come from `../sagemaker` (`01_iam.sh`, `02_image.sh` and the weight
   upload in its steps 1–4), in every region in `REGIONS`. Ohio and Oregon
   already have both.
2. **EC2 GPU quota.** **Service Quotas > Amazon EC2 > Running On-Demand G
   and VT instances** must be at least 8 (vCPUs) in each region. Ohio and
   Oregon were raised to 64 in Dec 2026.

## Step 1 — Open CloudShell and get the scripts

Log in to the AWS account, open **CloudShell** (the `>_` icon; any region),
then:

```bash
cd ~/BadgerInfer && git pull && cd burst_prototype/ec2
```

If `~/BadgerInfer` doesn't exist in this region's CloudShell, clone it
first: `git clone https://github.com/qualiaMachine/BadgerInfer.git ~/BadgerInfer`.

## Step 2 — Setup (one time)

```bash
./setup.sh
```

Creates the server's role, a security group, a fixed IP and the vLLM API key
(stored in SSM Parameter Store, never printed) in each region, and checks
the weights, image and quota there. Fix anything it marks MISSING. Re-run it
after changing `ALLOWED_CIDRS` or `REGIONS`.

## Step 3 — Start the server

```bash
./start.sh
```

It tries each zone and prints `InsufficientInstanceCapacity` for the ones
with no GPU free. When one works it prints `GOT ONE`, arms the dead-man's
switch, attaches the fixed IP, then follows the boot:

```
  15:02:11 booted
  15:02:12 safety: lifetime 4 h, nightly shutdown 02:00:00 America/Chicago
  15:02:40 weights downloaded (44G)
  ...
  15:09:30 READY
```

If no zone has a GPU, nothing is running; try again later. Note the time
from launch to `READY`: that's how long overflow would wait for a cold start.
First run (Dec 17) took 7 min; vLLM loading and warming up is 4 of that.

CloudShell dropping doesn't matter here: the server keeps booting on its
own. Check on it with `./status.sh` or `./logs.sh`.

## Step 4 — Test

```bash
./test.sh
```

Short answer, `finish: stop`. Then speed:

```bash
./test.sh long
```

```bash
./test.sh stream
```

Each prints output tokens/s; `stream` also prints time to the first token.
Compare with the pilot (about 160 tokens/s for a single request). First run
(Dec 17): 135 tokens/s short, 154 tokens/s long. There's no
60-second limit here, unlike SageMaker.

If something's wrong: `./logs.sh` (boot log, last vLLM lines, GPU memory),
or `./logs.sh 200` for more vLLM lines.

## Step 5 — Stop

```bash
./stop.sh
```

Or walk away: it terminates itself after 20 idle minutes.

## Step 6 — Gateway (not built yet)

What's left before real overflow can reach it:

1. **Let the gateway in.** Put the gateway VM's outbound IP in
   `ALLOWED_CIDRS` as `x.x.x.x/32`, then `./setup.sh`.
2. **Encrypt the traffic.** vLLM serves plain HTTP on port 8000, so the API
   key would cross the internet unencrypted. Options: vLLM's own TLS
   (`--ssl-certfile`/`--ssl-keyfile`) with a self-signed cert the gateway is
   told to trust, a campus DNS name with a real certificate, or a private
   network link. Decide before sending real traffic.
3. **Gateway config.** A test group that overflows to the server with the
   `openai/` provider, like every other model, plus the pilot as the final
   fallback for while the server is asleep or booting:
   - `api_base: https://<fixed IP or DNS name>:8000/v1`
   - `api_key: os.environ/BURST_VLLM_API_KEY`, a GitLab CI/CD variable
     (Protected, Masked) holding the key from
     `aws ssm get-parameter --name /badgerinfer-burst/vllm-api-key --with-decryption --query Parameter.Value --output text`
4. **Waking it.** Unlike SageMaker, the gateway can't wake an EC2 server.
   For now, `./start.sh` by hand or on a schedule for busy days. Automatic
   wake-up (something watching pilot load and calling start) is a later
   step.

## Files

| File | When | What it does |
|------|------|--------------|
| `ec2.env` | edit as needed | Regions, instance type, vLLM args, safety timers, `ALLOWED_CIDRS` |
| `setup.sh` | once | Role, security group, fixed IP, API key; checks prerequisites |
| `start.sh` | each session | Tries every zone until it gets a GPU, then follows the boot |
| `userdata.sh` | (runs on the server) | Safety timers, weights, image, vLLM, idle watchdog |
| `test.sh` | testing | Calls vLLM on the server; reports tokens/s |
| `logs.sh` | troubleshooting | Boot log, vLLM log, GPU memory |
| `status.sh` | any time | What's running and when it gets terminated |
| `extend.sh` | as needed | Pushes the shutdown deadlines out |
| `stop.sh` | end of session | Terminates the server |
| `destroy.sh` | end of prototype | Removes everything this folder created |
