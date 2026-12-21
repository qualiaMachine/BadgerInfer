# BadgerInfer | Cloud Bursting

A prototype for extending BadgerInfer's on-premises inference capacity with
AWS EC2 instances. During periods of high demand, the LiteLLM gateway routes
excess requests to an AWS-hosted vLLM instance serving the same model,
weights, and inference configuration.

**Status (Dec. 21, 2026):** Tested end to end through the BadgerInfer
gateway using `qwen4-35b-a3b`. Not yet enabled for general users.

Setup, operations and gateway configuration are in
[aws/RUNBOOK.md](aws/RUNBOOK.md).

## Architecture

```
                      ┌──▶ on-premises GPUs ── always tried first
users ──▶ gateway ────┤
         (LiteLLM)    └──▶ GPU proxy ──────────▶ GPU instance
                           AWS, always on        AWS, launched on overflow,
                           about $10/month       $3.36–5.27/hour while running
```

The gateway prioritizes on-premises inference and uses AWS as additional
serving capacity. Users continue to access the model through the same API
endpoint and cannot address the AWS instance directly. Offering additional
cloud-hosted models by name is a separate use of AWS
([below](#direct-access-to-cloud-hosted-models)).

A lightweight EC2 instance, the GPU proxy (its scripts are named
`frontdoor`), manages GPU provisioning and proxies requests to the AWS vLLM
endpoint.

## Routing and autoscaling

| Parameter | Current configuration |
|---|---|
| Overflow threshold | 16 concurrent on-premises requests |
| Scale-up trigger | 3 overflow requests within 2 minutes |
| Cold start | Approximately 7 minutes |
| Retry after a failed launch | 5 minutes |
| Idle shutdown | 20 minutes |
| Maximum instance lifetime | 4 hours; all instances stop nightly at 2:00 Central |
| Capacity | 1 additional GPU instance (8 concurrent sequences) |
| AWS regions | Ohio, Oregon, N. Virginia |

Requests that cannot be served by AWS, including during GPU provisioning or
capacity shortages, return to the on-premises queue.

Idle shutdown never interrupts a request. The lifetime limit, the nightly
shutdown and Spot reclaims do: a response in progress on AWS is cut off and
the user must retry.

## Performance and availability

Measurements from December 15–21, 2026.

| Metric | On-premises | AWS |
|---|---|---|
| Single-request generation throughput | Comparable | 135–154 tok/s |
| Time to first token, through the gateway | ~0.3 s | 0.8–1.6 s |
| Concurrent sequences | 8 | 8 |

GPU availability remains the main limitation. Only 5 of 10 provisioning
attempts secured a `g7e` instance; the others found none in any zone. Each
attempt now searches three AWS regions, three instance sizes, and both
on-demand and Spot capacity. A smaller L40S instance launched within
minutes in two accounts while `g7e` failed in both, which points to
scarcity rather than an account limit.

Cloud bursting in its current form is better suited to sustained periods of
elevated demand than short traffic spikes: the first 7–10 minutes of a
spike are not helped, and one instance at most doubles this model's serving
capacity.

## AWS costs

| Resource | Estimated cost |
|---|---|
| `g7e.2xlarge` | $3.36/hr |
| `g7e.4xlarge` | $4.00/hr |
| `g7e.8xlarge` | $5.27/hr |
| Each launch | About $1.50 (7 min startup plus 20 min idle before shutdown) |
| GPU proxy, storage and networking | $15–20/mo |

Monthly GPU usage is capped by `MAX_GPU_HOURS_MONTH` in `aws/ec2.env`.

| Monthly GPU hours | Estimated monthly cost |
|---|---|
| 40 (current setting) | $149–231 |
| 100 | $350–550 |
| 730 (continuous) | $2,470–3,870 |

Includes $15–20/month in standing costs. Excludes Spot discounts and minor
charges such as data transfer. The current 40-hour limit is an initial
testing configuration, not a proposed production budget.

Cost controls include automatic instance termination, maximum instance
lifetime, a monthly GPU-hour limit, and AWS Budget alerts
([details](aws/RUNBOOK.md#what-keeps-it-from-running-up-a-bill)).

Instances carry UW–Madison's approved cost allocation tags
([KB 72454](https://kb.wisc.edu/72454)): `Project`, `Role` and `Name`,
plus `Model` on GPU instances. Instance disks, S3 buckets and ECR
repositories are not yet tagged.

## Cost recovery

Cloud bursting is expected to supplement limited on-premises capacity during
the initial BadgerInfer buildout. A cost recovery model will be needed
before enabling bursting at scale.

Potential billing models include:

| Billing model | Considerations |
|---|---|
| Tokens served by AWS | Direct attribution but sensitive to request timing. |
| Total monthly token usage | Simple to administer but charges users regardless of their contribution to peak demand. |
| Token usage during burst periods | Distributes costs among groups consuming capacity during periods of high demand, regardless of where their requests were served. |
| Usage exceeding allocated capacity | Accounts for each group's entitlement to on-premises resources. |
| Opt-in bursting | Participating groups fund additional capacity; other groups retain best-effort on-premises access. Requires routing by group, which is not implemented. |

These approaches are not mutually exclusive. For example, opt-in bursting
could be combined with usage-based billing and adjustments for hardware
ownership.

### Hardware ownership

Cost allocation should account for the on-premises capacity contributed by
participating units. One approach is to allocate AWS costs in proportion to
each unit's token consumption beyond its share of on-premises serving
capacity during burst periods.

A suggested calculation, for each burst period:

1. Allowance: the unit's share of on-premises nodes, multiplied by the
   tokens served on premises during the period.
2. Chargeable usage: the unit's tokens during the period minus its
   allowance, with a minimum of zero.
3. The period's AWS cost is divided in proportion to chargeable usage.

Example: on-premises GPUs serve 10M tokens and AWS serves 4M. Unit A owns
half the nodes and uses 6M (1M chargeable). Unit B owns none and uses 6M
(6M chargeable). Unit C owns a quarter and uses 2M (none chargeable). A
pays one seventh of the period's cost and B six sevenths.

The inputs exist: the GPU proxy logs the start and end of every instance,
and the gateway logs each team's tokens by time.

Outstanding decisions include:

- Allocation of centrally funded GPU capacity.
- Sharing of unused capacity between units.
- Accounting for models with different inference costs.
- Team-level burst eligibility and spending limits.

Cost recovery is not yet implemented.

## Data handling

Burst deployments run open-weight models within a UW-managed AWS account.
Requests are not forwarded to third-party model API providers.

- Any request to `qwen4-35b-a3b` may be processed on AWS; users cannot
  choose where a request runs.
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
| EC2 Capacity Reservations | Potential option for predictable periods of high demand; not yet evaluated. |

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
- [ ] Validate cold-start fallback and credential rotation on the
      production gateway.
- [ ] Enable overflow routing for production `qwen4-35b-a3b` traffic.
- [ ] Detect drift between the on-premises and AWS model configuration.
- [ ] Implement operational alerts.
- [ ] Implement cost recovery and group-level burst controls.
- [ ] Support graceful instance termination without interrupting active
      requests.
- [ ] Evaluate scaling beyond a single GPU instance.
- [ ] Establish operational responsibilities.

Steps for the unchecked validation and routing items are in the
[runbook](aws/RUNBOOK.md#going-to-production).

## Repository structure

```
burst_prototype/
├── README.md
├── burst_test.py        overflow test through the gateway
└── aws/
    ├── RUNBOOK.md       setup, operations, gateway configuration
    ├── ec2.env          settings
    ├── budget.sh, storage.sh, creds.sh, setup.sh    one-time setup
    ├── frontdoor.sh, frontdoor.py, ...              GPU proxy
    ├── start.sh, stop.sh, status.sh, logs.sh, ...   GPU instance
    └── destroy.sh       removes everything from AWS
```

AWS-specific code is in `aws/` so other burst targets can be added beside
it.
