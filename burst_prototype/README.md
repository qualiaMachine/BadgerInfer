# Cloud bursting to AWS

When the pilot's GPUs are full, the gateway sends the extra requests for
`qwen4-35b-a3b` to a GPU server in AWS running the same model, weights and
vLLM settings. The AWS server only exists while it's needed and deletes
itself when idle, so we pay by the hour of use, plus about $20 a month to
keep it ready. GPU time is capped at 40 hours a month, so the most it can
cost is about $230 a month.

**Status (Dec 21, 2026): works, not in production.** Tested end to end on
the real gateway with a hidden test model: overflow was answered on AWS.
Real `qwen4-35b-a3b` traffic doesn't use it yet. See
[Before production](#before-production).

Contents: [How it works](#how-it-works) ·
[Costs and billing](#costs-and-billing) ·
[Before production](#before-production) ·
[Running the AWS side](#running-the-aws-side) ·
[Gateway setup](#gateway-setup) ·
[What was tried](#what-was-tried) · [Files](#files)

## How it works

```
                      ┌──▶ pilot GPUs (on-prem) ── always tried first
users ──▶ gateway ────┤
         (LiteLLM)    └──▶ GPU proxy ──────────────▶ GPU server
                           AWS, tiny, always on      AWS, $3.36–5.27/hour while running
                           about $10/month           started by the GPU proxy when overflow
                                                     arrives; deletes itself after 20 idle min
```

AWS has two parts:

- The **GPU server** runs the model and costs $3.36–5.27 an hour while it
  runs. It doesn't exist until overflow arrives: 3 overflow requests within
  2 minutes make the GPU proxy launch one. It deletes itself after 20
  minutes with no requests.
- The **GPU proxy** is a tiny, always-on server in front of the GPU
  server, at a fixed address. It has no GPU and costs about $10 a month.
  The gateway never talks to the GPU server directly, only to the GPU
  proxy, which forwards each request to the GPU server if one is running,
  and launches one when overflow keeps arriving and none is. (Its scripts
  are named `frontdoor`.)

1. **Pilot first.** The pilot takes up to 16 requests at a time (8 being
   worked on, 8 waiting briefly). Outside a spike, that's every request.
2. **Overflow to AWS.** While the pilot already has 16, the gateway sends
   each new request to the GPU proxy instead. If earlier overflow already
   started a GPU server and it's finished starting up, it answers.
3. **Otherwise back to the pilot.** If the GPU server is asleep, starting,
   or AWS had none free, the GPU proxy says "not ready" in well under a
   second and the request waits in the pilot's queue, as it does today.
4. **Waking.** Three "not ready" requests within 2 minutes make the GPU
   proxy launch a GPU server. It's ready about 7 minutes later; from then on
   overflow is answered on AWS.
5. **Sleeping.** After 20 minutes with no requests, the GPU server deletes
   itself.

What users notice: during a spike, fewer long waits once AWS is up. AWS
answers start about 1 s later than the pilot's (extra network hops) and
stream at a similar speed. No new errors: anything AWS can't take waits for
the pilot. The first 7–10 minutes of a spike aren't helped. On days AWS has
no GPU free, nothing changes from today.

Users can't call AWS directly. It has no model name of its own, only extra
entries under `qwen4-35b-a3b`; the GPU proxy only lets in the gateway's IP
and needs an API key only the gateway has. Fairness between keys stays with
the gateway's existing per-key rate limiter.

## Costs and billing

| What | Cost |
|---|---|
| GPU server, while running | $3.36/h (`g7e.2xlarge`); $4.00 or $5.27/h for the larger sizes it falls back to; spot is cheaper |
| Each start, even for one request | About $1.50: 7 min starting plus 20 idle minutes before it deletes itself |
| Always on: GPU proxy, fixed IP, weights and image in 3 regions | About $15–20/month |
| **Most in a month** | **About $150–230**: the 40-hour GPU cap plus the always-on cost |

A start that finds no GPU costs nothing. The cap is set in `ec2/ec2.env`
([monthly cap](#what-keeps-it-from-running-up-a-bill)); `./frontdoor.sh
check` shows hours used and left this month, and `./frontdoor.sh events`
GPU hours and their cost. Everything is in its own AWS account
(`doit-rci-model-gateway`), so that account's bill is the whole cost.

**Billing back.** AWS cost isn't proportional to tokens, because of the
fixed cost and the per-start overhead. One workable split: fixed cost as
service overhead, and each burst's GPU cost divided by each team's share of
the tokens AWS answered during it. The GPU proxy's log gives each burst's
start and end; the gateway's spend logs show which requests AWS answered
(their `api_base` is the GPU proxy's IP). Not built yet.

**Tags.** Billing tags must come from UW–Madison's approved list
([KB 72454](https://kb.wisc.edu/72454), case-sensitive). Servers carry
`Project=badgerinfer-burst`, `Role` (`frontdoor` or `gpu`) and `Name`; GPU
servers also `Model`. Not yet tagged: the GPU servers' disks, the S3
buckets and the ECR repos.

## Before production

1. **Fresh API key for production.** Replace the one used in testing
   ([Rotating the API key](#rotating-the-api-key)).
2. **Switch the real model over** and remove the test model
   ([Production](#5-production)).
3. **Keep AWS in step with the pilot.** When the pilot's vLLM image,
   arguments or weights change, AWS must change too
   ([Updating to match the pilot](#updating-to-match-the-pilot)). Nothing
   checks this; if they drift, answers differ depending on which server
   responds.
4. **Alerts.** Spend is capped, but nobody is told when bursts happen,
   fail to find a GPU, or hit the monthly cap. At minimum, set up the
   budget email (`sagemaker/00_budget.sh`) and check `./frontdoor.sh
   events` weekly.
5. **Decide who runs the AWS side:** quotas, key rotation, image updates,
   failed starts.
6. **Campus network, later.** When the gateway moves to the Research
   Backbone Network, its traffic to the GPU proxy needs ACL entries in
   both directions ([step 1](#1-let-the-gateway-in)).

Limits that production doesn't fix:

- **LiteLLM upgrades can change routing.** `se-litellm` builds from
  `main-stable`; this was checked on 1.113.4 and 1.114.0. Not pinned on
  purpose while it's a pilot: a routing change can't overspend, because the
  cap lives in the GPU proxy.
- **GPUs aren't guaranteed.** This GPU type is scarce: most launch attempts
  in Dec 2026 found none free. Each start tries 3 sizes in 3 regions, on
  demand then spot. For known busy weeks, reserved capacity is the fix
  ([What was tried](#what-was-tried)).
- **Larger models need multi-GPU servers.** A quota raise to 192 vCPUs per
  region (enough for 8-GPU servers) is pending.

## Running the AWS side

Everything runs from AWS CloudShell in the burst account, in
`~/BadgerInfer/burst_prototype/ec2`. Settings are in `ec2/ec2.env`. No
secrets are in this repo: the API key, TLS key and gateway IP live in AWS
(SSM Parameter Store).

### What keeps it from running up a bill

- **Monthly cap:** at most `MAX_GPU_HOURS_MONTH` GPU server hours per
  calendar month (40, about $135–210). Before each launch the GPU proxy
  adds up this month's hours from its own log; once they're used up it
  launches nothing more until the next month, and overflow stays on the
  pilot. A server launched near the cap only gets the hours left, so the
  cap is overshot by an hour at most. To change it, edit `ec2/ec2.env`, then
  `./setup.sh && ./frontdoor.sh update`.
- Deletes itself after 20 idle minutes (a broken start counts as idle).
- Deletes itself 4 hours after boot regardless (`./extend.sh 2` pushes that
  to 2 hours from now); an AWS schedule deletes it 10 minutes later if the
  server hangs.
- Shuts down nightly at 2:00 Central.
- Shutting down deletes the server and its disk. Only one runs at a time.
- The GPU proxy may only launch the `g7e` sizes in `INSTANCE_TYPES`,
  tagged as this project's.
- Budget email, if set up with `sagemaker/00_budget.sh`.

### One-time setup

1. **CloudShell.** Log in to the AWS account, open **CloudShell** (the `>_`
   icon), then:
   ```bash
   git clone https://github.com/qualiaMachine/BadgerInfer.git ~/BadgerInfer; cd ~/BadgerInfer/burst_prototype/sagemaker
   ```
   Set `REGION` and `ALERT_EMAIL` in `burst.env`.
2. **Budget, bucket and image** (once per region, setting `REGION` each
   time):
   ```bash
   ./00_budget.sh && ./01_iam.sh && ./02_image.sh
   ```
   `01_iam.sh` makes the S3 bucket and ECR repo; `02_image.sh` copies the
   pilot's pinned vLLM image into ECR.
3. **Weights**, from the cluster's shared-models storage so AWS gets exactly
   what the pilot serves. `./creds.sh uploader` prints 1-hour upload
   credentials. Start a workspace in the `shared-models` project with image
   `amazon/aws-cli:latest` and the `shared-model-repository-project-3w4iu`
   PVC mounted at `/mnt/shared-models`, paste the credentials into its
   shell, then:
   ```bash
   aws s3 sync /mnt/shared-models/qwen4-35b-a3b-nvfp4 s3://$BUCKET/qwen4-35b-a3b-nvfp4/
   ```
   Delete the workspace afterwards. Other regions copy from Ohio instead
   ([Adding a region](#adding-a-region)).
4. **GPU quota.** **Service Quotas > Amazon EC2 > Running On-Demand G and VT
   instances**, and **All G and VT Spot Instance Requests**, at least 32
   vCPUs each (the largest size, `g7e.8xlarge`) in every region.
5. **Setup and GPU proxy:**
   ```bash
   cd ~/BadgerInfer/burst_prototype/ec2 && ./setup.sh && ./frontdoor.sh up && ./frontdoor.sh check
   ```
   `setup.sh` makes the roles, fixed IP, certificate, firewalls and API key,
   and checks weights, image and quota per region (fix anything marked
   MISSING). `frontdoor.sh up` launches the GPU proxy (about 2 min).
   `"gpu": null, "ready": false` is the normal resting state.

Re-run `./setup.sh && ./frontdoor.sh update` after changing `ec2.env` or
any script.

### Testing

Launch a GPU server and wait until it's ready:

```bash
cd ~/BadgerInfer/burst_prototype/ec2 && ./frontdoor.sh wake && until ./frontdoor.sh check | grep -q '"ready": true'; do sleep 20; done; echo READY
```

That prints nothing until it's ready (7–10 min), then `READY`. Still silent
after 15 minutes: Ctrl+C and `./frontdoor.sh check`. A launch that found no
GPU shows `"gpu": null` and the reason in `last_launch_result`. Then:

```bash
./frontdoor.sh selftest && ./test.sh && ./test.sh long
```

`selftest` calls through the GPU proxy like the gateway does and should
say `200 ... answered by AWS`. `test.sh` calls vLLM directly and prints
tokens/s (Dec 17: 135 short, 154 long, close to the pilot).

To stop: `./stop.sh`, or leave it to delete itself after 20 idle minutes.
`./frontdoor.sh down` also removes the GPU proxy; only do that after the
gateway config stops pointing at it, or overflow hangs until it times out.

### Day to day

- `./frontdoor.sh events`: this month's GPU hours against the cap, then the
  last 30 days (`events 7` for 7). Wakes and whether they got a GPU, zones with none, cold starts, GPU hours and cost,
  requests answered on AWS or refused while it was asleep, starting or over the cap.
- `./frontdoor.sh check`: current state, last launch result, and GPU hours
  used and left this month.
- `./frontdoor.sh logs`: the GPU proxy's log, including each zone tried.
- `./logs.sh`: the GPU server's boot log, vLLM log and GPU memory.
- `./status.sh`: what's running and when it gets deleted.

A request with the wrong API key gets a `401` and isn't logged as an event.
If the gateway sends overflow but `events` shows no refusals, check
`BURST_VLLM_API_KEY` in `se-litellm` first.

### Updating to match the pilot

1. Match the pilot's `qwen4-35b-vllm` workload: `VLLM_ARGS` in
   `ec2/ec2.env`, and `VLLM_TAG` in both `ec2/ec2.env` and
   `sagemaker/burst.env`.
2. New image: `sagemaker/02_image.sh` in each region. New weights: upload
   to Ohio as in setup step 3, then copy to the other regions as in
   [Adding a region](#adding-a-region).
3. `./setup.sh && ./frontdoor.sh update`, then `./stop.sh` so the next
   launch uses it.

### Rotating the API key

```bash
cd ~/BadgerInfer/burst_prototype/ec2 && for r in $(grep '^REGIONS=' ec2.env | cut -d'"' -f2); do aws ssm delete-parameter --region $r --name /badgerinfer-burst/vllm-api-key; done; ./setup.sh && ./frontdoor.sh update
```

That makes a new key in every region and restarts the GPU proxy with it.
A running GPU server keeps the old key until it stops (`./stop.sh`). Then
update `BURST_VLLM_API_KEY` in `se-litellm` and re-run its `deploy:vm` job.
Do both close together: until they match, overflow gets a `401`, and
whether the gateway then falls back to the pilot is untested.

### Adding a region

For example Virginia (`us-east-1`), already done. Bucket and image from the
SageMaker scripts, weights copied from Ohio (about $1):

```bash
cd ~/BadgerInfer/burst_prototype/sagemaker && sed -i 's/^REGION=.*/REGION=us-east-1/' burst.env && ./01_iam.sh && ./02_image.sh && A=$(aws sts get-caller-identity --query Account --output text) && aws s3 sync s3://badgerinfer-burst-$A-us-east-2/qwen4-35b-a3b-nvfp4/ s3://badgerinfer-burst-$A-us-east-1/qwen4-35b-a3b-nvfp4/ --source-region us-east-2 --region us-east-1 && sed -i 's/^REGION=.*/REGION=us-east-2/' burst.env
```

Request the GPU quotas there, add the region to `REGIONS` in `ec2.env`, then
`./setup.sh && ./frontdoor.sh update`. Launches skip a region until its
weights are there.

## Gateway setup

### 1. Let the gateway in

The GPU proxy's firewall needs the gateway's **outbound** IP, the address
its requests come from (`curl -s https://ifconfig.me` on the gateway VM, or
ask the service team). In CloudShell:

```bash
cd ~/BadgerInfer/burst_prototype/ec2 && ./setup.sh --gateway "x.x.x.x/32"
```

It should print `port 443 open to: x.x.x.x/32`. The IP is stored in AWS,
not in this repo.

When the gateway moves to the Research Backbone Network (not yet, Dec
2026), the RBN's stateless ACLs need both directions from Network Services:
gateway → GPU proxy IP on TCP 443, and GPU proxy IP from TCP source port
443 → gateway.

### 2. Certificate and key in `se-litellm`

- **Certificate** (public): copy the output of `./frontdoor.sh cert` into
  `config/burst-frontdoor-cert.pem`, and add to the `Dockerfile` after the
  config copy:
  `COPY config/burst-frontdoor-cert.pem /app/burst-frontdoor-cert.pem`
- **API key** (secret): print it in CloudShell and paste it straight into
  GitLab as a **Protected** and **Masked** CI/CD variable
  `BURST_VLLM_API_KEY`:
  ```bash
  aws ssm get-parameter --region us-east-2 --name /badgerinfer-burst/vllm-api-key --with-decryption --query Parameter.Value --output text
  ```
  Then add `BURST_VLLM_API_KEY=${BURST_VLLM_API_KEY}` to the `.env` block
  in the `deploy:vm` job of `.gitlab-ci.yml`.

### 3. The config

Three entries share the model name and are tried in `order`:

```yaml
  - model_name: qwen4-35b-a3b        # 1. the pilot, as now, capped
    litellm_params:
      ...                            # unchanged
      tpm: 50000
      order: 1
      max_parallel_requests: 16
  - model_name: qwen4-35b-a3b        # 2. AWS, through the GPU proxy
    litellm_params:
      model: hosted_vllm/qwen4-35b-a3b
      api_base: https://<GPU proxy IP>/v1
      api_key: os.environ/BURST_VLLM_API_KEY
      ssl_verify: /app/burst-frontdoor-cert.pem
      tpm: 25000
      order: 2
  - model_name: qwen4-35b-a3b        # 3. the pilot again, uncapped
    litellm_params:
      model: <same as entry 1>
      api_base: <same as entry 1>
      api_key: <same as entry 1>
      order: 3
```

Each entry also gets `model_info: access_groups: ["general"]` like the
other models.

Why these numbers:

- **`max_parallel_requests: 16`:** the pilot runs 8 requests at once; 16
  lets 8 more queue briefly before AWS takes the rest. It counts per
  gateway worker, and `se-litellm` runs one.
- **`tpm`:** the rate limiter treats the model's capacity as the sum,
  75,000 tokens a minute, and starts sharing fairly at about two-thirds of
  that. AWS is counted at half its real speed so that, with AWS asleep, fair
  sharing starts near what the pilot alone can do (about 54,000). Counting
  it in full would let heavy users crowd out light ones until AWS is up.
- **`hosted_vllm/`, not `openai/`:** `openai/` ignores a per-model
  `ssl_verify`, so it would reject the GPU proxy's certificate. Same API
  underneath; checked to send and return the same thing (image inputs not
  checked).
- **No separate model name with fallbacks:** a key can only fall back to a
  model it may call directly, so a separately named burst model would be
  callable by name.

### 4. Test with one user

Use a hidden copy so real traffic isn't touched: the same three entries
under `model_name: qwen4-35b-a3b-burst-test`, with
`access_groups: ["burst-test"]` instead of `general`, and
`max_parallel_requests: 1` so a second request at the same moment
overflows. Only teams given `burst-test` (or admins with
`all-proxy-models`) can see it:

```powershell
python scripts\provision_gateway_keys.py --set-models <your team> --models general burst-test --overwrite --apply
```

With AWS up (see [Testing](#testing)), and within 20 minutes of `READY`,
from PowerShell on campus or GlobalProtect with your own gateway key:

```powershell
$env:OPENAI_API_KEY = "<your gateway key>"; python burst_prototype\gateway\burst_test.py --aws-ip <GPU proxy IP>
```

It sends 4 requests at once and labels who answered. Expected, and the
Dec 21 result: 1 `pilot` and 3 `AWS`, all `200`. With `--rounds 20 --every
30` after `./stop.sh`, it shows the wake: all `pilot` at first, `AWS` from
about 8 minutes in (passed locally; not yet run on the real gateway).

Afterwards, remove the test entries and the `burst-test` group from your
team.

### 5. Production

Add `order: 1` and `max_parallel_requests: 16` to the existing
`qwen4-35b-a3b` entry, and add entries 2 and 3. Merge. Keys and users don't
change anything.

To turn bursting off, delete entry 2. Don't take the GPU proxy down while
the config points at it: requests would hang until they time out.

To see what the pilot kept versus AWS, use the gateway's spend logs:
`api_base` is the GPU proxy's IP when AWS answered.

## What was tried

The model's weights are 47 GB (NVFP4), so it needs a single GPU over 48 GB
(the pilot's RTX PRO 6000 96 GB, `g7e` in AWS; or an H100 80 GB) or several
smaller GPUs. AWS had to serve the *same* model, so answers don't depend on
which server responds.

### EC2 server, launched on demand: chosen

Our own scripts launch a plain EC2 GPU server, load the weights and start
vLLM; the GPU proxy decides when. It works through the real gateway.

Why it found GPUs when SageMaker didn't:

- **More places to look, fast.** An EC2 launch that finds no capacity fails
  in seconds, so each wake tries every zone in 3 regions, 3 server sizes,
  on demand and then spot: up to 60 tries in about 6 minutes. A SageMaker
  endpoint asks one region per attempt and takes 15–20 minutes to say no,
  so you get a few tries an hour.
- **Spot.** EC2 can fall back to spot, AWS's spare capacity, which is often
  free when on demand isn't. SageMaker inference endpoints can't use spot.
- **A separate pool.** SageMaker runs on capacity AWS keeps apart from
  EC2's. AWS doesn't publish sizes, but EC2 found a `g7e` the day after
  SageMaker had failed in the same region.

Downsides: we run the servers ourselves (the GPU proxy, certificate,
firewall, image updates), each wake takes 7 minutes, and the GPUs are still
scarce: half the launch attempts found none anywhere.

### SageMaker scale-to-zero: abandoned

AWS's managed option: an endpoint that shrinks to zero servers when idle
and starts one on the first request. It looked like the least work, but:

- It never got a GPU big enough for this model: 7 attempts over two regions
  and two accounts, each failing after 15–20 minutes. Only a small L40S,
  too small, came up.
- Each request has a hard 60-second limit, which long reasoning answers
  exceed.
- Every wake takes 20–30 minutes: a new server plus a 47 GB download.
- The gateway would need AWS credentials. The UW organization blocks IAM
  users and role sessions last an hour, so that needs IAM Roles Anywhere or
  an exception from the UW AWS team.

### Reserved capacity: not tried

AWS will guarantee GPUs (On-Demand Capacity Reservations, or Capacity
Blocks booked for set dates), but you pay whether they're used or not.
Worth pricing for known crunch weeks such as finals, not as the default.

### Bedrock: ruled out

Bedrock's own models are different models (Qwen3, GPT-OSS). Its Custom
Model Import doesn't support the Qwen4 architecture or quantized weights,
and stops at 128K context.

### Capacity and measurements

Capacity, Dec 15–21: EC2 got a `g7e` on 5 of 10 launch attempts, each
trying every zone; the other 5 found none anywhere. The last three
successes were all in us-west-2d. A small L40S came up within minutes on
two different accounts while `g7e` failed on both, so it's scarcity, not
our account. There's no AWS API for on-demand capacity; launching is the only
real test (`./frontdoor.sh wake` costs nothing if none is free).

Measured on EC2: cold start 7 min (boot 0.5, weights from S3 and image in
parallel 2, vLLM load 4); 135–154 tokens/s for one request, like the pilot;
through the gateway, AWS first token 0.8–1.6 s against the pilot's 0.3 s.

Account notes: the UW organization blocks IAM users (roles only, 1-hour
sessions). GPU quotas approved by Dec 21: G and VT 64 vCPUs on demand and 32
spot in Ohio, Oregon and Virginia; H100 (P) 16 vCPUs in Ohio and Oregon.
`CASE_CLOSED` on a quota request doesn't mean approved: check the value with
`aws service-quotas get-service-quota`. CloudShell drops after 20–30 idle
minutes and its home folder is per region. Not every default subnet gives
out public IPs, so `start.sh` always asks for one.

Open: how often a GPU is free at busy times; how often AWS reclaims a spot
server mid-burst; whether reserved capacity is worth it; the billing split.

## Files

| File | What it does |
|---|---|
| `ec2/ec2.env` | Settings: regions, instance types, vLLM image and args, timers, wake rules |
| `ec2/setup.sh` | Roles, firewalls, fixed IP, certificate, API key; checks prerequisites |
| `ec2/frontdoor.sh` | GPU proxy: `up`, `update`, `check`, `wake`, `selftest`, `events`, `logs`, `cert`, `down` |
| `ec2/frontdoor.py`, `frontdoor_events.py`, `frontdoor_userdata.sh` | Run on the GPU proxy |
| `ec2/start.sh`, `userdata.sh` | Launch the GPU server (every zone, size, market) and set it up |
| `ec2/stop.sh`, `extend.sh`, `status.sh`, `logs.sh`, `test.sh` | Stop, extend, inspect and test the GPU server |
| `ec2/destroy.sh` | Removes everything `ec2/` created |
| `gateway/burst_test.py` | Overflow test through the gateway |
| `sagemaker/` | The abandoned SageMaker prototype. Still used: `00_budget.sh`, `01_iam.sh`, `02_image.sh`, `creds.sh` |
