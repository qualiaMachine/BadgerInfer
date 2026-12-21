# Usage Policy (Pilot)

Interim policy for the BadgerInfer pilot. This is not yet a
supported DoIT service — expectations below will change as the service
formalizes.

## Data: public only

The service has not completed a cybersecurity review. Until it does,
submit only publicly available data: published datasets, public web/KB
content, open-source code without secrets, synthetic or test data.

Everything else is out of scope for now — student records (FERPA),
health data (HIPAA/PHI), PII, export-controlled data, anything under a
data use agreement.

Requests normally run on UW–Madison GPUs on campus. When those are full,
a request to `qwen4-35b-a3b` may instead run on the same model in a
UW–Madison AWS account, on servers in the US (this overflow is being
rolled out). Prompts and answers aren't stored there. The public-data
rule applies wherever a request runs.

## Availability: no guarantees

The pilot runs on 2 GPUs while expansion hardware is procured. Models
may restart, swap, or go offline without notice.

- Good fit: batch jobs, development, prototyping, scientific analyses
- Bad fit: anything user-facing (24/7 support) or near a deadline

## Models: one always on, many on demand

The current catalogue, with what each model is for, is in the
[README](../README.md#whats-hosted).

One general-purpose workhorse stays loaded at all times. It's whichever
model leads on general intelligence benchmarks while still fitting on a
single GPU. Today that's `qwen4-35b-a3b`, which replaced `qwen3.8-27b` in
December 2026.

Most other models scale to zero. They take GPU space only while someone
is using them, and release it after a few minutes idle. That lets the
pilot host far more models than its two GPUs could hold at once. The
trade-off is the first request after a quiet period, which waits a few
minutes while the model starts up. Set a client timeout of 300 seconds
for these models.

A model that sees steady use may move to always on, so its first caller
doesn't wait.

**Requests for new models are encouraged.** They tell us what to host
next, and because most models only take GPU space while in use, adding
one doesn't need a GPU of its own. Email
[endemann@wisc.edu](mailto:endemann@wisc.edu).

## Access: by request

Granted per-person for a named use case. Don't share keys or endpoints —
send people to us instead. The cohort is deliberately small; requests may
be waitlisted purely for capacity reasons.

## Limits: fair-share

No hard per-user caps yet, but usage is metered at the gateway and
per-user keys are rolling out. Coordinate large batch jobs with us in
advance. Expect enforced quotas before access opens more broadly.

## Acceptable use

Standard UW-Madison responsible use policies apply. University research,
instruction, and operational work only.

**Questions / access requests:** email
[endemann@wisc.edu](mailto:endemann@wisc.edu) — see
[01 Access](01-access.md) for the onboarding flow.
