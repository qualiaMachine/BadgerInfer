# Cloud bursting to AWS

When the pilot's GPUs are full, the gateway sends the extra requests for
`qwen4-35b-a3b` to a GPU server in AWS running the same model, the same
weights and the same vLLM settings. The AWS server only exists while it's
needed and deletes itself when idle, so we pay by the hour of use, plus
about $20 a month to keep it ready.

**Status (Dec 21, 2026): works, not in production.** Tested end to end on
the real gateway with a hidden test model: overflow was answered on AWS.
Real `qwen4-35b-a3b` traffic doesn't use it yet. See
[What's left before production](#whats-left-before-production).

## How it works

```
                      ┌──▶ pilot GPUs (on-prem, Run:ai) ── always tried first
users ──▶ gateway ────┤
         (LiteLLM)    └──▶ front door (AWS, always on) ──▶ GPU server (AWS, on demand)
```

1. Every request goes to the pilot first. When the pilot already has 16
   requests in flight, the gateway sends the next one to AWS instead.
2. In AWS, the gateway only talks to the **front door**, a tiny always-on
   server with a fixed IP. If the GPU server is up, the front door passes
   the request through. If not, it says "not ready" at once and the gateway
   puts the request back in the pilot's queue, as happens today.
3. Three of those "not ready" requests within two minutes make the front
   door launch a **GPU server**. It's ready about 7 minutes later. From then
   on, overflow is answered on AWS.
4. After 20 minutes with no requests, the GPU server deletes itself.

Users don't choose any of this and can't call AWS directly: they ask for
`qwen4-35b-a3b` as always. Fairness between keys stays with the gateway's
existing rate limiter.

## What users notice

- During a spike, fewer long waits once AWS is up. Answers from AWS start
  about 1 second later than the pilot's (the extra network hops) and stream
  at a similar speed.
- No new errors. Anything AWS can't take waits for the pilot, as now.
- The first 7–10 minutes of a spike aren't helped, while AWS starts.
- On some days AWS has no GPU of this type free anywhere we look. Then
  nothing changes for users: the pilot handles everything, as today.

## Costs

| What | Cost |
|---|---|
| GPU server, while running | $3.36/h (`g7e.2xlarge`); $4.00 or $5.27/h for the larger sizes it falls back to; spot is cheaper |
| Each start, even for one request | About $1.50: 7 min starting plus 20 idle minutes before it deletes itself |
| Always on: front door, its fixed IP, model weights and image in 3 regions | About $15–20/month |

A start that finds no GPU free costs nothing. `./frontdoor.sh events`
reports GPU hours and their cost. Everything is in a separate AWS account
(`doit-rci-model-gateway`), so that account's bill is the whole cost.

Billing back: AWS cost isn't proportional to tokens, because of the fixed
cost and the per-start overhead. One workable split: treat the fixed cost
as service overhead, and divide each burst's GPU cost by each team's share
of the tokens AWS answered during it. The front door's log gives each
burst's start and end; the gateway's logs say which requests AWS answered.
Not built yet.

AWS resources are tagged with UW–Madison's approved billing tags
([KB 72454](https://kb.wisc.edu/72454)): `Project=badgerinfer-burst`,
`Role` (`frontdoor` or `gpu`), `Name`, and `Model` on GPU servers. Not yet
tagged: the GPU servers' disks, the S3 buckets and the ECR repos.

## What's left before production

1. **Rotate the burst API key.** The test key was shown in a chat
   transcript. Steps: [ec2/RUNBOOK.md](ec2/RUNBOOK.md#rotating-the-api-key).
2. **Switch the real model over.** Add the AWS entries to `qwen4-35b-a3b` in
   the gateway config and remove the test model:
   [gateway/GATEWAY.md, step 4](gateway/GATEWAY.md#step-4-production).
3. **Pin the gateway's LiteLLM version.** `se-litellm` builds from
   `main-stable`. This design relies on LiteLLM's routing behaviour, checked
   on 1.113.4 and 1.114.0; an unplanned upgrade could change it.
4. **Keep AWS in step with the pilot.** When the pilot's vLLM image, its
   arguments or the weights change, update `ec2/ec2.env` and copy the new
   weights to every region. Nothing checks this automatically; if they
   drift, users get a slightly different model depending on which server
   answers.
5. **Alerts.** Nobody is told when bursts happen, fail to find a GPU, or
   cost more than expected. At minimum, set up the AWS budget email
   (`sagemaker/00_budget.sh`) and look at `./frontdoor.sh events` weekly.
6. **Decide who runs the AWS side:** quota requests, key rotation, image
   updates, and looking into failed starts.
7. **Campus network, later.** When the gateway moves to the Research
   Backbone Network, its traffic to the front door needs explicit ACL
   entries in both directions from Network Services:
   [GATEWAY.md, step 1](gateway/GATEWAY.md#step-1-let-the-gateway-in).

Known limits that production doesn't fix:

- **GPUs aren't guaranteed.** This GPU type is scarce: most launch attempts
  in Dec 2026 found none free. Each start tries 3 sizes in 3 regions, on
  demand and then spot. If bursting must work on known busy weeks, reserve
  capacity for them ([FINDINGS.md](FINDINGS.md#reserved-capacity)).
- **Larger models need multi-GPU servers.** A request to raise the GPU
  quota to 192 vCPUs per region (enough for 8-GPU servers) is pending.

## The docs

| Doc | For |
|---|---|
| [FINDINGS.md](FINDINGS.md) | What was tried (SageMaker, EC2, Bedrock), what AWS allowed, measurements, and why EC2 won |
| [ec2/RUNBOOK.md](ec2/RUNBOOK.md) | Running the AWS side: setup, starting, stopping, logs, key rotation |
| [gateway/GATEWAY.md](gateway/GATEWAY.md) | The gateway side: config, fairness, testing, production switch-over |
| [sagemaker/RUNBOOK.md](sagemaker/RUNBOOK.md) | The earlier SageMaker attempt. Superseded; its bucket and image are still used |
