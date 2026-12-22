# BadgerInfer | Cloud Bursting

BadgerInfer serves models from on-premises GPUs, and during the first
buildout demand is expected to exceed what those GPUs can serve. This
prototype adds capacity from AWS when that happens. The gateway always
tries the on-premises GPUs first. Once they are full, it sends new requests
to a GPU instance in AWS running the same model, weights and vLLM
configuration, so users call the same endpoint and get the same model
either way.

The AWS instance is rented on demand, with no reservation or commitment for
now. It is launched when overflow arrives, is ready about 7 minutes later, and
shuts down after 20 idle minutes. Until it is ready, or when AWS has no GPU
free, requests wait in the on-premises queue as they do today. It costs
$3.36–5.27 per GPU hour while running, plus $15–20 a month for the
always-on GPU proxy and for storing the model files and vLLM image in AWS.
A monthly GPU-hour limit caps the total.

On-demand GPUs are not guaranteed, but using them first shows how much
extra capacity BadgerInfer actually needs. Reserving AWS capacity can be
decided later from that record. Before production, we still need to choose
a billing model for charging the cost back.

**Status (Dec. 21, 2026):** Tested end to end through the BadgerInfer
gateway using `qwen4-35b-a3b`. Not yet enabled for general users.

## Architecture

```
                      ┌──▶ on-premises GPUs ── always tried first
users ──▶ gateway ────┤
         (LiteLLM)    └──▶ GPU proxy ──────────▶ GPU instance
                           AWS, always on        AWS, launched on overflow,
                           about $10/month       $3.36–5.27/hour while running
```

The GPU proxy is a small always-on EC2 instance that launches the GPU
instance and forwards requests to it (its scripts are named `frontdoor`).
Users cannot reach either AWS instance directly.

## Routing and autoscaling

A request passes two per-key rate limits, then the burst threshold. The
rate limits return 429s. The burst threshold refuses nothing: it decides
where a request runs.

### Per-key rate limits

| Limit | When enforced | Over the limit | Purpose |
|---|---|---|---|
| 8 concurrent requests | Always | 429 | Matches the model's 8 concurrent sequences; keeps a single key below the burst threshold |
| 12,500 output tokens/min | Only when all keys' combined output on this model exceeds about 50,000 tokens/min (on premises plus AWS) | 429 until the next one-minute window | Fair sharing when capacity is short, including while AWS is starting, unavailable or over its monthly hours |

Where the 50,000 comes from: the gateway config rates the on-premises
entry at 50,000 output tokens/min and the AWS entry at 25,000 (`tpm`,
Gateway setup, step 3). The limiter adds them (75,000) and starts holding
keys to 12,500 at about two-thirds of the sum, which is about 50,000.

It is one total for the model: every key's output, whether on premises or
AWS produced it. The gateway cannot count the two separately, because it
applies the limit before it chooses where a request runs.

About 50,000 is just under what on premises alone produces at full load
(about 54,000 tokens/min). What that means depends on AWS:

- **AWS asleep, starting or unavailable:** the token limit starts when on
  premises is full. This is the case it exists for.
- **AWS READY:** AWS's output counts toward the same total, so the limit
  starts at the same point although capacity has roughly doubled. A key
  past 12,500 can get 429s while AWS has room.

The second case follows from rating AWS at 25,000, about half of what an
instance can produce. Rating it at 50,000 would move the starting point to
about 66,000: no 429s while AWS has room, but no token limit at all while
AWS is asleep or unavailable, because on premises alone cannot reach
66,000. How often the second case happens has not been measured on the
real gateway.

Either limit can be raised for a key that needs it, such as a batch job
(`docs/rate-limits.md`).

### Burst threshold

On premises takes up to 16 concurrent requests, counted across all keys.
The 17th and any after it go to AWS, or queue on premises until AWS is
ready.

16 is a starting value and has not been tuned against real traffic. The
GPU proxy's event log records each launch and the requests AWS then
served, so the threshold can be adjusted from that record.

### Examples

| Situation | What happens | Rule that applies |
|---|---|---|
| Five users each run 5 requests at once (25 concurrent). AWS is READY | 16 on premises (8 running, 8 queued) and 9 on AWS. No 429s | Burst threshold |
| Same, but AWS is ASLEEP | All 25 run or queue on premises. AWS launches and takes new overflow about 7 minutes later | Burst threshold |
| Same, but AWS has no GPU available, or its monthly hours are used up | All 25 run or queue on premises | Burst threshold |
| One user sends 40 requests at once | 8 run and 32 get a 429. AWS is not involved | Request limit |
| All users' combined output exceeds about 50,000 tokens/min, and one user's own output exceeds 12,500 | That user gets 429s until the next one-minute window. Everyone else is still served | Token limit |

### Request path

```
                      request for qwen4-35b-a3b
                                 │
                                 ▼
               ┌──────────────────────────────────┐
               │ Gateway: per-key rate limits     │
               │ Key at 8 concurrent requests?    │
               │ Or model above about 50,000      ├── yes ──▶ 429
               │ output tokens/min and key above  │
               │ its 12,500?                      │
               └──────────────────────────────────┘
                                 │ no
                                 ▼
               ┌──────────────────────────────────┐
               │ Gateway: burst threshold         │
               │ Fewer than 16 concurrent         │
               │ requests on premises?            │
               └──────────────────────────────────┘
                    │ yes                  │ no
                    ▼                      ▼
        ┌──────────────────┐    ┌──────────────────────────┐
        │ On-premises GPUs │    │ GPU proxy: is an AWS GPU │
        │ answer           │    │ instance READY?          │
        └──────────────────┘    └──────────────────────────┘
                    ▲                │ yes            │ no
                    │                ▼                ▼
                    │   ┌──────────────────┐   ┌─────────────────────┐
                    │   │ AWS GPU instance │   │ Proxy refuses at    │
                    │   │ answers          │   │ once and counts the │
                    │   └──────────────────┘   │ request (A)         │
                    │                          └─────────────────────┘
                    │                                    │
                    └──── gateway sends it on premises ──┘
                          with no limit, where it waits
                          in the queue
```

Whether an AWS GPU instance is READY depends on its state:

```
            (A) 3 refused requests
                within 2 minutes           got a GPU            about 7 min
  ASLEEP ───────────────────────▶ LAUNCHING ─────────▶ STARTING ───────────▶ READY
    ▲  ▲                              │                                        │
    │  └── none available: no ────────┘                                        │
    │      retry for 5 minutes                                                 │
    │                                                                          │
    └───────────── 20 minutes with no requests running or waiting ─────────────┘
```

Each number above and where it is set. `scripts/calibrate_limits.py`
measures a model and derives the first four.

| Number | Value | Set in |
|---|---|---|
| Concurrent requests per key | 8 | `KEY_MAX_PARALLEL` in `scripts/provision_gateway_keys.py` |
| Token share per key | 12,500 tokens/min | `KEY_MODEL_TPM_LIMIT` in the same script |
| Total at which the token limit starts | About 50,000 tokens/min | `tpm` on the model's gateway entries (50,000 and 25,000) |
| Burst threshold | 16 concurrent requests | `max_parallel_requests` on the first gateway entry |
| Refused requests that launch an instance | 3 within 2 minutes | `WAKE_REQUESTS`, `WAKE_WINDOW_S` in `aws/ec2.env` |
| Wait after a failed launch | 5 minutes | `RETRY_LAUNCH_S` in `aws/ec2.env` |
| Idle time before shutdown | 20 minutes | `IDLE_MINUTES` in `aws/ec2.env` |
| GPU instances | Up to 1, 8 concurrent sequences each | `MAX_GPU_INSTANCES`, `SEQS_PER_INSTANCE` in `aws/ec2.env` |
| AWS regions | Ohio, Oregon, N. Virginia | `REGIONS` in `aws/ec2.env` |

The 7 minutes from launch to READY is measured, not set. With more than
one instance allowed, another is launched when every running instance has
8 concurrent requests and 3 more arrive within 2 minutes.

The AWS entry has no concurrency cap. Once an instance is READY,
every request beyond the 16 goes to it, and those beyond its 8 concurrent
sequences wait in its queue.

An instance in use is not shut down. Only a Spot reclaim cuts off a
response in progress on AWS, and the user must retry.

## Performance and availability

Measurements from December 15–21, 2026.

| Metric | On-premises | AWS |
|---|---|---|
| GPU | NVIDIA RTX PRO 6000 Blackwell, 96 GB. A 0.70 share of one | NVIDIA RTX PRO 6000 Blackwell, 96 GB. One whole GPU per instance |
| Single-request generation throughput | About 160 tok/s | 135–154 tok/s |
| Time to first token, through the gateway | ~0.3 s | 0.8–1.6 s |
| Concurrent sequences (a vLLM setting) | 8 | 8 per instance, up to `MAX_GPU_INSTANCES` instances (currently 1) |

The GPU model is the same on both sides. The three `g7e` sizes a launch
tries each carry one of these GPUs and differ only in vCPUs and memory.

GPU availability is best-effort. In the first week of testing, 5 of 10
launch attempts found no `g7e` instance in any zone searched. During that
week the search was widened to three AWS regions, three instance sizes, and
both on-demand and Spot capacity, and quota was approved in all three
regions. Launches on December 21 succeeded within minutes. The sample is
small and all from one week in December, which may itself be a
high-demand period for GPUs (end-of-semester projects, paper deadlines), so
it says little about availability at other times of year.

The GPU proxy logs every overflow request with its date and time, whether
AWS answered it or not. A request AWS could not take is logged with the
reason: instance still starting, no GPU free on AWS, instance asleep, or
monthly limit reached. Each failed launch is logged with the zones tried.
The log is kept in S3 and never trimmed, so it shows how often extra
capacity was needed and how often the current configuration failed to
provide it. Whether to reserve capacity, and how much, should be decided
from that record.

Bursting adds nothing for the first 7–10 minutes of a spike, because of
the cold start.

## AWS costs

| Resource | Estimated cost |
|---|---|
| `g7e.2xlarge` | $3.36/hr |
| `g7e.4xlarge` | $4.00/hr |
| `g7e.8xlarge` | $5.27/hr |
| Each launch | About $1.50 (7 min startup plus 20 min idle before shutdown) |
| GPU proxy, storage and networking | $15–20/mo |

Each launch tries the cheapest size first, and on-demand before Spot: Spot
costs less, but AWS can reclaim it mid-response.

Monthly GPU usage is capped by `MAX_GPU_HOURS_MONTH` in `aws/ec2.env`.
What different limits would cost:

| Monthly GPU hours | Estimated monthly cost |
|---|---|
| 40 (test setting) | $149–231 |
| 100 | $350–550 |
| 730 (one instance running all month) | $2,470–3,870 |

Includes $15–20/month in standing costs. Excludes Spot discounts and minor
charges such as data transfer. These are price examples, not proposed
limits. The right limit is not known yet and should be set from the
overflow demand measured once bursting is on.

Cost controls are idle shutdown, a monthly GPU-hour limit, and AWS Budget
alerts.

Instances carry UW–Madison's approved cost allocation tags
([KB 72454](https://kb.wisc.edu/72454)): `Project`, `Role` and `Name`,
plus `Model` on GPU instances. Instance disks, S3 buckets and ECR
repositories are not yet tagged.

## Cost recovery

Cloud bursting is expected to supplement limited on-premises capacity during
the initial BadgerInfer buildout. A cost recovery model will be needed
before enabling bursting at scale.

The cost could be split among groups in three ways:

| Split by | Considerations |
|---|---|
| Tokens served by AWS | Direct attribution but sensitive to request timing. |
| Total monthly token usage | Simple to administer but charges users regardless of their contribution to peak demand. |
| Token usage during burst periods | Distributes costs among groups consuming capacity during periods of high demand, regardless of where their requests were served. |

Two adjustments can be applied to any of them:

- **Hardware ownership.** On premises, each unit is expected to have first
  priority on its own GPUs and to lend and borrow unused capacity. A unit
  would then be charged only for usage beyond its own share of on-premises
  capacity.
- **Opt-in bursting.** Participating groups fund the additional capacity;
  other groups retain best-effort on-premises access. Requires routing by
  group, which is not implemented.

Outstanding decisions include:

- Allocation of centrally funded GPU capacity.
- Accounting for models with different inference costs.
- Team-level burst eligibility and spending limits.

The usage data is already collected: the gateway logs each team's tokens
per request, and the GPU proxy logs each instance's run time and the
requests it served. What remains is choosing a model and writing the
monthly report that applies it.

## Data handling

Burst deployments run open-weight models within a UW-managed AWS account.
Requests are not forwarded to third-party model API providers.

- Bursting is set per model in the gateway configuration. Only
  `qwen4-35b-a3b` is set to burst; every other model is served on premises
  only. A request to `qwen4-35b-a3b` may be processed on AWS, and the user
  cannot choose per request. An on-premises-only name for the same model
  could be offered alongside it.
- Request processing is limited to US AWS regions.
- Connections between the gateway, GPU proxy, and GPU instances are
  encrypted.
- The GPU proxy records operational metadata (time, path, status and
  duration), not prompt or response content. vLLM request logging is off.
- GPU instance disks are deleted upon termination.

The existing BadgerInfer [usage policy](../docs/usage-policy.md) applies to
burst deployments. The service is for public data only and has not been
approved for sensitive or restricted data, including HIPAA/PHI and FERPA
data. UW's Business Associate Agreement with AWS does not change that.

UW permits Public and Internal data in a UW AWS account without review.
Sensitive and Restricted data require a Cybersecurity Cloud Assessment and
an account requested as high-risk
([KB 100124](https://kb.wisc.edu/100124),
[KB 110948](https://kb.wisc.edu/110948),
[KB 115304](https://kb.wisc.edu/115304)).

## AWS deployment options evaluated

| Approach | Outcome |
|---|---|
| EC2 with custom autoscaling | Selected. Each launch searches every zone in three regions and three instance sizes within seconds, and can use Spot. Also gives control over regional failover and vLLM configuration. |
| SageMaker scale-to-zero | Unable to provision a suitable GPU in seven attempts across two regions and two accounts. Each attempt covers one region, takes 15–20 minutes to fail, and cannot use Spot. A 60-second request limit, 20–30 minute cold starts and the need for AWS credentials on the gateway were additional concerns. |
| Bedrock | Hosted models differ from ours. Custom Model Import does not support the Qwen4 architecture or quantized weights and is limited to 128K context. |
| EC2 Capacity Reservations and Savings Plans | Not used yet. Prices are compared below; whether to reserve is to be decided from the demand measured while running on demand. |
| Reserved Instances | Not available. AWS's price list has no Reserved Instance prices for `g7e` in Ohio. |
| [Capacity Blocks for ML](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-capacity-blocks.html) | Not available. Offered for P-family instances only, not `g7e`. |

### On demand compared with reserving capacity

AWS sells the same GPU instance three ways:

- **[On demand](https://aws.amazon.com/ec2/pricing/on-demand/)** (what
  the prototype uses): no commitment, billed only while an instance runs.
  A GPU is not guaranteed to be available at launch.
- **[On-Demand Capacity Reservation](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-capacity-reservations.html):**
  AWS holds an instance for us in one availability zone. It is billed at
  the on-demand rate for every hour it is held, used or not, and can be
  cancelled at any time.
- **[Savings Plan](https://docs.aws.amazon.com/savingsplans/latest/userguide/what-is-savings-plans.html):**
  a commitment to spend a fixed amount per hour for 1 or 3 years, in
  exchange for a lower hourly rate. It is billed every hour, used or not.
  It is a discount only and does not reserve a GPU. An EC2 Instance
  Savings Plan applies to one instance family in one region (here `g7e`
  in Ohio). A Compute Savings Plan applies to any family in any region,
  at a smaller discount.

A reservation and a Savings Plan can be combined: the plan's discount
covers the reservation
([billing rules](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/capacity-reservations-pricing-billing.html)),
which gives a guaranteed GPU at the Savings Plan price.

Prices for one `g7e.2xlarge` in Ohio, from AWS's public price list of
December 18, 2026:

| Option | Guarantees a GPU | Per hour | All month (730 hours) | Total commitment | Cheaper than on demand above |
|---|---|---|---|---|---|
| On demand (current) | No | $3.36 | $2,455 | None | |
| On-Demand Capacity Reservation | Yes | $3.36 | $2,455 | None | Never: same rate, billed every hour |
| EC2 Instance Savings Plan, 1 year | Only with a reservation | $2.12 | $1,547 | $18,561 | 460 GPU hours a month |
| EC2 Instance Savings Plan, 3 years | Only with a reservation | $1.45 | $1,061 | $38,182 | 315 GPU hours a month |
| Compute Savings Plan, 1 year | Only with a reservation | $2.65 | $1,933 | $23,201 | 575 GPU hours a month |
| Compute Savings Plan, 3 years | Only with a reservation | $1.96 | $1,432 | $51,546 | 426 GPU hours a month |

- The test setting is 40 GPU hours a month.
- The `g7e.4xlarge` and `g7e.8xlarge` cost 19% and 57% more than the
  `g7e.2xlarge` under every option.
- Savings Plan prices are with no upfront payment. Paying the whole term
  upfront lowers them by a further 7–13%.
- An instance paid for all month would be left running, which also
  removes the 7-minute cold start.
- A launch searches three regions. A reservation covers one zone and an
  EC2 Instance Savings Plan one region, so either would tie bursting to
  Ohio.
- Whether this UW account can buy a Savings Plan has not been checked.

### Direct access to cloud-hosted models

Not part of this prototype. AWS credits could also fund models the
on-premises cluster does not host, offered through the gateway under their
own names: either Bedrock's hosted models or models we serve on EC2.

- Bedrock is billed per token with no GPU provisioning, so cost follows
  usage directly and LiteLLM can cap spend per team.
- Self-hosted models on EC2 would reuse this prototype's provisioning, but
  an instance serving one model has no on-premises queue to fall back to.
- Model selection, cost recovery and data handling would each need their
  own decision. Bedrock in particular is a different data path from
  running open weights on our own instances.

## Production readiness

- [x] Replicate on-premises model weights and vLLM configuration in AWS.
- [x] Automate GPU provisioning and termination.
- [x] Implement overflow routing through LiteLLM.
- [x] Validate AWS inference through the BadgerInfer gateway.
- [x] Implement GPU-hour accounting and spending controls.
- [x] Let responses in progress finish before an instance shuts down
      (Spot reclaims excepted).
- [x] Support more than one GPU instance (`MAX_GPU_INSTANCES`, set to 1).
- [ ] Test with two real GPU instances.
- [ ] Apply the limit of 8 concurrent requests to existing keys.
- [ ] Validate cold-start fallback, the rate limit with one heavy key, and
      credential rotation on the production gateway.
- [ ] Enable overflow routing for production `qwen4-35b-a3b` traffic.
- [ ] Detect drift between the on-premises and AWS model configuration.
- [ ] Implement operational alerts.
- [ ] Choose a billing model and write the monthly report that applies it.
- [ ] Add group-level burst controls.
- [ ] Automate model updates, so a new generalist model is rolled out to
      the on-premises deployment, the AWS copy and the gateway
      configuration together.
- [ ] Establish operational responsibilities.

Steps for the unchecked validation and routing items are under
"Going to production".

## Running the AWS side

Everything runs from AWS CloudShell in the burst account, in
`~/BadgerInfer/burst_prototype/aws`. Settings are in `aws/ec2.env`. No
secrets are in this repo: the API key, TLS key and gateway IP live in AWS
(SSM Parameter Store).

### What keeps it from running up a bill

- **Monthly cap:** at most `MAX_GPU_HOURS_MONTH` GPU instance hours per
  calendar month (40). The GPU proxy adds up this month's hours from its
  event log; once they're used up it launches nothing more and sends
  nothing more to AWS until the next month, and overflow stays on
  premises. An instance running at that point finishes the requests it has and
  shuts down idle, so the cap is overshot by those requests plus 20
  minutes. The log is copied to S3 every minute, so the count survives
  rebuilding the GPU proxy; a rebuilt proxy launches nothing until it has
  the log back. To change the cap, edit `aws/ec2.env`, then
  `./setup.sh && ./frontdoor.sh update`.
- A GPU instance deletes itself, disk included, after 20 minutes with no
  requests. One whose vLLM never starts is deleted too, after about 50
  minutes.
- If an instance hangs and can't shut itself down, an AWS schedule deletes it
  within `DEADMAN_MINUTES` (60). The GPU proxy pushes that time out while
  the instance is healthy and getting requests, so one in use is not deleted.
- At most `MAX_GPU_INSTANCES` instances run at a time (1 unless changed).
- The GPU proxy may only launch the `g7e` sizes in `INSTANCE_TYPES`,
  tagged as this project's.
- Budget email at 50% and 100% of `BUDGET_USD` (setup step 2). AWS billing
  data lags by hours, so it's a warning, not a stop.

### One-time setup

What these steps build, and why:

- **The model files and vLLM image inside AWS.** A new GPU instance has to
  load 47 GB of model files and a large container image every time it
  starts. Copying them into AWS once (S3 for the files, ECR for the image)
  makes that a 2-minute load inside AWS instead of a download from campus,
  and guarantees AWS runs exactly what runs on premises.
- **Permission to start GPUs.** New AWS accounts are allowed 0 GPU instances
  until a quota is raised.
- **The GPU proxy and its locks.** The small always-on instance the gateway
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
     image store), and copies the exact on-premises vLLM image into it. This
     first time it reports the model files as `MISSING`; that's the next
     step.
3. **Copy the model files** from the cluster's shared-models storage, so AWS
   serves the same files as on premises. The copy runs on the cluster, since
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
   - **Permission roles.** The GPU instance may only read the model files,
     the image and the API key. The GPU proxy may only launch the GPU sizes
     listed in `ec2.env`, tagged as this project's, and write its event
     log to the bucket. A third role lets an AWS schedule delete an instance
     that hangs.
   - **A fixed IP** for the GPU proxy, so the gateway config never changes.
   - **A certificate** for the GPU proxy. The gateway keeps a copy and
     checks it on every connection, so it knows it's talking to our proxy.
   - **Firewalls.** The GPU proxy accepts only the gateway (added in
     "Gateway setup" step 1). GPU instances accept only the
     GPU proxy.
   - **An API key**, the password the gateway sends on every request. It's
     stored in AWS (SSM Parameter Store), never in this repo.

   It then checks each region has the model files, image and quota, and
   prints `MISSING` for anything that doesn't. `frontdoor.sh up` starts the
   GPU proxy instance and installs its program (about 2 min). `check` asks the
   GPU proxy for its status; `"gpus": [], "ready": false` is the normal
   resting state, meaning no GPU instance is running.

After changing `ec2.env` or any script, run
`./setup.sh && ./frontdoor.sh update` to push the change to the GPU proxy.

### Testing

Launch a GPU instance and wait until it's ready:

```bash
cd ~/BadgerInfer/burst_prototype/aws && ./frontdoor.sh wake && until ./frontdoor.sh check | grep -q '"ready": true'; do sleep 20; done; echo READY
```

That prints nothing until it's ready (7–10 min), then `READY`. Still silent
after 15 minutes: Ctrl+C and `./frontdoor.sh check`. A launch that found no
GPU shows `"gpus": []` and the reason in `last_launch_result`. Then:

```bash
./frontdoor.sh selftest && ./test.sh && ./test.sh long
```

`selftest` calls through the GPU proxy like the gateway does and should
say `200 ... answered by AWS`. `test.sh` calls vLLM on the GPU instance
itself, skipping the GPU proxy, and prints tokens/s, which should be close
to the on-premises figure.

To stop: `./stop.sh`, or leave it to delete itself after 20 idle minutes.
`./frontdoor.sh down` also removes the GPU proxy; only do that after the
gateway config stops pointing at it, or overflow hangs until it times out.

### Day to day

- `./frontdoor.sh events`: this month's GPU hours against the cap, then
  the last 30 days (`events 7` for 7): wakes and whether they got a GPU,
  zones with none, cold starts, GPU hours and cost, and overflow requests
  per day: answered on AWS, or refused and why (starting, no GPU free,
  asleep or over the cap).
- `./frontdoor.sh check`: current state, last launch result, and GPU hours
  used and left this month.
- `./frontdoor.sh logs`: the GPU proxy's program log, including each zone
  tried. It's only on the proxy and is lost if the proxy is rebuilt.
- `./logs.sh`: the GPU instance's boot log, vLLM log and GPU memory.
- `./status.sh`: what's running, and when AWS would delete each instance if it hung.

Where the events are kept: one file for all regions, since the one GPU
proxy does every launch and records the region and zone on each line. The
proxy writes it to its own disk and copies it every minute to the Ohio
bucket, and a rebuilt proxy starts by fetching it back. To read the raw
file (one JSON line per event, no prompts or answers):

```bash
aws s3 cp s3://badgerinfer-burst-$(aws sts get-caller-identity --query Account --output text)-us-east-2/frontdoor/events.jsonl - | tail -20
```

The file is small and nothing trims it: about 160 bytes for each request
answered on AWS, 61 for each one sent back on premises, and a few hundred
per launch. 100,000 overflow requests is 6–13 MB. The GPU instance's own logs
are deleted with the instance.

A request with the wrong API key gets a `401` and isn't logged as an event.
If the gateway sends overflow but `events` shows no refusals, check
`BURST_VLLM_API_KEY` in `se-litellm` first.

### Updating AWS to match on premises

1. Match the on-premises `qwen4-35b-vllm` workload: `VLLM_ARGS` and `VLLM_TAG`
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
A running GPU instance keeps the old key until it stops (`./stop.sh`). Then
update `BURST_VLLM_API_KEY` in `se-litellm` and re-run its `deploy:vm` job.
Do both close together: until they match, overflow gets a `401` (whether
the gateway then falls back on premises is checked in
"Going to production", item 1).

### Adding a region

Add it to `REGIONS` in `aws/ec2.env`, request the GPU quotas there (setup
step 4), then:

```bash
cd ~/BadgerInfer/burst_prototype/aws && ./storage.sh && ./setup.sh && ./frontdoor.sh update
```

`storage.sh` makes the new region's bucket and image copy and copies the
model files from the first region (about $1). Launches skip a region until
its weights are there.

### More than one GPU instance

Set `MAX_GPU_INSTANCES` in `aws/ec2.env` (1 until changed), then
`./setup.sh && ./frontdoor.sh update`. `setup.sh` reports whether the GPU
quota covers that many of the largest size.

- Requests go to the oldest instance that has a free slot (8 each), so newer
  instances empty out and shut themselves down when load drops.
- When every instance is full, requests are still forwarded, to the least
  busy one, and 3 of them within 2 minutes launch another instance. Nothing
  is launched while an earlier one is still starting.
- Each instance has its own idle shutdown and AWS schedule. The
  monthly cap counts the hours of all of them together.
- `./frontdoor.sh wake` launches one more by hand, up to the maximum.
  `./stop.sh` stops all of them. `./logs.sh` and `./test.sh` act on the
  first one found; to pick one, put its ID in front:
  `BURST_INSTANCE=i-0abc ./logs.sh` (`./status.sh` lists the IDs).

Tested against simulated GPU instances only, not yet with two real ones.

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

This config sends overflow to AWS. The model gets three entries with the
same name, and the gateway tries them in `order`:
on premises until it has 16 concurrent requests, then AWS, then on premises
again if AWS can't take it:

```yaml
  - model_name: qwen4-35b-a3b        # 1. on premises, as now, capped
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
  - model_name: qwen4-35b-a3b        # 3. on premises again, uncapped
    litellm_params:
      model: <same as entry 1>
      api_base: <same as entry 1>
      api_key: <same as entry 1>
      order: 3
```

Each entry also gets `model_info: access_groups: ["general"]` like the
other models.

For another model, `python scripts/calibrate_limits.py --model <name>
--burst` measures it and prints these entries with its numbers
(`docs/rate-limits.md`).

Why these numbers:

- **`max_parallel_requests: 16`:** the on-premises model runs 8 requests at once; 16
  lets 8 more queue briefly before AWS takes the rest. It counts per
  gateway worker, and `se-litellm` runs one.
- **`tpm`:** 50,000 on entry 1 is the on-premises model's measured output
  at full load (about 54,000 tokens/min), rounded down. 25,000 on the AWS
  entry is explained under "Per-key rate limits".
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
3. Start a GPU instance (see "Testing"). Within 20 minutes of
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
`qwen4-35b-a3b` entry, and add entries 2 and 3. Users don't need new
keys.

To turn bursting off, delete entry 2. Don't take the GPU proxy down while
the config points at it: requests would hang until they time out.

To see what stayed on premises versus AWS, use the gateway's spend logs:
`api_base` is the GPU proxy's IP when AWS answered.

## Going to production

1. **Fresh API key for production.** Replace the one used in testing
   ("Rotating the API key"). Before updating
   GitLab, run `burst_test.py` from the
   one-user test (Gateway setup, step 4); no GPU instance is needed, because
   the GPU proxy checks the key first. If all 4 answers are `pilot` `200`,
   a key mismatch falls back on premises safely. A `401` means users would
   see errors during any future rotation.
2. **Run the wake test on the real gateway** (`--rounds 20`, in the
   one-user test). It checks the common case:
   AWS asleep, overflow goes back on premises with no errors.
3. **Give existing keys the limit of 8 concurrent requests**, so one key
   can't start a burst by itself:
   `python scripts/provision_gateway_keys.py --set-limits '!capacity-benchmark' --apply`
   (leave off `--apply` to see the changes first).
4. **Switch the real model over** and remove the test model
   (Gateway setup, step 5).
5. **Keep AWS in step with on premises.** When the on-premises vLLM image,
   arguments or weights change, AWS must change too
   ("Updating AWS to match on premises"). Nothing
   checks this; if they drift, answers differ depending on which one
   responds.
6. **Alerts.** Spend is capped, but nobody is told when bursts happen,
   fail to find a GPU, or hit the monthly cap; the budget email only covers
   the total bill. Until that's built, check `./frontdoor.sh events`
   weekly.
7. **Campus network, later.** When the gateway moves to the Research
   Backbone Network, its traffic to the GPU proxy needs ACL entries in
   both directions (Gateway setup, step 1).

## Operational notes

- **LiteLLM upgrades can change routing.** `se-litellm` builds from
  `main-stable`; this was checked on 1.113.4 and 1.114.0. Not pinned on
  purpose while this is a prototype: a routing change can't overspend,
  because the cap lives in the GPU proxy.
- **Larger models need multi-GPU instances**, and an 8-GPU `g7e` needs 192
  vCPUs of GPU quota per region, not the 32 set up for this model.
- **AWS account.** The UW organization blocks IAM users (roles only, 1-hour
  sessions). CloudShell drops after 20–30 idle minutes and its home folder
  is per region. Not every default subnet gives out public IPs, so
  `start.sh` always asks for one.
- **Checking for free GPUs.** There's no AWS API for on-demand capacity;
  launching is the only real test. `./frontdoor.sh wake` costs nothing if
  none is free.

## Repository structure

```
burst_prototype/
├── README.md
├── burst_test.py        overflow test through the gateway
└── aws/
    ├── ec2.env          settings
    ├── budget.sh, storage.sh, creds.sh, setup.sh    one-time setup
    ├── frontdoor.sh, frontdoor.py, ...              GPU proxy
    ├── start.sh, stop.sh, status.sh, logs.sh, ...   GPU instance
    └── destroy.sh       removes everything from AWS
```

AWS-specific code is in `aws/` so other burst targets can be added beside
it.
