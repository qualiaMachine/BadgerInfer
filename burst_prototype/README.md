# Cloud bursting to AWS

When the pilot's GPUs are full, the gateway sends the extra requests for
`qwen4-35b-a3b` to a GPU server in AWS running the same model, weights and
vLLM settings. The AWS server only exists while it's needed and deletes
itself when idle, so we pay by the hour of use, plus about $20 a month for
the parts that stay in AWS all the time. We set our own limit on GPU time,
currently 40 hours a month, so the most it can cost is about $230 a month.
The limit is one setting and can be raised or lowered.

**Status (Dec 21, 2026): works, not in production.** Tested end to end on
the real gateway with a hidden test model: overflow was answered on AWS.
Real `qwen4-35b-a3b` traffic doesn't use it yet. See
[Before production](#before-production).

Contents: [How it works](#how-it-works) ·
[Costs and billing](#costs-and-billing) ·
[Data handling](#data-handling) ·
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

AWS has two parts, in the order a request reaches them:

- The **GPU proxy** is a tiny, always-on server at a fixed address. It has
  no GPU and costs about $10 a month. The gateway only ever talks to the
  GPU proxy, which decides when to launch a GPU server and forwards
  requests to it once it's up. (Its scripts are named `frontdoor`.)
- The **GPU server** runs the model and costs $3.36–5.27 an hour, only
  while it exists. The GPU proxy launches it when overflow arrives, and it
  deletes itself after 20 minutes with no requests.

What happens to each request:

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
   overflow is answered on AWS. If AWS has no GPU free, it waits 5 minutes
   before trying again.
5. **Sleeping.** After 20 minutes with no requests, the GPU server deletes
   itself.

What users notice: during a spike, fewer long waits once AWS is up. AWS
answers start about 1 s later than the pilot's (extra network hops) and
stream at a similar speed. Anything AWS can't take waits for the pilot, so
users see no new errors, with one exception: an answer in progress on AWS
is cut off if the GPU server is deleted mid-answer (see the limits under
[Before production](#before-production)). The first 7–10 minutes of a
spike aren't helped. On days AWS has no GPU free, nothing changes from
today.

Users can't call AWS directly. It has no model name of its own, only extra
entries under `qwen4-35b-a3b`; the GPU proxy only lets in the gateway's IP
and needs an API key only the gateway has. Fairness between keys stays with
the gateway's existing per-key rate limiter.

## Costs and billing

| What | Cost |
|---|---|
| GPU server, only while one is running | $3.36/h (`g7e.2xlarge`); $4.00 or $5.27/h for the larger sizes it falls back to; spot is cheaper |
| Each start, even for one request | About $1.50: 7 min starting plus 20 idle minutes before it deletes itself |
| Paid every month, even if nothing bursts | About $15–20: the GPU proxy and its fixed IP (about $10), plus storing the model files and vLLM image in 3 regions (about $5–10) |
| **Most in a month, at our current limit** | **About $150–230**: 40 GPU hours ($135–210) plus the $15–20 above |

The 40-hour limit is ours, not AWS's: it's `MAX_GPU_HOURS_MONTH` in
`aws/ec2.env`, enforced by the GPU proxy
([how](#what-keeps-it-from-running-up-a-bill)). Raise or lower it and the
monthly maximum moves with it, about $35–55 for every 10 hours; 0 removes
the limit. A start that finds no GPU costs nothing. `./frontdoor.sh
check` shows the hours used and left this month; `./frontdoor.sh events`
shows GPU hours and their cost. Everything is in its own AWS account
(`doit-rci-model-gateway`), so that account's bill is the whole cost.

**Tags.** Billing tags must come from UW–Madison's approved list
([KB 72454](https://kb.wisc.edu/72454), case-sensitive). Servers carry
`Project=badgerinfer-burst`, `Role` (`frontdoor` or `gpu`) and `Name`; GPU
servers also `Model`. Not yet tagged: the GPU servers' disks, the S3
buckets and the ECR repos.

### Who pays for AWS

Not decided, and nothing is built. It has to be billed back: demand is
effectively unlimited, and during the first BadgerInfer buildout the campus
side will have only a few GPU nodes and is expected to be short of
capacity. AWS will carry real load, and the GPU-hour limit will be set well
above the 40 hours used for testing. Every 100 GPU hours a month is about
$340–530.

GPU cost follows the tokens served closely enough that a split by tokens is
fair in amount. Two things have to be chosen: whose tokens count, and how
owning nodes changes a team's share.

**Whose tokens count:**

| Split the month's AWS bill by | Who ends up paying | How fair |
|---|---|---|
| Tokens AWS answered | Whoever's requests happened to land on AWS | Luck of timing. A light user who sends one request at a busy moment pays; a heavy user whose requests stayed on the pilot doesn't, though they filled it |
| All `qwen4-35b-a3b` tokens that month | Everyone, by total use | Simplest to explain. Ignores timing: heavy overnight users help pay for daytime peaks they had no part in |
| Tokens used while a GPU server was running, whichever server answered | Teams active during the busy periods, by how much they used then | Charges only for the hours that cost money, and not by luck. Use at quiet times is free however heavy |
| Tokens above a team's fair share while the pilot is full | The heavy users who caused the overflow | Closest to "whoever caused it pays". Needs the overflow to be its own model that users call by name, which we ruled out: the AWS server must never be callable directly |
| Opt-in: only teams that fund bursting get it, and the bill is split among them by one of the rows above | Only teams that asked for it | Nobody pays for something they didn't ask for, and it fits a best-effort service: everyone else waits on the campus GPUs as today. Needs routing by team, which isn't built; today every key overflows to AWS |

Recommended: the third, use during the hours AWS was running. It needs no
change to the routing, and the data exists: the GPU proxy's event log has
the start and end of every GPU run, and the gateway's spend logs have each
team's tokens by time. If bursting becomes opt-in, the same split applies
among the teams that opted in.

**Weighting by nodes owned.** A team that owns campus nodes has already
paid for capacity, so it should be charged only for use beyond what its own
nodes provide. For each period AWS was running:

1. A team's allowance is its share of the campus nodes times the tokens
   the campus GPUs served in that period. A team with no nodes has none.
2. Its chargeable use is its tokens in that period minus its allowance,
   and never below zero.
3. The period's AWS cost is split in proportion to chargeable use.

Example: in one period the campus GPUs serve 10M tokens and AWS 4M. Team A
owns half the nodes and uses 6M, so 5M is covered and 1M is chargeable.
Team B owns none and uses 6M, all chargeable. Team C owns a quarter and
uses 2M, under its 2.5M allowance, so nothing is chargeable. A pays one
seventh of that period's cost and B six sevenths.

Still to decide: who gets the allowance for centrally funded nodes (nobody,
or every team equally), and whether an owner's unused allowance carries
over between periods.

What gets split is the whole AWS bill, so the $15–20 paid every month and
the 27 minutes each start costs (starting up, then idling before shutdown)
are shared in the same proportions. A small monthly script would do all of
this from the two logs; it isn't written.

Revisit after a semester of real bursts: the logs will show how often AWS
ran, what it cost and which teams were active.

## Data handling

**BadgerInfer is for public data only**
([usage policy](../docs/usage-policy.md)). It is not approved for HIPAA/PHI,
FERPA, PII or any other sensitive or restricted data, on campus or on AWS.
Bursting doesn't change that, and nothing below makes it safe to send such
data.

What bursting changes is where a request can be processed:

- **What goes to AWS:** the full request and answer of each overflow
  request to `qwen4-35b-a3b`. Users can't see or choose which server
  answers, so any request to this model may be processed on AWS.
- **Where:** GPU servers run in Ohio, Oregon or N. Virginia; the GPU proxy
  is in Ohio. All in the US.
- **Who runs the model:** we do. It's the same open-weights model on
  servers in our own AWS account; AWS supplies the machines and no model
  vendor receives the prompts. AWS states that customers own their content
  and that it doesn't access or use it without their agreement
  ([AWS data privacy FAQ](https://aws.amazon.com/compliance/data-privacy-faq/)).
- **What's kept on AWS:** no prompts or answers. Both hops (gateway → GPU
  proxy → GPU server) are encrypted, the GPU proxy logs only each request's
  time, path, status and duration (kept on the proxy and in the Ohio S3
  bucket), vLLM runs without request logging, and the GPU server's disk is
  deleted with the server. Usage records stay in
  the gateway's database on campus, as today.
- **Who can get in:** people with admin access to the AWS account (NetID
  login) can log in to the servers.

What UW allows in a UW AWS account, from the Public Cloud KB:

- UW sorts data into Public, Internal, Sensitive and Restricted. Public and
  Internal are allowed in a UW AWS account without further review.
  Sensitive and Restricted are not allowed without a Cybersecurity Cloud
  Assessment of the specific use
  ([KB 100124](https://kb.wisc.edu/100124),
  [KB 110948](https://kb.wisc.edu/110948)), in an account requested as
  "high-risk", which gets extra security controls
  ([KB 115304](https://kb.wisc.edu/115304)).
- Security inside the account is the account owner's job, not AWS's or the
  Public Cloud Team's ([KB 115300](https://kb.wisc.edu/115300)).
- UW has a Business Associate Agreement (BAA) with AWS that limits AWS's
  access to and use of data in UW accounts; the KB says it is focused on
  HIPAA data and gives no other terms
  ([KB 115304](https://kb.wisc.edu/115304)). The BAA covers AWS as a
  vendor. It does not make this account, the gateway or BadgerInfer
  approved for HIPAA data.

So bursting public data to AWS fits UW's rules as they stand and needs no
review. Users are told in the usage policy that a request may run on AWS.
Before the gateway ever accepts Sensitive or Restricted data, bursting would
need its own Cybersecurity assessment and a high-risk AWS account, or would
have to be turned off for that data. Not confirmed: whether
`doit-rci-model-gateway` was requested as a high-risk account, and the BAA's
actual terms (ask the Public Cloud Team).

## Before production

1. **Fresh API key for production.** Replace the one used in testing
   ([Rotating the API key](#rotating-the-api-key)). Before updating
   GitLab, run `burst_test.py` from the
   [one-user test](#4-test-with-one-user); no GPU server is needed, because
   the GPU proxy checks the key first. If all 4 answers are `pilot` `200`,
   a key mismatch falls back to the pilot safely. A `401` means users would
   see errors during any future rotation.
2. **Run the wake test on the real gateway** (`--rounds 20`, in the
   [one-user test](#4-test-with-one-user)). It checks the common case:
   AWS asleep, overflow goes back to the pilot with no errors.
3. **Switch the real model over** and remove the test model
   ([Production](#5-production)).
4. **Keep AWS in step with the pilot.** When the pilot's vLLM image,
   arguments or weights change, AWS must change too
   ([Updating to match the pilot](#updating-to-match-the-pilot)). Nothing
   checks this; if they drift, answers differ depending on which server
   responds.
5. **Alerts.** Spend is capped, but nobody is told when bursts happen,
   fail to find a GPU, or hit the monthly cap; the budget email only covers
   the total bill. Until that's built, check `./frontdoor.sh events`
   weekly.
6. **Decide who pays for AWS** ([options](#who-pays-for-aws)).
7. **Decide who runs the AWS side:** quotas, key rotation, image updates,
   failed starts.
8. **Campus network, later.** When the gateway moves to the Research
   Backbone Network, its traffic to the GPU proxy needs ACL entries in
   both directions ([step 1](#1-let-the-gateway-in)).

Limits that production doesn't fix:

- **LiteLLM upgrades can change routing.** `se-litellm` builds from
  `main-stable`; this was checked on 1.113.4 and 1.114.0. Not pinned on
  purpose while it's a pilot: a routing change can't overspend, because the
  cap lives in the GPU proxy.
- **GPUs aren't guaranteed.** This GPU type is scarce: in Dec 2026, half the
  launch attempts found none free anywhere. Each start tries 3 sizes in 3
  regions, on demand then spot. For known busy weeks, reserved capacity is
  the fix ([What was tried](#what-was-tried)).
- **Answers on AWS can be cut off.** The idle shutdown never interrupts a
  request, but three things delete the GPU server even while it's
  answering: its 4-hour limit (shorter when the monthly cap is nearly used
  up), the 2 a.m. shutdown, and AWS reclaiming a spot server. That user
  sees a broken answer and has to retry. Not fixed yet.
- **Built for spikes, and one GPU at most.** Only one GPU server runs at a
  time. It serves 8 requests at once, like the pilot, so AWS can about
  double what this model handles and no more; anything beyond that still
  waits. And if the campus GPUs are full most of the day, the GPU server
  runs most of the day: about $2,450 a month around the clock at $3.36/h.
  For a standing shortage, running several servers (not built) and
  reserved capacity are the things to look at.
- **Larger models need multi-GPU servers**, and an 8-GPU `g7e` needs 192
  vCPUs of GPU quota per region, not the 32 set up for this model.

## Running the AWS side

Everything runs from AWS CloudShell in the burst account, in
`~/BadgerInfer/burst_prototype/aws`. Settings are in `aws/ec2.env`. No
secrets are in this repo: the API key, TLS key and gateway IP live in AWS
(SSM Parameter Store).

### What keeps it from running up a bill

- **Monthly cap:** at most `MAX_GPU_HOURS_MONTH` GPU server hours per
  calendar month (40, about $135–210). Before each launch the GPU proxy
  adds up this month's hours from its event log; once they're used up it
  launches nothing more until the next month, and overflow stays on the
  pilot. The log is copied to S3 every minute, so the count survives
  rebuilding the GPU proxy; a rebuilt proxy launches nothing until it has
  the log back. A server launched near the cap only gets the hours left, so the
  cap is overshot by an hour at most. To change it, edit `aws/ec2.env`, then
  `./setup.sh && ./frontdoor.sh update`.
- Deletes itself after 20 minutes with no requests. A server whose vLLM
  never starts is deleted too, after about 50 minutes.
- Deletes itself 4 hours after boot regardless (`./extend.sh 2` pushes that
  to 2 hours from now); an AWS schedule deletes it 10 minutes later if the
  server hangs.
- Shuts down nightly at 2:00 Central.
- Shutting down deletes the server and its disk. Only one runs at a time.
- The GPU proxy may only launch the `g7e` sizes in `INSTANCE_TYPES`,
  tagged as this project's.
- Budget email at 50% and 100% of `BUDGET_USD` (setup step 2). AWS billing
  data lags by hours, so it's a warning, not a stop.

### One-time setup

What these steps build, and why:

- **The model files and vLLM image inside AWS.** A new GPU server has to
  load 47 GB of model files and a large container image every time it
  starts. Copying them into AWS once (S3 for the files, ECR for the image)
  makes that a 2-minute load inside AWS instead of a download from campus,
  and guarantees AWS runs exactly what the pilot runs.
- **Permission to start GPUs.** New AWS accounts are allowed 0 GPU servers
  until a quota is raised.
- **The GPU proxy and its locks.** The small always-on server the gateway
  calls, plus the firewalls, certificate and API key that keep anyone but
  the gateway out.

1. **Open CloudShell and get the scripts.** CloudShell is a terminal in the
   AWS web console that is already logged in to the account, so no AWS keys
   are needed. Log in to the AWS account, click the `>_` icon, then:
   ```bash
   git clone https://github.com/qualiaMachine/BadgerInfer.git ~/BadgerInfer; cd ~/BadgerInfer/burst_prototype/aws
   ```
   Settings are in `ec2.env`. `REGIONS` lists the regions to use; the GPU
   proxy lives in the first one.
2. **Budget alert, storage and image:**
   ```bash
   ./budget.sh you@wisc.edu && ./storage.sh
   ```
   - `budget.sh` (once per account) emails that address when the month's
     AWS bill passes 50% and 100% of `BUDGET_USD` in `ec2.env` ($100 unless
     changed). It warns; it doesn't stop anything (the monthly GPU-hour cap
     does that).
   - `storage.sh` makes, in every region in `REGIONS`, the S3 bucket that
     will hold the model files and the ECR repository (AWS's container
     image store), and copies the pilot's exact vLLM image into it. This
     first time it reports the model files as `MISSING`; that's the next
     step.
3. **Copy the model files** from the cluster's shared-models storage, so AWS
   serves the same files as the pilot. The copy runs on the cluster, since
   that's where the files are, using short-lived AWS credentials:
   1. In CloudShell, run `./creds.sh`. It prints a few `export`
      lines: credentials that can only upload to the bucket and expire in
      an hour, plus `$BUCKET`, the bucket's name.
   2. In RunAI, start a workspace in the `shared-models` project with image
      `amazon/aws-cli:latest` and the `shared-model-repository-project-3w4iu`
      PVC mounted at `/mnt/shared-models`.
   3. Paste the `export` lines into the workspace's shell, then:
      ```bash
      aws s3 sync /mnt/shared-models/qwen4-35b-a3b-nvfp4 s3://$BUCKET/qwen4-35b-a3b-nvfp4/
      ```
   4. Delete the workspace.
   5. Back in CloudShell, run `./storage.sh` again. It copies the model
      files from the first region's bucket to the others, inside AWS
      (about $1 each).
4. **Raise the GPU quota.** In the AWS console: **Service Quotas > Amazon
   EC2**, then request **Running On-Demand G and VT instances** and **All G
   and VT Spot Instance Requests**, at least 32 each, in every region. The
   quota counts vCPUs; 32 fits the largest size the GPU proxy tries
   (`g7e.8xlarge`). Approval can take a few days.
5. **Create the GPU proxy:**
   ```bash
   cd ~/BadgerInfer/burst_prototype/aws && ./setup.sh && ./frontdoor.sh up && ./frontdoor.sh check
   ```
   `setup.sh` creates:
   - **Permission roles.** The GPU server may only read the model files,
     the image and the API key. The GPU proxy may only launch the GPU sizes
     listed in `ec2.env`, tagged as this project's, and write its event
     log to the bucket. A third role lets an AWS schedule delete a server
     that hangs.
   - **A fixed IP** for the GPU proxy, so the gateway config never changes.
   - **A certificate** for the GPU proxy. The gateway keeps a copy and
     checks it on every connection, so it knows it's talking to our proxy.
   - **Firewalls.** The GPU proxy accepts only the gateway (added in
     [Gateway setup](#gateway-setup) step 1). GPU servers accept only the
     GPU proxy.
   - **An API key**, the password the gateway sends on every request. It's
     stored in AWS (SSM Parameter Store), never in this repo.

   It then checks each region has the model files, image and quota, and
   prints `MISSING` for anything that doesn't. `frontdoor.sh up` starts the
   GPU proxy server and installs its program (about 2 min). `check` asks the
   GPU proxy for its status; `"gpu": null, "ready": false` is the normal
   resting state, meaning no GPU server is running.

After changing `ec2.env` or any script, run
`./setup.sh && ./frontdoor.sh update` to push the change to the GPU proxy.

### Testing

Launch a GPU server and wait until it's ready:

```bash
cd ~/BadgerInfer/burst_prototype/aws && ./frontdoor.sh wake && until ./frontdoor.sh check | grep -q '"ready": true'; do sleep 20; done; echo READY
```

That prints nothing until it's ready (7–10 min), then `READY`. Still silent
after 15 minutes: Ctrl+C and `./frontdoor.sh check`. A launch that found no
GPU shows `"gpu": null` and the reason in `last_launch_result`. Then:

```bash
./frontdoor.sh selftest && ./test.sh && ./test.sh long
```

`selftest` calls through the GPU proxy like the gateway does and should
say `200 ... answered by AWS`. `test.sh` calls vLLM on the GPU server
itself, skipping the GPU proxy, and prints tokens/s, which should be close
to the pilot's (see [measurements](#capacity-and-measurements)).

To stop: `./stop.sh`, or leave it to delete itself after 20 idle minutes.
`./frontdoor.sh down` also removes the GPU proxy; only do that after the
gateway config stops pointing at it, or overflow hangs until it times out.

### Day to day

- `./frontdoor.sh events`: this month's GPU hours against the cap, then
  the last 30 days (`events 7` for 7): wakes and whether they got a GPU,
  zones with none, cold starts, GPU hours and cost, and requests answered
  on AWS or refused (asleep, starting or over the cap).
- `./frontdoor.sh check`: current state, last launch result, and GPU hours
  used and left this month.
- `./frontdoor.sh logs`: the GPU proxy's program log, including each zone
  tried. It's only on the proxy and is lost if the proxy is rebuilt.
- `./logs.sh`: the GPU server's boot log, vLLM log and GPU memory.
- `./status.sh`: what's running and when it gets deleted.

Where the events are kept: one file for all regions, since the one GPU
proxy does every launch and records the region and zone on each line. The
proxy writes it to its own disk and copies it every minute to the Ohio
bucket, and a rebuilt proxy starts by fetching it back. To read the raw
file (one JSON line per event, no prompts or answers):

```bash
aws s3 cp s3://badgerinfer-burst-$(aws sts get-caller-identity --query Account --output text)-us-east-2/frontdoor/events.jsonl - | tail -20
```

The file is small and nothing trims it: about 125 bytes for each request
answered on AWS, 61 for each one sent back to the pilot, and a few hundred
per launch. 100,000 overflow requests is 6–13 MB. The GPU server's own logs
are deleted with the server.

A request with the wrong API key gets a `401` and isn't logged as an event.
If the gateway sends overflow but `events` shows no refusals, check
`BURST_VLLM_API_KEY` in `se-litellm` first.

### Updating to match the pilot

1. Match the pilot's `qwen4-35b-vllm` workload: `VLLM_ARGS` and `VLLM_TAG`
   in `aws/ec2.env`.
2. New image: `./storage.sh` copies it to every region. New weights: give
   them a new folder name, set `WEIGHTS_DIR` to it, run `./storage.sh`,
   upload as in setup step 3, then `./storage.sh` again to copy them to the
   other regions.
3. `./setup.sh && ./frontdoor.sh update`, then `./stop.sh` so the next
   launch uses it.

### Rotating the API key

```bash
cd ~/BadgerInfer/burst_prototype/aws && for r in $(grep '^REGIONS=' ec2.env | cut -d'"' -f2); do aws ssm delete-parameter --region $r --name /badgerinfer-burst/vllm-api-key; done; ./setup.sh && ./frontdoor.sh update
```

That makes a new key in every region and restarts the GPU proxy with it.
A running GPU server keeps the old key until it stops (`./stop.sh`). Then
update `BURST_VLLM_API_KEY` in `se-litellm` and re-run its `deploy:vm` job.
Do both close together: until they match, overflow gets a `401` (whether
the gateway then falls back to the pilot is checked in
[Before production](#before-production), item 1).

### Adding a region

Add it to `REGIONS` in `aws/ec2.env`, request the GPU quotas there (setup
step 4), then:

```bash
cd ~/BadgerInfer/burst_prototype/aws && ./storage.sh && ./setup.sh && ./frontdoor.sh update
```

`storage.sh` makes the new region's bucket and image copy and copies the
model files from the first region (about $1). Launches skip a region until
its weights are there.

## Gateway setup

These steps connect the gateway to the GPU proxy: open the proxy's firewall
to the gateway, give the gateway what it needs to connect securely, then
add the config that sends overflow there. Steps 2–5 are changes to the
`se-litellm` GitLab repo (the gateway's code and config); each merge
rebuilds and redeploys the gateway.

### 1. Let the gateway in

The GPU proxy's firewall rejects everything until it's told the gateway's
address. It needs the gateway's **outbound** IP, the address its requests
come from (`curl -s https://ifconfig.me` on the gateway VM, or
ask the service team). In CloudShell:

```bash
cd ~/BadgerInfer/burst_prototype/aws && ./setup.sh --gateway "x.x.x.x/32"
```

It should print `port 443 open to: x.x.x.x/32`. The IP is stored in AWS,
not in this repo.

When the gateway moves to the Research Backbone Network (not yet, Dec
2026), the RBN's stateless ACLs need both directions from Network Services:
gateway → GPU proxy IP on TCP 443, and GPU proxy IP from TCP source port
443 → gateway.

### 2. Give the gateway the certificate and API key

The gateway needs two things before the GPU proxy will talk to it:

- **The certificate**, so the gateway can confirm it's connected to our GPU
  proxy and not something pretending to be it. It's public, so it's safe in
  the repo.
  1. In CloudShell, `./frontdoor.sh cert` prints it.
  2. Save that output in `se-litellm` as
     `config/burst-frontdoor-cert.pem`.
  3. In the `Dockerfile`, after the line that copies the config, add:
     `COPY config/burst-frontdoor-cert.pem /app/burst-frontdoor-cert.pem`.
     This puts the file inside the gateway container, where the config's
     `ssl_verify` (step 3) reads it.
- **The API key**, the password the GPU proxy requires on every request.
  It's secret, so it never goes in the repo. GitLab stores it, the deploy
  job copies it onto the gateway server, and the config reads it from
  there:
  1. In CloudShell, print it:
     ```bash
     aws ssm get-parameter --region us-east-2 --name /badgerinfer-burst/vllm-api-key --with-decryption --query Parameter.Value --output text
     ```
  2. In GitLab, **Settings > CI/CD > Variables > Add variable**: key
     `BURST_VLLM_API_KEY`, the printed value, **Protected** and **Masked**
     ticked. Masked hides it in job logs.
  3. In `.gitlab-ci.yml`, add `BURST_VLLM_API_KEY=${BURST_VLLM_API_KEY}`
     to the `.env` block in the `deploy:vm` job. The deploy writes that
     `.env` onto the gateway server, and the gateway reads it at start.

### 3. The config

This is the change that actually sends overflow to AWS. The model gets
three entries with the same name, and the gateway tries them in `order`:
the pilot until it has 16 requests running, then AWS, then the pilot again
if AWS can't take it:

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

Before real users depend on it, check that overflow really reaches AWS and
comes back. Do it on a hidden copy of the model so real traffic isn't
touched:

1. In the config, add the same three entries again under
   `model_name: qwen4-35b-a3b-burst-test`, with
   `access_groups: ["burst-test"]` instead of `general` (so ordinary users
   can't see it) and `max_parallel_requests: 1` (so just two requests at
   once are enough to overflow).
2. Give your own team the `burst-test` group, so your key can call it
   (admin keys with `all-proxy-models` already can):
   ```powershell
   python scripts\provision_gateway_keys.py --set-models <your team> --models general burst-test --overwrite --apply
   ```
3. Start a GPU server (see [Testing](#testing)). Within 20 minutes of
   `READY`, before it shuts itself down, run from PowerShell on campus or
   GlobalProtect with your own gateway key:
   ```powershell
   $env:OPENAI_API_KEY = "<your gateway key>"; python burst_prototype\burst_test.py --aws-ip <GPU proxy IP>
   ```

It sends 4 requests at once and labels who answered. Expected, and the
Dec 21 result: 1 `pilot` and 3 `AWS`, all `200`. With `--rounds 20 --every
30` after `./stop.sh`, it shows the wake: all `pilot` at first, `AWS` from
about 8 minutes in (passed locally; not yet run on the real gateway).

Afterwards, remove the test entries and the `burst-test` group from your
team.

### 5. Production

This turns bursting on for everyone who uses `qwen4-35b-a3b`. Add
`order: 1` and `max_parallel_requests: 16` to the existing
`qwen4-35b-a3b` entry, and add entries 2 and 3. Users and their keys need
no changes.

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
  on demand and then spot: dozens of tries in a few minutes. A SageMaker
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
trying every zone; the other 5 found none anywhere. A small L40S came up
within minutes on two different accounts while `g7e` failed on both, so
it's scarcity, not our account. There's no AWS API for on-demand capacity;
launching is the only real test (`./frontdoor.sh wake` costs nothing if
none is free).

Measured on EC2: cold start 7 min (boot 0.5, weights from S3 and image in
parallel 2, vLLM load 4); 135–154 tokens/s for one request, like the pilot;
through the gateway, AWS first token 0.8–1.6 s against the pilot's 0.3 s.

Account notes: the UW organization blocks IAM users (roles only, 1-hour
sessions). CloudShell drops after 20–30 idle minutes and its home folder
is per region. Not every default subnet gives out public IPs, so
`start.sh` always asks for one.

Open: how often a GPU is free at busy times; how often AWS reclaims a spot
server mid-burst; whether reserved capacity is worth it; who pays
([options](#who-pays-for-aws)).

## Files

| File | What it does |
|---|---|
| `burst_test.py` | Overflow test through the gateway; run from your own machine |
| `aws/ec2.env` | Settings: regions, instance types, vLLM image and args, timers, wake rules, monthly cap |
| `aws/budget.sh`, `storage.sh`, `creds.sh` | Budget email; buckets, image and model files in each region; upload credentials |
| `aws/setup.sh` | Roles, firewalls, fixed IP, certificate, API key; checks prerequisites |
| `aws/frontdoor.sh` | GPU proxy: `up`, `update`, `check`, `wake`, `selftest`, `events`, `logs`, `cert`, `down` |
| `aws/frontdoor.py`, `frontdoor_events.py`, `frontdoor_userdata.sh` | Run on the GPU proxy |
| `aws/start.sh`, `userdata.sh` | Launch the GPU server (every zone, size, market) and set it up |
| `aws/stop.sh`, `extend.sh`, `status.sh`, `logs.sh`, `test.sh` | Stop, extend, inspect and test the GPU server |
| `aws/destroy.sh` | Removes everything these scripts made in AWS |

Everything AWS-specific is in `aws/`, so another place to burst to (CHTC,
for example) can get its own folder beside it.
