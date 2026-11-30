# BadgerInfer

BadgerInfer is UW-Madison's (upcoming) service for open-weight AI/ML models, run by
DoIT Research Cyberinfrastructure. It puts an OpenAI-compatible gateway
(`https://llm-gw01.doit.wisc.edu/v1`) in front of models hosted on
campus GPUs, so labs, courses, and campus apps call one stable API with
a per-user key instead of each renting cloud capacity or standing up
their own GPU box.

> **Before you use the pilot:** read the
> [Usage Policy](docs/usage-policy.md) — public data only, no
> availability guarantees, access by request. It sets expectations
> while the service is still pre-review.

## Start here

**Want access?** Fill in the
[BadgerInfer access form](https://forms.gle/vkcLzApNrX7KbkTP9). You'll
get an API key through 1Password and a link to the quickstart. Keys are
for UW-Madison NetIDs and require the campus VPN.

**Have a key?** Follow the
[BadgerInfer Quickstart](docs/gateway-quickstart.md): setup with
1Password, Python and R examples, which models are hosted, and
cold-start behaviour.

**Training and fine-tuning** are not a BadgerInfer offering. Submit
those jobs to [CHTC's GPU pool](https://chtc.cs.wisc.edu/uw-research-computing/gpu-jobs)
(HTCondor); a model fine-tuned there can be hosted through the gateway
afterwards. Interactive notebook sessions on shared GPUs go through
BadgerCompute.

## What's hosted

The gateway serves a small, curated catalogue — one always-on generalist
chat model plus wake-on-demand specialists (vision/OCR, embeddings).
The current list is in the [quickstart](docs/gateway-quickstart.md).

Hardware today: one Dell PowerEdge node with two NVIDIA RTX PRO 6000
Blackwell GPUs (96 GB each), scheduled by Run:ai. A Phase 1 expansion
onto NVLinked B300 nodes is proposed.

## Author

- **Chris Endemann** — Research Cyberinfrastructure Consultant, RCI/DoIT, UW-Madison
