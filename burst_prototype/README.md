# BadgerInfer | Cloud Bursting

This prototype extends BadgerInfer's on-premises inference capacity to AWS.
During periods of high demand, the gateway routes overflow requests to EC2
instances running the same model weights and vLLM configuration.

AWS instances are provisioned as needed and terminated when idle, without
requiring users to change models or API endpoints.

**Status (Dec. 22, 2026):** Tested through the BadgerInfer gateway using
`qwen4-35b-a3b`, including cold-start fallback and API key rotation. Not
yet enabled for general users; planned for early January 2027.

## Architecture

```
                      ┌──▶ On-premises vLLM
Users ──▶ LiteLLM ────┤
                      └──▶ GPU proxy ──▶ AWS vLLM instance(s)
```

LiteLLM prioritizes on-premises deployments. Once a concurrency threshold
is reached, additional requests are routed to AWS.

The GPU proxy ([`aws/frontdoor.py`](aws/frontdoor.py)) is a lightweight
always-on EC2 instance that handles GPU provisioning, request forwarding
and usage accounting. Each GPU instance runs the same model weights, vLLM
version and arguments as its on-premises counterpart.

AWS instances accept requests only from the gateway. In this prototype
they serve overflow for `qwen4-35b-a3b`; serving a model from AWS alone is
a separate option, noted under "AWS deployment options".

## Routing and autoscaling

Current configuration for `qwen4-35b-a3b`:

| Parameter | Value |
|---|---|
| On-premises concurrency | 8 active sequences |
| Overflow threshold | 16 concurrent on-premises requests |
| Scale-up trigger | 3 overflow requests within 2 minutes |
| Retry interval after failed provisioning | 5 minutes |
| Idle shutdown | 20 minutes |
| Maximum AWS instances | 2 |

While AWS instances are provisioning (about 7 minutes) or unavailable,
overflow requests return to the on-premises queue. A second instance
launches when the first is full (8 requests in progress) and 3 more
overflow requests arrive within 2 minutes. Requests fill the older
instance first, so the newer one goes idle and terminates as demand
decreases.
An instance serving requests is not shut down; only a Spot reclaim
interrupts a response in progress.

The overflow threshold is a starting value and has not been tuned against
real traffic.

## Rate limits

LiteLLM enforces two limits per API key before it routes a request. A
request over either limit receives a 429.

| Limit | Enforcement |
|---|---|
| 8 concurrent requests | Always |
| 12,500 output tokens/min (about 208 tokens/s) | When combined output across all users exceeds approximately 75,000 tokens/min (1,250 tokens/s) |

The concurrency limit prevents a single API key from triggering a burst on
its own. A single request generates about 160 tokens/s, so a key reaches
the token limit only by running requests in parallel. Either limit can be
raised for an individual key, such as one running batch jobs.

For the token limit, LiteLLM keeps one count per model name: the output
tokens per minute of all keys together, wherever the requests were served.
On-premises and AWS output for `qwen4-35b-a3b` go into the same count,
because both are behind the same model name.

Each gateway entry for the model carries a `tpm`, the output it can
produce at full load: 50,000 for on premises, just under the 54,000
tokens/min measured there, and 100,000 for AWS, which is two instances of
the same capacity. LiteLLM adds them up (150,000) and uses the total in
two ways:

- Past about half of the total, 75,000 tokens/min, it holds each key to
  12,500. Below that no key is token-limited.
- At the total, every key receives 429s until output drops.

Neither point changes with the number of users or with whether AWS is
running. On premises alone produces at most about 54,000, so as
configured the per-key token limit applies only once AWS is serving.
While AWS is asleep or unavailable, a key is held back only by the limit
of 8 concurrent requests. Lowering `saturation_threshold` in the gateway
configuration starts the token limit earlier ("Outstanding work").

See [`docs/rate-limits.md`](../docs/rate-limits.md) and [`scripts/calibrate_limits.py`](../scripts/calibrate_limits.py) for
configuration and calibration.

## Performance and availability

Measurements for `qwen4-35b-a3b` collected December 15–22, 2026.

| Metric | On-premises | AWS |
|---|---|---|
| GPU | RTX PRO 6000 (70% allocation) | RTX PRO 6000 |
| Single-request generation speed | ~160 tok/s | 135–154 tok/s |
| Time to first token | ~0.3 s | 0.4–1.6 s |
| Concurrent sequences | 8 | 8 per instance, up to 2 instances |
| AWS provisioning and model loading | — | ~7 min |

A cold start through the gateway on December 22 took 9.6 minutes from the
first overflow request to AWS serving. Every request in that time was
answered on premises, with no errors.

| Stage | Time |
|---|---|
| Finding a GPU | 2.5 min |
| Instance boot | 0.5 min |
| Downloading the model files (44 GiB) and container image | 2 min |
| vLLM startup | 3.7 min, about 2.8 of it kernel compilation and tuning after the weights load |
| Proxy detects the instance is ready | 0.5 min |

GPU availability is the primary uncertainty. Five of ten provisioning
attempts succeeded during the first week of testing. The prototype now
searches three instance sizes and every availability zone across Ohio,
Oregon and N. Virginia, using both on-demand and Spot capacity, and every
launch on December 21 and 22 succeeded. Both launches on December 22 found
only a `g7e.4xlarge`, outside Ohio, after 2–4 minutes of searching. The
sample is small.

The GPU proxy records each provisioning attempt, each instance's run time,
and every overflow request with its date and time: served by AWS, or
returned on premises and why (instance still starting, no GPU available,
instance asleep, or monthly limit reached). These data will show how often
additional capacity was needed and not provided, and whether dedicated AWS
capacity is warranted.

## AWS deployment options

The primary requirement is to serve identical model weights and inference
configurations on premises and in AWS.

| Approach | Findings |
|---|---|
| EC2 with custom autoscaling | Selected. Supports regional failover, Spot instances and full control over vLLM. |
| SageMaker scale-to-zero | Unable to provision a suitable GPU in seven attempts. Longer cold starts, request duration limits and gateway authentication were additional concerns. |
| Bedrock Custom Model Import | Does not support the required architecture, quantization or context length. |

Not part of this prototype: AWS credits could also fund models the
on-premises cluster does not host, offered under their own names through
Bedrock or EC2. Model selection, cost recovery and data handling would
each need their own decision.

## On-demand costs

The prototype provisions single-GPU `g7e` instances, starting with the
least expensive available size and trying on-demand before Spot.

| Instance | GPU | Hourly cost |
|---|---|---|
| `g7e.2xlarge` | 1 × RTX PRO 6000 | $3.36 |
| `g7e.4xlarge` | 1 × RTX PRO 6000 | $4.00 |
| `g7e.8xlarge` | 1 × RTX PRO 6000 | $5.27 |

Standing infrastructure costs are approximately $15–20/month, including
the proxy, storage and networking.

| Monthly GPU hours | Estimated monthly cost |
|---|---|
| 40 (initial test setting) | $149–231 |
| 100 | $351–547 |
| 400 | $1,359–2,128 |
| 730 (one continuously running instance) | $2,468–3,867 |

GPU hours include provisioning and idle time, about $1.50 per launch.
Estimates exclude Spot discounts and data transfer charges. The right
monthly limit is not yet known and should be set from measured overflow
demand.

## Capacity reservations and Savings Plans

On-demand provisioning allows us to measure burst demand without
committing to additional GPU capacity. If demand is sustained or
availability becomes a recurring issue, AWS offers several alternatives:

- [Capacity Reservations](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-capacity-reservations.html)
  guarantee instance availability in a specified availability zone.
- EC2 Instance [Savings Plans](https://docs.aws.amazon.com/savingsplans/latest/userguide/what-is-savings-plans.html)
  offer discounted rates in exchange for a one- or three-year spending
  commitment to an instance family within a region.
- Compute Savings Plans offer smaller discounts but allow usage across
  instance families, regions and eligible compute services.

Savings Plans can be combined with Capacity Reservations to obtain both
discounted pricing and guaranteed capacity.

Estimated costs for one `g7e.2xlarge` in Ohio, from AWS's public price
list of December 18, 2026:

| Purchasing option | Hourly | Monthly (730 hrs) | Total commitment | Break-even utilization* |
|---|---|---|---|---|
| On-demand | $3.36 | $2,455 | None | — |
| Capacity Reservation | $3.36 | $2,455 | None** | 100% |
| EC2 Instance SP (1 yr) | $2.12 | $1,547 | $18,561 | 63% |
| EC2 Instance SP (3 yr) | $1.45 | $1,061 | $38,182 | 43% |
| Compute SP (1 yr) | $2.65 | $1,933 | $23,201 | 79% |
| Compute SP (3 yr) | $1.96 | $1,432 | $51,546 | 58% |

\* Utilization at which the monthly commitment costs the same as
equivalent on-demand usage, assuming no other workloads consume the
commitment. The 40-hour test setting is about 5%.

\** On-Demand Capacity Reservations can be cancelled at any time but are
billed for reserved capacity while active.

Savings Plan estimates assume no upfront payment; paying the term upfront
lowers them by a further 7–13%. Reserved Instances and
[Capacity Blocks for ML](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-capacity-blocks.html)
are not available for `g7e`. UW account eligibility for Savings Plans has
not yet been confirmed.

## Spending controls

| Control | Behavior | Setting in [`aws/ec2.env`](aws/ec2.env) |
|---|---|---|
| Monthly GPU-hour limit | Counted across all instances. At the limit the proxy launches nothing and sends nothing more to AWS until the next month; overflow stays on premises. | `MAX_GPU_HOURS_MONTH` (40) |
| Instance limit | Caps the number of GPU instances running at once. | `MAX_GPU_INSTANCES` (2) |
| Idle shutdown | An instance deletes itself, disk included, after 20 minutes with no requests. One whose vLLM never starts is deleted after about 50 minutes. | `IDLE_MINUTES` (20) |
| Backstop deletion | If an instance hangs and cannot shut itself down, an AWS schedule deletes it within 60 minutes. The proxy pushes that time out while the instance is healthy and serving requests. | `DEADMAN_MINUTES` (60) |
| Launch permissions | The proxy's role can launch only the listed `g7e` sizes, tagged as this project's. | `INSTANCE_TYPES` |
| AWS Budget email | Sent at 50% and 100% of the monthly budget. AWS billing data lags by hours, so it is a warning, not a stop. | `BUDGET_USD` (100) |

An instance running when the monthly limit is reached finishes the
requests it has and then shuts down idle, so the limit can be exceeded by
those requests plus 20 minutes.

## Cost recovery

Cloud bursting will require a mechanism for charging AWS costs back to
participating units or research groups.

| Billing approach | Status | Considerations |
|---|---|---|
| AWS-served tokens | Ruled out | Charges whichever group's requests happened to be routed to AWS, not the groups that filled on-premises capacity. |
| Total token usage | Under consideration | Simple to administer, but charges groups for usage during periods when on-premises capacity was sufficient. |
| Token usage during burst periods | Under consideration | Distributes costs among the groups using the service while additional capacity is provisioned, wherever their requests were served. Gives groups a reason to move work to off-peak hours, which helps or not depending on how those hours are meant to be used (for example, for fine-tuning). |

Hardware ownership must be factored into whichever approach is chosen.
Units are expected to have first priority on their own GPUs and to lend
and borrow unused capacity, so a unit contributing more GPU nodes receives
a larger on-premises allowance before incurring burst charges.

Bursting could also be offered on an opt-in basis, allowing groups to fund
additional capacity while others retain best-effort on-premises access.
This requires routing by group, which is not implemented.

The gateway and GPU proxy already collect the usage data needed for
billing. Remaining decisions include allocation of centrally funded
capacity, group-level spending limits and accounting for differences in
model serving costs.

## Data handling

Models are self-hosted within a UW-managed AWS account rather than
accessed through external model providers.

- Bursting is enabled per model. Users cannot select the serving location
  within a burst-enabled endpoint.
- Request processing remains within US AWS regions.
- Network connections are encrypted, and access to AWS deployments is
  restricted to the gateway.
- Operational logs exclude prompt and response content.
- GPU instance disks are deleted upon termination.

BadgerInfer's existing [usage policy](../docs/usage-policy.md) applies to
AWS deployments. The service is for public data only and has not been
approved for sensitive or restricted data, including HIPAA/PHI and FERPA
data; UW's Business Associate Agreement with AWS does not change that.
Supporting such data would require a Cybersecurity Cloud Assessment and an
account requested as high-risk
([KB 100124](https://kb.wisc.edu/100124),
[KB 110948](https://kb.wisc.edu/110948),
[KB 115304](https://kb.wisc.edu/115304)).

## Outstanding work

Before enabling bursting:

- **Concurrency limit on existing keys.** Keys issued before the limit of
  8 concurrent requests was added do not have it. Until the key script is
  rerun, one such key can exceed the overflow threshold and launch an AWS
  instance alone.
- **Two GPU instances.** Two are allowed, but launching a second and
  balancing requests across them has run only against simulated instances.
  A run with two real ones is the first remaining step under "Going to
  production".
- **Where the per-key token limit starts.** LiteLLM begins holding keys to
  their 12,500 tokens/min when the model's combined output passes a
  fraction of its configured capacity: `saturation_threshold`, 0.5 on the
  gateway.
  - Today the capacity is 50,000 (on premises only), so the limit starts
    at about 25,000 tokens/min.
  - With the AWS entry added the capacity is 150,000, so the limit starts
    at about 75,000. On premises alone cannot produce that, so no key is
    token-limited while AWS is asleep, has no GPU available or is out of
    monthly hours.

  The choice, to make when the model is switched over: leave it, so that
  heavy use starts a burst and draws no 429s, or lower
  `saturation_threshold` so the limit also works without AWS. 0.17 starts
  it at 25,000 as today; 0.33 starts it at 50,000, when on premises is
  full. The setting applies to every model on the gateway that has a
  `tpm`.
- **Operational alerts.** The only notification today is AWS's budget
  email at 50% and 100% of the monthly budget. Nothing reports when a
  burst starts, when no GPU can be found, or when the monthly GPU-hour
  limit is reached; the proxy's event log has to be read by hand.
- **Cost recovery.** A billing approach has to be chosen ("Cost recovery")
  and a monthly report built from the usage data. Neither exists.

Right after enabling bursting:

- **Rate limiting while AWS is serving.** The token limit is live on
  premises, but its behaviour with AWS running is untested, and it can
  only be tested on the production model name, where keys have their token
  shares. It does not block enabling: the worst case is the 429s heavy
  keys already receive today.

Further development:

- **Overflow threshold.** 16 was set as twice the model's 8 concurrent
  sequences, not measured. A lower value bursts sooner and costs more; a
  higher one leaves users longer in the on-premises queue. The event log's
  record of overflow requests is the input for tuning it.
- **Group-level burst eligibility and spending limits.** Bursting is on or
  off per model, for every key, and the monthly GPU-hour limit is one
  total. Opt-in bursting and per-group limits both need routing by group
  in the gateway, which is not built.
- **Cold start.** Two stages look reducible. The search for a GPU tries
  one zone at a time and took 2–4 minutes when the smallest size was
  unavailable. vLLM spends about 2.8 minutes compiling and tuning kernels
  at every start; whether that can be cached has not been investigated.
- **Model synchronization.** When the on-premises image, vLLM arguments or
  weights change, the AWS copy is updated by hand ("Updating AWS to match
  on premises"), and nothing checks that the two match. If they drift,
  responses differ depending on where a request is served. Adding bursting
  for another model repeats the storage, calibration and gateway steps by
  hand. Both should be automated, starting with the general-purpose model,
  which changes most often and will burst most.

## Deployment and operations

The remaining sections cover infrastructure setup, gateway configuration,
testing, monitoring and maintenance. Steps for the tests and key changes
listed above are under "Going to production".

The prototype is operated by its developer (endemann@wisc.edu): watching
spend and the event log, updating the AWS copy when the on-premises model
changes, rotating the key, and responding when bursting fails.

Where each value is set ([`scripts/calibrate_limits.py`](../scripts/calibrate_limits.py) measures a model
and derives the first four):

| Value | Set in |
|---|---|
| 8 concurrent requests per key | `KEY_MAX_PARALLEL` in [`scripts/provision_gateway_keys.py`](../scripts/provision_gateway_keys.py) |
| 12,500 tokens/min per key | `KEY_MODEL_TPM_LIMIT` in the same script |
| About 75,000 tokens/min, where the token limit starts | `tpm` on the model's gateway entries (50,000 and 100,000) and `saturation_threshold` in the gateway configuration |
| Overflow threshold, 16 | `max_parallel_requests` on the first gateway entry |
| Scale-up trigger, 3 within 2 minutes | `WAKE_REQUESTS`, `WAKE_WINDOW_S` in [`aws/ec2.env`](aws/ec2.env) |
| Retry interval, 5 minutes | `RETRY_LAUNCH_S` in [`aws/ec2.env`](aws/ec2.env) |
| Idle shutdown, 20 minutes | `IDLE_MINUTES` in [`aws/ec2.env`](aws/ec2.env) |
| Maximum AWS instances, 8 sequences each | `MAX_GPU_INSTANCES`, `SEQS_PER_INSTANCE` in [`aws/ec2.env`](aws/ec2.env) |
| AWS regions | `REGIONS` in [`aws/ec2.env`](aws/ec2.env) |

## Running the AWS side

Everything runs from AWS CloudShell in the burst account, in
`~/BadgerInfer/burst_prototype/aws`. Settings are in `aws/ec2.env`. No
secrets are in this repo: the API key, TLS key and gateway IP live in
[SSM Parameter Store](https://docs.aws.amazon.com/systems-manager/latest/userguide/systems-manager-parameter-store.html),
AWS's built-in store for configuration values and secrets. The keys are
stored encrypted, and the instances read them through their IAM roles.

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
     stored in SSM Parameter Store, never in this repo.

   It then checks each region has the model files, image and quota, and
   prints `MISSING` for anything that doesn't. `frontdoor.sh up` starts the
   GPU proxy instance and installs its program (about 2 min). `check` asks the
   GPU proxy for its status; `"gpus": [], "ready": false` is the normal
   resting state, meaning no GPU instance is running.

After changing `ec2.env` or any script, run
`./setup.sh && ./frontdoor.sh update` to push the change to the GPU proxy.

### Testing

Launch a GPU instance and follow it until it's ready:

```bash
cd ~/BadgerInfer/burst_prototype/aws && ./frontdoor.sh wake && ./frontdoor.sh watch
```

`watch` prints each stage as it happens: the search for a GPU, the
instance that was found, then that instance's own log (image pull, weight
download, vLLM loading the model) until `READY`, 7–10 minutes in all. A
launch that found no GPU ends at once with the reason. Ctrl+C is safe; the
launch carries on. Then:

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
  zones with none, cold starts, GPU hours and cost, overflow requests
  per day (answered on AWS, or refused and why: starting, no GPU free,
  asleep or over the cap), and how many requests each instance answered.
- `./frontdoor.sh check`: current state, last launch result, and GPU hours
  used and left this month.
- `./frontdoor.sh watch`: follows a launch in progress, however it was
  started, until the instance is ready.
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

The monthly GPU-hour count is taken from this file, so it survives
rebuilding the GPU proxy; a rebuilt proxy launches nothing until it has
the file back. To change the monthly limit or any other setting, edit
`aws/ec2.env`, then `./setup.sh && ./frontdoor.sh update`.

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
Until the two match, the proxy answers overflow with a `401` and the
gateway serves those requests on premises, so users see no errors, but
nothing bursts.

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

Set `MAX_GPU_INSTANCES` in `aws/ec2.env` (2 now), then
`./setup.sh && ./frontdoor.sh update`. `setup.sh` reports whether the GPU
quota covers that many of the largest size. Then set the AWS entry's `tpm`
in the gateway config to 50,000 times that number (Gateway setup, step 3).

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
      tpm: 100000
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
- **`tpm`:** 50,000 on entry 1 is what one deployment produces at full
  load (about 54,000 tokens/min measured on premises), rounded down. Entry
  2 is that times `MAX_GPU_INSTANCES` (2): 100,000. The rate limiter adds
  the entries up and treats the total, 150,000, as the model's capacity:
  keys are held to their share past about half of it, and at the total
  every key gets 429s (`Model capacity reached`). So the AWS entry must
  carry what AWS can really produce; a lower value caps the model below
  what on premises and AWS can serve together and leaves AWS capacity
  unused. Entry 3 has no `tpm`: it is the same deployment as entry 1.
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
   $env:OPENAI_API_KEY = "<your gateway key>"; python burst_prototype\burst_test.py
   ```

It sends 4 requests at once and labels who answered: it reads the
model's AWS entry from the gateway (`/model/info`) and compares each
answer's serving address with it. Expected, and the
Dec 21 result: 1 `pilot` and 3 `AWS`, all `200`. With `--rounds 20 --every
30` after `./stop.sh`, it shows the wake: all `pilot` at first, `AWS` from
about 8–10 minutes in (Dec 22 on the real gateway: `AWS` from 9.8 minutes
in, no errors before or after).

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

Done on December 22:

- **Fresh API key.** The key used in testing was replaced ("Rotating the
  API key"). While the gateway still had the old key, `burst_test.py`
  returned 4 answers, all `pilot` and `200`: a key mismatch falls back on
  premises and no error reaches users.
- **Wake test on the real gateway** (`--rounds 20`, in the one-user test),
  starting with AWS asleep: every answer `pilot` and `200` for 9.6
  minutes, then `AWS`.
- **Announcement to users**, covering AWS overflow and the limit of 8
  concurrent requests per key, both taking effect in early January.

Remaining, in order:

1. **Run two real GPU instances.** About $5 and 40 minutes, on the test
   model. Use a key without the limit of 8 concurrent requests (any key
   before step 3, or the benchmark key).
   - CloudShell: pick up the new maximum and start the first instance.
     `check` should show `"max_instances": 2`.
     ```bash
     cd ~/BadgerInfer && git pull -q && cd burst_prototype/aws && ./setup.sh && ./frontdoor.sh update && ./frontdoor.sh check && ./frontdoor.sh wake && ./frontdoor.sh watch
     ```
   - PowerShell, once that says `READY`: 13 at once, so 1 stays on
     premises, 8 fill the first instance and 4 find it full.
     ```powershell
     python burst_prototype\burst_test.py --parallel 13 --max-tokens 1000 --rounds 30 --every 20
     ```
   - CloudShell, after the first round has printed: follow the second
     instance, then list both.
     ```bash
     cd ~/BadgerInfer/burst_prototype/aws && ./frontdoor.sh watch && ./frontdoor.sh check
     ```
   - CloudShell, when the PowerShell run has finished:
     ```bash
     cd ~/BadgerInfer/burst_prototype/aws && ./stop.sh; sleep 30; ./frontdoor.sh events 1
     ```
     The `sleep` gives the proxy, which checks every 10 seconds, time to notice both instances are gone
     and record their request counts.

   Expected: every answer is `200`; a second instance launches during
   the first rounds and is `READY` 7–10 minutes later; `check` lists two
   instances; `events` shows both with the number of requests each
   answered, the older one more.
2. **Switch the real model over** and remove the test model
   (Gateway setup, step 5). Confirm an ordinary request still answers.
3. **Give existing keys the limit of 8 concurrent requests**, so one key
   can't start a burst by itself:
   `python scripts/provision_gateway_keys.py --set-limits '!capacity-benchmark' --apply`
   (leave off `--apply` to see the changes first).
4. **Test rate limiting while AWS is serving**, at a quiet time: it fills
   the model for about 5 minutes. Start a GPU instance ("Testing"), then
   use two PowerShell windows.
   - Window A, with the benchmark key, fills on premises:
     ```powershell
     python burst_prototype\burst_test.py --model qwen4-35b-a3b --parallel 16 --max-tokens 3000 --ignore-eos --rounds 5 --every 1
     ```
   - Window B, with an ordinary key, started a few seconds later:
     ```powershell
     python burst_prototype\burst_test.py --model qwen4-35b-a3b --parallel 8 --max-tokens 1500 --ignore-eos --rounds 8 --every 5
     ```

   Expected: window B gets `200`s at first, some of them from AWS, then
   `429`s within a few rounds, once it passes its 12,500 tokens/min
   (about 208 tokens/s).
   Window A gets only `200`s. Errors in window A would mean the limit
   does not behave as described under "Rate limits". The two windows
   together produce up to about 100,000 tokens/min, so with
   `saturation_threshold` left at 0.5 (the limit starting at 75,000)
   window B may see few `429`s or none.
5. **Campus network, later.** When the gateway moves to the Research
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
- **Cost allocation tags.** Instances carry UW–Madison's approved tags
  ([KB 72454](https://kb.wisc.edu/72454)): `Project`, `Role` and `Name`,
  plus `Model` on GPU instances. Instance disks, S3 buckets and ECR
  repositories are not yet tagged.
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
