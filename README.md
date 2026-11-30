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

The gateway serves a small, curated catalogue: one always-on generalist
chat model plus wake-on-demand specialists.

<!-- Model catalogue: keep in sync with the same table in docs/gateway-quickstart.md -->
| Model | Type | Availability | Use it for |
|-------|------|-------------|-----------|
| `qwen3.8-27b` | chat | always on | General text: writing, reasoning, code, summarization |
| `churro-3b` | chat + vision | **wakes on demand** | OCR of historical documents and handwriting; send page images |
| `qwen3-vl-embedding-8b` | embeddings | **wakes on demand** | 4096-dim vectors for search / RAG; handles text and images |

**"Wakes on demand" means your first call can take a few minutes** while
the model starts up. The connection is held open and nothing is lost, so
use a client timeout of 300 seconds. The
[quickstart](docs/gateway-quickstart.md) explains cold starts and shows
how to list exactly which models your key can call.

Want a model that isn't hosted? Email Chris at
[endemann@wisc.edu](mailto:endemann@wisc.edu).

Hardware today: one Dell PowerEdge node with two NVIDIA RTX PRO 6000
Blackwell GPUs (96 GB each), scheduled by Run:ai. A Phase 1 expansion
onto NVLinked B300 nodes is proposed.

## Author

- **Chris Endemann** — Research Cyberinfrastructure Consultant, RCI/DoIT, UW-Madison
