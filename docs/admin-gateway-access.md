# Handing Out BadgerInfer Access

> **Admin doc, not part of the [Cluster Guide](README.md#cluster-guide).**
> Everything here assumes gateway admin access and cluster-admin
> contacts. Participants don't need to read it — send them the
> [BadgerInfer README](../README.md), the user-facing
> counterpart, along with their share link.

How to give people access to the BadgerInfer gateway without giving
anyone a Run:ai account. Written for the ML Marathon, but it is the same
three steps for anyone: **a Team, and a key per person inside it.**

"Team" is just the grouping label — whatever you'd want a usage line
item for:

| Real-world group | Team name |
|------------------|-----------|
| A hackathon team | `marathon-team-07` |
| A lab or department | `wams` |
| A course section | `stat479-fa26` |
| One researcher with no group | `wams` — put them in their unit's team |

A team of one is fine and is the right call for a lone researcher: when
the second person from that unit shows up, they're one more key rather
than a restructure. Don't create a team per person.

## Two tiers of access

| Tier | Gets | Onboarding | Use when |
|------|------|-----------|----------|
| **Endpoint-only** | A LiteLLM virtual key + the gateway base URL | Mint a key, send two lines of config. No Run:ai account. | Someone wants to *call* models — most hackathon participants, app builders, notebook users |
| **BYO-M** | A scoped Run:ai project (AI Practitioner role, project scope) | Access rule + project + quota, via cluster admin | Someone wants to *host* their own model on the cluster — see [02 First workspace](02-first-workspace.md) and [07 CLI submission](07-cli-submission.md). Internal / by exception. |

The two systems are independent: LiteLLM knows nothing about Run:ai
accounts, and Run:ai roles don't gate who can call a gateway endpoint.
"No Run:ai access" is therefore the *entire* configuration for tier 1 —
there is nothing to switch off.

Training and fine-tuning requests are not a tier here: point them at
[CHTC's GPU pool](https://chtc.cs.wisc.edu/uw-research-computing/gpu-jobs).
The pilot's two GPUs are for serving; a fine-tuned model that comes back
from CHTC can be hosted as a gateway endpoint like any other.

> **Be precise about what this separates.** Knative serving hostnames
> (`<workload>-runai-<project>.deepthought.doit.wisc.edu`) are reachable
> from campus/VPN **without a key**. A tier-1 user who learns a hostname
> can bypass the gateway entirely. That makes gateway keys *accounting
> and quota*, not access control, until serving workloads require their
> own auth (vLLM's `--api-key`). Say it that way in any usage policy.

## Prerequisites

- **Gateway dashboard admin** — `https://llm-gw01.doit.wisc.edu`, log in
  with the master key (`LITELLM_MASTER_KEY`)
- **1Password** — where the master key lives and where the virtual keys
  you mint should end up. Store the master key once as an **API
  Credential** item (title `LiteLLM gateway`), created *in the app* so it
  never lands in shell history; the reference is then
  `op://<vault>/LiteLLM gateway/credential`.
  To get its value the first time: `se-litellm` → Settings → CI/CD →
  Variables → `LITELLM_MASTER_KEY` → **Reveal value** (Maintainer or
  Owner). If it was created "masked and hidden" it can't be revealed —
  read it off the running proxy instead with
  `docker exec litellm printenv LITELLM_MASTER_KEY` on `llm-gw01`. Don't
  regenerate it as a shortcut: LiteLLM encrypts stored values with it.
- **Maintainer on the `se-litellm` GitLab repo** — *only* if you're
  adding a model to the catalog for the event. Cohort setup itself needs
  no git access. Note Developer can commit but can't manage CI/CD
  variables, which a new backend endpoint requires.
- **Run:ai access to `shared-models`** — only if you're also changing
  autoscaling or asking for quota.
- Participants must be on GlobalProtect (campus VPN) to reach the
  gateway, **and their NetID must be added to the firewall rule first** —
  see [Step 0](#step-0--get-netids-added-to-the-firewall).
- The models participants need should be in the catalog **days ahead**.
  That's the only part of this that needs a pipeline deploy; everything
  else is instant.

## Design: teams as the unit, per-user keys inside them

Create a LiteLLM **Team** per group, then mint a key per person *within*
that team. This gives you:

- **Team-level** budgets and rate limits — the fairness unit
- **Per-user** rows in the Usage dashboard — the attribution unit
- Surgical revocation: kill one key without breaking their teammates

If registration is walk-up and you don't have a roster in advance, fall
back to one key per team. A shared key ends up pasted in the team's repo
regardless; better to plan for it than to pretend otherwise.

**Organizations exist in LiteLLM as a tier above Team — ignore them.**
Teams already carry the budgets, the rate limits, and the usage
breakdown. An org layer only earns its keep if you need one budget
spanning several teams, or want to delegate key-minting to a unit's own
admin (that delegation may require Enterprise — verify before planning
around it). Neither applies at pilot scale.

**Attribution is independent of model scoping.** Every request is
recorded against its key, user, team, *and* model regardless of what a
key is permitted to call — so limiting which models a team sees
(below) changes nothing in tracking. The layers do different jobs:

| Layer | Answers | Where |
|-------|---------|-------|
| Organization | A tier above Team — **not used here** | Dashboard |
| **Team** | Which group — hackathon team, lab, department, course — and its budget and rate limits | Dashboard |
| Internal User | Which person, across all their keys | Dashboard |
| Key | Which credential, with its own alias and limits | Dashboard |
| Access group | Which models a team's keys may call | GitLab (config) + team's model list |

## Where each step happens

| Task | Surface | Effect |
|------|---------|--------|
| Create teams, mint/revoke keys, set budgets and rate limits | **`scripts/provision_gateway_keys.py`** (the proxy's API); dashboard for one-offs | Instant |
| Add a model to the catalog, set its pricing | **GitLab** MR on `config/litellm_config.yaml` | After pipeline deploy |
| Autoscaling replicas, GPU quota | **Run:ai** | On redeploy / admin action |

The proxy runs `store_model_in_db: false`, so anything describing a
*model* is git-managed and anything describing a *person* is
database-managed. **Cohort setup is entirely the second kind** — no MR,
no pipeline, nothing that can be blocked by campus git being flaky on
the morning of an event.

## Model scoping — access groups

Each team has a list of the models its keys may call. The list names
**access groups**, not models. A group is a label on models in
`config/litellm_config.yaml` in `se-litellm`:

```yaml
    model_info:
      access_groups: ["general"]
```

- **Every model everyone should see** carries `general`. Teams get
  `["general"]` (the `TEAM_MODELS` list in
  `scripts/provision_gateway_keys.py`), so a new model tagged `general`
  reaches every key with no key or team changes.
- **A model only some teams should call** (a test model, a licensed one)
  gets a different group, e.g. `burst-test`. Only teams whose list names
  that group can call it or see it in `/v1/models`.
- **An empty list means every model**, including the restricted ones.
  New teams get `TEAM_MODELS` when the script creates them. Teams made
  before that, or by hand in the dashboard, have an empty list until
  `--set-models` fixes them.
- **A group missing from the config matches no model.** A team limited to
  it gets a `401` on every call. Add the group to the config first, merge,
  then set it on teams.

Bring existing teams, and any key with no team, in line with
`TEAM_MODELS`:

```powershell
python scripts\provision_gateway_keys.py --set-models            # dry run
python scripts\provision_gateway_keys.py --set-models --apply
```

It only changes teams that can call every model. A list someone set on
purpose stays unless you add `--overwrite`. To give one team an extra
group:

```powershell
python scripts\provision_gateway_keys.py --set-models burst-test --models general burst-test --overwrite --apply
```

The first argument is a glob on team names, like `--set-limits`. Key
values don't change, so nobody needs a new key.

To check what a team's keys can really call, use `--check-models`. It
makes a 10-minute key in that team, prints the models it sees, makes one
small call, and deletes the key:

```powershell
python scripts\provision_gateway_keys.py --check-models test
python scripts\provision_gateway_keys.py --check-models test --try qwen4-35b-a3b qwen4-35b-a3b-burst-test
```

A model the team may not call comes back `refused` with a `403`.

The image model, when enabled, should be tagged `general` too: image
generation is acceptable under the [usage policy](usage-policy.md) for a
campus pilot; see the content note in
[`image_app/README.md`](../image_app/README.md).

## Step 0 — Get NetIDs added to the firewall

**Do this first, and allow lead time.** Access to `llm-gw01:443` is
filtered by **NetID** at the Palo Alto firewall, not by IP range. Being on
GlobalProtect is necessary but not sufficient: until someone's NetID is in
the rule, their traffic never reaches the gateway.

Send the DoIT cluster admin the NetIDs of everyone who needs access and wait for the rule to
commit. The `netid` column of your roster is exactly this list:

```powershell
cd C:\Users\endemann\Documents\GitHub\BadgerInfer
(Import-Csv roster.csv).netid -join ", "
```

Two things make this the step most likely to bite you:

- **It cannot be automated.** Palo Alto API access isn't available to us,
  so this is a person doing it by hand. Treat it like the model-catalogue
  MR: something with a lead time, not something you do on the morning of
  an event.
- **The failure is silent and misleading.** A user whose NetID isn't in
  the rule gets `Unable to connect to the remote server` — no 401, no
  mention of the firewall. They will report it as a broken key, and you
  will debug the key. Have them run this instead:

  ```powershell
  Test-NetConnection llm-gw01.doit.wisc.edu -Port 443
  ```

  `PingSucceeded: True` with `TcpTestSucceeded: False` is the signature:
  the host is reachable, the firewall drops the connection before the
  gateway sees it. `TcpTestSucceeded: True` means the network is fine and
  it really is the key or the request.

Consequences worth planning around:

- **Walk-up registration doesn't work.** Someone who turns up without
  having been added can't be onboarded in the moment.
- **For a cohort, batch it.** Forty NetIDs in one request, well ahead of
  the event, and confirm the rule committed before you distribute keys.
- This is per-user traceability, which is a real security benefit — every
  connection maps to a person at the network layer, independent of the
  gateway key. Worth revisiting for production, where the manual step
  becomes the bottleneck; for a pilot cohort it's acceptable.

## Steps 1–3 — Run the script

> **None of this touches GitLab.** The `se-litellm` pipeline builds and
> deploys the proxy — image, config, masked secrets, TLS, Postgres. Teams,
> users and keys are *rows in that Postgres*, created at runtime through
> the proxy's API. There is no file to commit and no pipeline to run, which
> is also why none of it can be blocked by campus git being down on the
> morning of an event. GitLab is only involved when a **model** changes.
> (`se-litellm`'s own README says the same under *Managing access*.)

Two commands, no clicking. `scripts/provision_gateway_keys.py` creates any
teams that don't exist, mints one key per person, and writes
`file_in_1password.ps1`; running that script files each key in 1Password,
shares it with its owner, and deletes itself. With a 1Password service
account you can add `--use-op` and the Python script does both halves in
one go.

**Write the roster.** One row per person. Start from the committed
template — [`scripts/roster.example.csv`](../scripts/roster.example.csv),
which `--example` also prints:

```bash
python scripts/provision_gateway_keys.py --example > roster.csv
# edit roster.csv: replace the sample rows with your people
```

`roster.csv`, `share-links.csv` and `file_in_1password.*` are all
gitignored — `file_in_1password.*` holds live credentials until it runs,
the others list real people.

```
netid,team,email,rpm_limit,duration
bbadger,wams,bbadger@wisc.edu,,
astudent,marathon-team-07,astudent@wisc.edu,,7d
```

| Column | Notes |
|--------|-------|
| `name` | Full name as given on the request form. Only used to greet people by first name in the email — `{first_name}` takes the first word, or the part after a comma for "Last, First". Optional; without it the greeting falls back to the netid |
| `netid` | With `team`, forms the identifier used everywhere: gateway key alias, 1Password item title, all `team_netid`. `netid` alone is the `user_id` |
| `team` | Any grouping label — created automatically if it doesn't exist yet |
| `email` | Who the share link is locked to |
| `rpm_limit` | **Leave blank** — see [Guardrails](#guardrails-dashboard). Fill in only to cap a key you have a specific reason to distrust |
| `duration` | Blank for no expiry. Set it (`7d`) for anything event-shaped so cleanup is automatic; **leave blank for standing users** or you break a pipeline mid-project |

**Load the master key from 1Password**, then run the two commands. `op
read` in *your* shell is trusted, so the key is never typed or displayed:

```powershell
cd C:\Users\endemann\Documents\GitHub\BadgerInfer
git pull                                                        # script changes land here

$env:LITELLM_MASTER_KEY = op read "op://BadgerBrain/LITELLM_MASTER_KEY/credential"
# bash: export LITELLM_MASTER_KEY=$(op read 'op://BadgerBrain/LITELLM_MASTER_KEY/credential')

python scripts\provision_gateway_keys.py roster.csv            # dry run: plan only
python scripts\provision_gateway_keys.py roster.csv --apply    # mint the keys
.\file_in_1password.ps1                                        # file + share them
```

The first command creates any missing teams and mints the keys, then
writes `file_in_1password.ps1`. The second files each key in 1Password as
an API Credential, shares it with its owner, and deletes itself. No manual
clicking either side.

> **Why it's two commands.** 1Password's desktop integration authorizes by
> *calling application*: a terminal you typed into is trusted, `python.exe`
> is not. So `op` works when you run it and fails from inside a script —
> confirmed with a bare `python -c` one-liner, and no shell, subprocess or
> output-capture trick changes it. Emitting the commands for your shell to
> run sidesteps it, because then your terminal is `op`'s parent.
>
> Run the emitted script **from a terminal**, not from an editor or IDE
> task runner — those hit the same restriction.
>
> A **service account token** (`OP_SERVICE_ACCOUNT_TOKEN`) is the only
> thing that lifts the restriction. With one, pass `--use-op` and the
> Python script does the 1Password half directly, in one command. Worth
> setting up if this ever needs to run unattended.

The dry run is the default and prints exactly which teams and keys it
would create. `--apply` is the only thing that writes.

Useful flags: `--vault` (default `BadgerBrain`), `--gateway`,
`--expires-in` (share-link lifetime, default `14d`), `--op-script`, and
`--master-key-ref` (only with `--use-op`).

**Re-running is safe.** Anyone who already has a key is skipped — matched
on the gateway's key aliases, or on the vault when running `--use-op` — so
adding rows and re-running onboards only the new people. If that check
can't run, the script says so rather than quietly minting duplicates.

**Emailing the share links.** Add `--email` and the emitted script also
sends each person their link through Outlook — it runs as you, needs no
SMTP setup, and the copy lands in Sent Items. The email carries the
1Password link only, never the key.

```powershell
python scripts\provision_gateway_keys.py roster.csv --apply --email
.\file_in_1password.ps1
```

The dry run (no `--apply`) prints the first person's email fully
rendered — real name, real address, real subject — so you can read it
before anything is sent.

The message comes from `scripts/key_email.txt`: a `Subject:` line, a
blank line, then the body. Placeholders `{first_name}`, `{name}`, `{netid}`, `{team}`, `{email}`,
`{link}` and `{expires}` are filled per person. Edit it or point
`--email-template` at another file.

To test the wording without emailing anyone, `--email-override you@wisc.edu`
sends every message to that address instead. Note the share link inside
is still locked to the roster address, so you can read the email but not
open the link. For a true end-to-end test, put your own NetID and email
in a roster row.

Outlook may show a "program is trying to send email" prompt on the first
send; allow it. `--email` is PowerShell/Outlook only — the `.sh` variant
prints the links instead.

**Revoking keys.** To reissue a key, or clean up ones minted with the
wrong team name, remove both halves first — the script skips anyone
whose alias already exists:

```powershell
python scripts\provision_gateway_keys.py --list                          # every key, its team and the models it can call
python scripts\provision_gateway_keys.py --revoke wams_bbadger osky_x   # dry run
python scripts\provision_gateway_keys.py --revoke wams_bbadger osky_x --apply
.\revoke_in_1password.ps1                                              # removes the 1Password items
```

To redo a whole batch — say, to resend with `--email` — `--revoke-roster`
revokes every key the roster would create and nothing else:

```powershell
python scripts\provision_gateway_keys.py roster.csv --revoke-roster           # dry run
python scripts\provision_gateway_keys.py roster.csv --revoke-roster --apply
.\revoke_in_1password.ps1
python scripts\provision_gateway_keys.py roster.csv --apply --email
.\file_in_1password.ps1
```

Scope either step to part of the roster with `--team`, a glob on the
team column — `--team "MLM26-*"` redoes one event's keys and leaves the
standing ones (`admin`, `WaMS`, …) alone. Repeat the flag for more than
one pattern.

`--revoke` deletes from the gateway immediately on `--apply` and emits
the 1Password half as a script, for the same reason provisioning does.
Running that script is optional: `file_in_1password.ps1` removes any
leftover item with the same title before creating a fresh one, so a
redo is clean whether you ran `revoke_in_1password.ps1`, deleted the
items by hand, or skipped that step entirely.
Then fix the roster and re-run provisioning; the dry run should list
only the people you just revoked.

Team and netid are validated on load: no spaces, only letters, digits,
`.`, `_`, `-`. A row like `ML Marathon` fails with a suggested fix
(`ML-Marathon`) before anything is minted. Case is kept as written, so
be consistent — `WaMS` and `wams` are two different teams.

`file_in_1password.ps1` holds live credentials until you run it, at which
point it deletes itself. If you abandon a run partway, delete it by hand.

## Step 4 — What participants get (hand-off)

- **Base URL:** `https://llm-gw01.doit.wisc.edu/v1`
- **API key:** the 1Password share link from Step 3

Three steps for them, the first two in a terminal:

**1. Save the key into their own 1Password** from the share link you sent.
It lands in their Private vault by default; the item name is whatever the
share was titled (`wams_bbadger`).

**2. Load it into the shell they'll work from.** `op read` fetches it
without ever displaying it:

```powershell
# PowerShell
$env:OPENAI_API_KEY = op read "op://Private/wams_bbadger/credential"
```

```bash
# bash / zsh
export OPENAI_API_KEY=$(op read 'op://Private/wams_bbadger/credential')
```

**3. Start Python from that same terminal** — `python script.py`,
`jupyter lab`, `code .`, whichever. This is the step people trip on: the
variable lives in that one shell session, so a notebook launched from the
Start menu or a different window won't see it and the client will report
a missing API key. It's also gone when the terminal closes, so step 2
repeats each session (or goes in their shell profile).

The payoff is that the key never appears in their code — the `openai`
client reads `OPENAI_API_KEY` on its own:

```python
from openai import OpenAI

client = OpenAI(base_url="https://llm-gw01.doit.wisc.edu/v1")

# Authoritative list of what this key can call -- the catalogue changes
# by merge request, so ask rather than trusting any list in a doc:
print([m.id for m in client.models.list()])

# Snapshot, Dec 2026:
#   qwen4-35b-a3b          chat+vision general purpose, tool use (262k ctx)
#   inkling-2-mini         chat+vision agentic coding, tool use (262k ctx)
#   churro-3b              chat+vision historical-document OCR
#   qwen3-vl-embedding-8b  embeddings  4096-dim, multimodal

resp = client.chat.completions.create(
    model="qwen4-35b-a3b",
    messages=[{"role": "user", "content": "hello"}],
)
print(resp.choices[0].message.content)
```

Image generation uses the same client with `client.images.generate(...)`
against the image model's public name — see
[`image_app/README.md`](../image_app/README.md).

> **Without 1Password** (an external participant, a shared lab machine):
> still use the environment variable rather than putting the key in code.
> A key in a notebook cell gets committed; a key in an env var does not.
> Set it from a hidden prompt, not with `$env:OPENAI_API_KEY = "sk-..."`,
> which saves the key in shell history. The README's
> [`op` won't sign in](../README.md#op-wont-sign-in) section has the
> commands and flags this as bad practice.

To see which models they can call, and their own usage — both read the
same variable, so still no key on the command line:

```bash
curl -s https://llm-gw01.doit.wisc.edu/v1/models \
  -H "Authorization: Bearer $OPENAI_API_KEY"

curl -s https://llm-gw01.doit.wisc.edu/key/info \
  -H "Authorization: Bearer $OPENAI_API_KEY"
```

### Four things to say when you send the key

Worth stating explicitly — each one is a support ticket otherwise:

1. **You must be on GlobalProtect (campus VPN)** to reach the gateway,
   from anywhere including on-campus wifi.
2. **Save the key into 1Password, then load it with `op read`** into
   `OPENAI_API_KEY` — the `openai` client picks that up unmodified, so
   the key never appears in their code. A key pasted into a notebook
   cell gets committed; an environment variable does not.
3. **Always call the gateway URL**, not a
   `*.deepthought.doit.wisc.edu` model hostname someone shared. The
   direct hostnames answer without a key, so calls that bypass the
   gateway are invisible in usage reporting — and unattributed traffic
   is what gets a pilot's quota questioned.
4. **The first call after an idle period can take a couple of minutes**
   on models configured to scale to zero, because a GPU replica is
   starting. Set a generous client timeout rather than treating it as a
   failure — see
   [What scale-to-zero feels like to a caller](#what-scale-to-zero-feels-like-to-a-caller).

## Guardrails (dashboard)

**Use rate limits, not budgets, as the enforcement mechanism.**
`rpm_limit` and `tpm_limit` work regardless of model pricing.
`max_budget` only bites if the model has a working cost entry in
`model_info` — and per-image pricing for the image model is an
[open item](#known-limitations), so budgets on that model currently
enforce nothing.

**Per-model limits that only apply when a model is busy are on.** Each
key gets a share of each rate-limited model (`model_tpm_limit`). It can
go past the share while the model has spare capacity, and gets 429s only
once the model is busy. Each key is also held to 8 requests in progress
at once. The provisioning script sets both on new keys, and `--set-limits`
updates existing ones. How the numbers were
measured, and how to set them for a new model:
[Gateway Rate Limits](rate-limits.md).

**Leave the flat limits off.**

| Limit | Value | Why |
|-------|-------|-----|
| `rpm_limit` | *(unset)* | Add when the dashboard shows a real problem, not before |
| `tpm_limit` | *(unset)* | Applies even when the model is idle; the per-model share above covers fairness |
| `max_budget` | *(unset)* | Meaningless until pricing is verified |

Leaving these unset is deliberate, not laziness:

- **Attribution doesn't depend on them.** Every request is recorded
  against its key, user, team and model whether or not a limit exists,
  so usage tracking — the actual point of the pilot — is unaffected.
- **Limits are a database row**, addable in seconds with no MR, no
  pipeline, no redeploy. There is no reason to guess a number now when
  you can set an informed one later.
- **vLLM already provides backpressure.** Oversubscription degrades to
  latency, not collapse; the queue is a better throttle than a number
  picked without measuring.
- **A needless 429 reads as an outage.** Clients that don't retry with
  backoff just fail, and you'd spend an event debugging your own rate
  limit rather than the service.

What you're accepting: a runaway loop — an agent retry storm, a
`while True` in a notebook — can saturate the queue for everyone with
nothing stopping it automatically. The blast radius is degraded latency,
not lost data or spend, and revoking the key takes seconds once the Logs
page shows it. Fine while someone is watching; reconsider for a key
running unattended over a long weekend.

When you do add a limit, two things to keep in mind:

- **`rpm` is the wrong unit for token-heavy work.** One request with a
  100k-token context costs far more GPU than a hundred short chats, and
  rpm treats them identically. For document extraction or batch
  summarization, `tpm_limit` is the right control.
- **Per-key limits stop individuals; team limits protect the pilot.**
  Forty people at 60 rpm each is well past what two GPUs serve, so
  per-key ceilings never protected capacity — the team limit is the
  fairness lever.

For real numbers rather than reasoning, run the load test below.

If you're also load-testing (below), use a key with no limits. Leave it
out of `--set-limits` with `'!<alias>'`. Otherwise the gateway throttles
the traffic before it reaches the endpoint and you measure LiteLLM, not
Knative.

## Monitoring usage (dashboard + Grafana)

- **Usage** page — spend and token counts broken down by key, team,
  user, and model. Token and request counts are tracked independently
  of pricing, so attribution works even where cost shows `$0.00`.
- **Logs** page — per-request rows: model, key, duration, status.
  Prompt/response bodies are **not** stored (`turn_off_message_logging:
  true` in the proxy config), so this is metadata only.
- **Grafana** — all three gateway containers ship logs to Loki
  (`service=litellm|nginx|postgres`), which is where request-rate over
  time is easiest to plot.

## Adding a model to the gateway

The order that worked for `inkling-2-mini` in December 2026:

1. **Weights on the shared volume.** Use
   `provision_shared_models.py download <org>/<model>` from the
   `update-shared-models` workspace
   ([Managing Models](../rag_app/docs/managing-models.md)).
2. **Check the GPU budget.** `runai-cli-amd64.exe project list` shows
   quota against allocation, and the bullet on the full quota under
   [Things that cost an hour to learn](#things-that-cost-an-hour-to-learn)
   shows where the space goes. Check the model's vLLM recipe for flags
   and minimum version.
3. **Deploy the workload** in the Run:ai UI, or with the CLI as in
   [Working submit commands](#working-submit-commands). Wait for
   Running, then read `GPU KV cache size` in the startup log: it's the
   real cap on concurrency.
4. **Register it in the gateway config.** In the `se-litellm` GitLab
   repo, all three of these go in one change:
   - a model block in `config/litellm_config.yaml`, copied from an
     existing one, with `model: openai/<served-model-name>` matching
     the workload's `--served-model-name` exactly, and
     `access_groups: ["general"]` in its `model_info` (without it, no
     team can call it; see [Model scoping](#model-scoping--access-groups));
   - a CI/CD variable `RUNAI_<NAME>_API_BASE`, marked **Protected**,
     holding the workload URL ending in `/v1`;
   - a matching line in the `.env` heredoc of the `deploy:vm` job in
     `.gitlab-ci.yml`.

   The lint job fails the pipeline if the heredoc line is missing. It
   can't see whether the variable is set, and an unset or unprotected
   variable deploys as an empty `api_base`, which LiteLLM sends to
   api.openai.com instead.
5. **Verify** with the master key, using the `/health` route
   (`healthy_count` should equal the number of models; a scale-to-zero
   model can fail the first check while it wakes) and one real chat
   request through the gateway.
6. **Set its rate limits**: measure throughput, add `tpm` to the model
   block, and give the keys their share. Steps in
   [Gateway Rate Limits](rate-limits.md#setting-limits-for-a-new-model).
7. **Update the docs**: the README model table and the snapshot in
   [Step 4](#step-4--what-participants-get-hand-off).

## Load and autoscaling measurement (Run:ai)

Inference workloads default to `min_replicas=1, max_replicas=1` — no
autoscaling at all. Scaling has to be requested at submit time, and
quota has to allow the replica count: the `shared-models` project has
**2.00 GPUs**, so a 1.00-GPU model reaches exactly two replicas with
nothing else running. Small models are what produce a legible curve.

### Working submit commands

Verified on this cluster, Sept 2026. Run from Git Bash; the
`MSYS_NO_PATHCONV=1` prefix stops Windows from rewriting `/models` into
a `C:\...` path (see [07 CLI submission](07-cli-submission.md)).

**Embedder — scale-to-zero, up to 4 replicas:**

```bash
./runai-cli-amd64.exe inference delete qwen3-vl-embedding-8b
sleep 20
MSYS_NO_PATHCONV=1 ./runai-cli-amd64.exe inference submit qwen3-vl-embedding-8b \
  -i vllm/vllm-openai:latest \
  --gpu-devices-request 1 --gpu-request-type portion --gpu-portion-request 0.25 \
  --existing-pvc=claimname=shared-model-repository-project-3w4iu,path=/models \
  --serving-port=container=8000,protocol=http \
  --min-replicas 0 --max-replicas 4 \
  --metric concurrency --metric-threshold 16 \
  --scale-to-zero-retention-seconds 300 \
  -e HF_HOME=/models/.cache/huggingface -e HF_HUB_CACHE=/models/.cache/huggingface -e HF_HUB_OFFLINE=1 \
  -- Qwen/Qwen3-VL-Embedding-8B --runner pooling --max-model-len 8192
```

**CHURRO-3B — same shape:**

```bash
./runai-cli-amd64.exe inference delete churro-3b
sleep 20
MSYS_NO_PATHCONV=1 ./runai-cli-amd64.exe inference submit churro-3b \
  -i vllm/vllm-openai:latest \
  --gpu-devices-request 1 --gpu-request-type portion --gpu-portion-request 0.20 \
  --existing-pvc=claimname=shared-model-repository-project-3w4iu,path=/models \
  --serving-port=container=8000,protocol=http \
  --min-replicas 0 --max-replicas 3 \
  --metric concurrency --metric-threshold 16 \
  --scale-to-zero-retention-seconds 300 \
  -e HF_HOME=/models/.cache/huggingface -e HF_HUB_CACHE=/models/.cache/huggingface -e HF_HUB_OFFLINE=1 \
  -- stanford-oval/churro-3B --max-model-len 16384
```

**TrOCR-Kurrent — custom server, not a vLLM args-only submit:**

This one runs `ocr_app/scripts/trocr_server.py` on the stock vLLM image,
so the whole startup is a `bash -c` string: pull the repo tarball,
install the transformers 4.x shim to `/tmp/deps`, run the server. That
makes cold start longer than the others, hence
`--initialization-timeout-seconds 1800`. Note there is **no `|| sleep
3600`** — that trap is for debugging a crash-loop and must come off
before the workload goes into service, or a dead server sits there
looking healthy for an hour.

```bash
./runai-cli-amd64.exe inference delete trocr-kurrent
sleep 20
MSYS_NO_PATHCONV=1 ./runai-cli-amd64.exe inference submit trocr-kurrent \
  -i vllm/vllm-openai:latest --image-pull-policy IfNotPresent \
  --gpu-devices-request 1 --gpu-request-type portion --gpu-portion-request 0.15 \
  --existing-pvc=claimname=shared-model-repository-project-3w4iu,path=/models \
  --serving-port=container=8000,protocol=http \
  --min-replicas 0 --max-replicas 3 \
  --metric concurrency --metric-threshold 16 \
  --scale-to-zero-retention-seconds 300 \
  --initialization-timeout-seconds 1800 \
  -c -- bash -c 'curl -sL https://github.com/qualiaMachine/BadgerInfer/archive/refs/heads/main.tar.gz | tar xz -C /tmp && pip install --no-cache-dir --target /tmp/deps "transformers>=4.42,<5" sentencepiece protobuf && PYTHONPATH=/tmp/deps python3 /tmp/BadgerInfer-main/ocr_app/scripts/trocr_server.py'
```

**Inkling 2 Mini — always on, pinned vLLM nightly (Dec 2026):**

Inkling's architecture isn't in a vLLM release yet, so this runs a
nightly image pinned by commit. Don't switch it to `:nightly`: the tag
moves daily, and a newer build gave no improvement in testing. The weights sit in a plain folder on the shared volume
(`/mnt/shared-models/inkling-2-mini`, from a `snapshot_download`), not
in the Hugging Face cache layout, so `provision_shared_models.py`
doesn't list them.

```bash
./runai-cli-amd64.exe inference delete inkling2-mini-vllm
sleep 20
MSYS_NO_PATHCONV=1 ./runai-cli-amd64.exe inference submit inkling2-mini-vllm \
  -i vllm/vllm-openai:nightly-f2f9edcac30d128bc090a3c032e4ba125716a641 --image-pull-policy IfNotPresent \
  --priority very-high --preemptibility non-preemptible \
  --gpu-devices-request 1 --gpu-request-type portion --gpu-portion-request 0.55 \
  --existing-pvc=claimname=shared-model-repository-project-3w4iu,path=/mnt/shared-models \
  --serving-port=container=8123,protocol=http \
  --min-replicas 1 --max-replicas 1 \
  --initialization-timeout-seconds 1800 \
  -- /mnt/shared-models/inkling-2-mini --served-model-name inkling-2-mini --host 0.0.0.0 --port 8123 \
     --reasoning-parser inkling --enable-auto-tool-choice --tool-call-parser inkling \
     --max-model-len 262144 --max-num-seqs 16 \
     --speculative-config.method dspark --speculative-config.num_speculative_tokens 7 \
     --speculative-config.draft_sample_method probabilistic \
     --compilation-config.max_cudagraph_capture_size 16
```

**Qwen4 35B-A3B — always on, pinned vLLM nightly (Dec 2026):**

Replaced Qwen 3.8 27B as the general-purpose model. Below is
the command the Run:ai UI shows for the running workload. The
weights are the `RadixArk/Qwen4-35B-A3B-NVFP4` checkpoint (ModelOpt
0.48 mixed precision, 43.7 GiB, at
`/mnt/shared-models/qwen4-35b-a3b-nvfp4`): NVFP4 for the MoE expert
layers, BF16 for attention, embeddings and the vision encoder. `--quantization modelopt_mixed`
reads that format. `--max-num-seqs 8` caps it at 8 requests at once,
half of Inkling's 16.

The generated command says `--preemptibility preemptible --priority low`,
but the workload's General information panel shows **Preemptible: No**.
Trust the panel, and match Inkling (`very-high`, `non-preemptible`) on
the next redeploy.

```bash
MSYS_NO_PATHCONV=1 ./runai-cli-amd64.exe inference submit qwen4-35b-vllm -p shared-models \
  -i vllm/vllm-openai:nightly-c6a0f5563f33f071335ab1956f5b27dbfa4b9102 --image-pull-policy Always \
  --preemptibility preemptible --priority low \
  --gpu-devices-request 1 --gpu-request-type portion --gpu-portion-request 0.70 \
  --existing-pvc=claimname=shared-model-repository-project-3w4iu,path=/mnt/shared-models \
  --serving-port=container=8123,protocol=http \
  --initialization-timeout-seconds 1800 \
  -- /mnt/shared-models/qwen4-35b-a3b-nvfp4 --host 0.0.0.0 --port 8123 --served-model-name qwen4-35b-a3b \
     --dtype bfloat16 --tensor-parallel-size 1 --generation-config auto --gpu-memory-utilization 0.95 \
     --max-model-len 262144 --enable-chunked-prefill --max-num-seqs 8 --max-num-batched-tokens 2048 \
     --trust-remote-code --quantization modelopt_mixed --kv-cache-dtype fp8 --enable-prefix-caching \
     --enable-prompt-tokens-details --reasoning-parser qwen4 --enable-auto-tool-choice --tool-call-parser qwen4
```

What these settings are protecting against:

- **Keep the arguments close to the vLLM recipe.** The first deployment
  added `--kv-cache-dtype fp8`, `--enable-prefix-caching`,
  `--enable-chunked-prefill` and `--max-num-batched-tokens 16384`. With
  those, the cache at 0.55 of a card held only about 29k tokens, and the
  context had to be capped at 28672. Dropping them, with everything else
  unchanged, lets the same 0.55 serve a 262144-token context. Which flag
  was responsible wasn't isolated, so don't add any of them back without
  checking the `GPU KV cache size` line in the startup log.
- **`--compilation-config.max_cudagraph_capture_size 16` keeps startup
  memory down.** With `--max-num-seqs 16` vLLM otherwise prepares 35
  batch sizes. In the 28k configuration, that extra CUDA-graph memory
  pushed the cache under one full-length request, and the pod
  crash-looped with
  `ValueError: To serve at least one request with the model's max seq
  len ...`. That error also states the largest context that would fit.
- **`--max-num-seqs 16`, not 1.** At 1, every gateway caller queues
  behind whoever is running. All requests in flight share one cache, so
  several near-limit sessions at once still take turns.
- **Startup is about 2 minutes**, and the first few requests are slow
  while kernels compile.
- **It reasons at high effort by default.** Even trivial prompts use
  about 2,000 reasoning tokens, and a low `max_tokens` returns an empty
  answer with `finish_reason: "length"`. Setting `reasoning_effort`, at
  the top level or in `chat_template_kwargs`, made no consistent
  difference in testing.

PowerShell users: see the PowerShell notes in
[07 CLI submission](07-cli-submission.md#powershell).

### Things that cost an hour to learn

- **Leave out `--cpu-core-request` / `--cpu-memory-request`.** None of
  the standing workloads set them; Run:ai fills in a default that
  appears to scale with the GPU fraction (about 19 GB of RAM at 0.55).
  Admission of these flags has been inconsistent: they have been
  rejected before, with the workload failing in ~5 seconds as a Knative
  revision that never schedules a pod, but a submit carrying them was
  accepted in November 2026. If a submit dies that fast, check for
  these flags first.
- **Size the GPU fraction against weights + KV + encoder cache, not
  weights alone.** vLLM ≥0.28 profiles CUDA-graph memory, which shrank
  the usable budget: the embedder failed at 0.25→0.20 with
  `Available KV cache memory: -0.06 GiB` even though its weights are
  only 15.5 GiB. Get the weights figure from
  `provision_shared_models.py vram <model>` and leave several GiB of
  headroom. Unusual architectures break that estimate, and so can
  serving flags: Inkling's context went from 28k to 262k at the same
  GPU share once a handful of flags were removed. Read the
  `GPU KV cache size` line in the startup log rather than trusting the
  script.
- **`min-replicas 0` still starts one replica immediately.**
  `--initial-replicas` defaults to 1 when min is 0; it idles down after
  the retention window plus Knative's stabilization period (~5–8 min).
- **Which models get `min 0`.** Occasional/benchmark models
  (`churro-3b`, `trocr-kurrent`, `hidream-image-app`) — cold start is
  ~90 s, which is fine when someone is deliberately invoking them.
  Anything on a user's critical path stays at `min 1`: the chat model
  behind the gateway, `inkling-2-mini`, and the embedder **once the
  marathon starts**, since a RAG pipeline calls it inline.
- **The project's GPU quota is fully booked when everything is awake.**
  With every on-demand model running, the shares add up to 1.85 of the
  project's 2.00: Qwen4 0.70, Inkling 0.55, embedder 0.25, CHURRO 0.20,
  TrOCR 0.15. (Before December 2026, Qwen 3.8 at 0.85 filled the two
  cards exactly.) Growing any always-on model means an on-demand model
  may not fit when it wakes.

### What scale-to-zero feels like to a caller

Scaling to zero does **not** take the endpoint down. The Knative route
stays live and points at the activator, which holds an incoming request
open, triggers the scale-up, and forwards it once the pod is ready. No
connection refused, no dropped request — the first caller after an idle
period just waits out the cold start.

Two timeouts can still spoil that first request:

- **The client's own timeout.** Cold start is ~90 s for the vLLM
  args-only models and longer for `trocr-kurrent`, which pip-installs
  before it loads. A client with a 30 s or 60 s timeout gives up
  mid-wait. Anything calling a `min 0` endpoint needs a generous
  timeout — the load-test script below uses 300 s for exactly this
  reason — and that includes LiteLLM's upstream timeout when the call
  arrives through the gateway.
- **The revision request timeout.** The activator will not hold a
  request indefinitely. If cold start runs past it the caller gets a
  504 while the pod comes up fine, and the *next* caller — now hitting
  a warm replica — succeeds. That produces the confusing signature of
  intermittent 504s that appear to fix themselves; check whether the
  workload was scaled to zero before chasing it as a bug.

So a `min 0` endpoint is always reachable, but only usable by a caller
willing to wait. That is the trade being made when a model is put at
`min 0`, and it is why anything on a user's critical path stays at
`min 1`.

### Generating load

```python
# uv run --with httpx loadtest.py
import asyncio, httpx, time

URL = "https://qwen3-vl-embedding-8b-runai-shared-models.deepthought.doit.wisc.edu/v1/embeddings"
PAYLOAD = {"model": "Qwen/Qwen3-VL-Embedding-8B",
           "input": "the quick brown fox jumps over the lazy dog " * 20}
STEPS, SECONDS, COOLDOWN = [5, 15, 30, 60], 120, 20

async def worker(c, stop_at, lat, err):
    while time.time() < stop_at:
        t0 = time.perf_counter()
        try:
            (await c.post(URL, json=PAYLOAD)).raise_for_status()
            lat.append(time.perf_counter() - t0)
        except Exception as e:
            err.append(repr(e))

async def step(conc, secs):
    lat, err = [], []
    stop_at = time.time() + secs
    async with httpx.AsyncClient(timeout=300) as c:   # 300s: first call waits for cold start
        await asyncio.gather(*(worker(c, stop_at, lat, err) for _ in range(conc)))
    if lat:
        s = sorted(lat); n = len(s)
        print(f"conc={conc:3d} n={n:5d} rps={n/secs:6.1f} "
              f"p50={s[n//2]*1000:7.0f}ms p95={s[int(n*.95)-1]*1000:7.0f}ms err={len(err)}", flush=True)

async def main():
    for c in STEPS:
        await step(c, SECONDS); await asyncio.sleep(COOLDOWN)

asyncio.run(main())
```

Watch replicas in a second terminal — Run:ai is authoritative for what
the scaler actually did, not LiteLLM:

```bash
while true; do date +%H:%M:%S; ./runai-cli-amd64.exe inference list | grep <workload>; sleep 15; done
```

Concurrency threshold 16 at Knative's default 70% means a replica is
added at ~11 in-flight requests, so the ramp above should walk 1 → 2 →
3 → cap. Expect a **p95 spike right after each scale-up** while the new
replica loads weights and compiles (~90 s), and treat the first step's
latency as the scale-from-zero cost — that number is what decides
whether `min 0` is acceptable for a given model.

## Known limitations

- **No SSO** (enterprise feature). Participants can't log into the
  gateway UI, so key distribution is manual and usage questions route
  through an admin — mitigated by the `/key/info` snippet above.
- **No audit logs, no fine-grained RBAC** (both enterprise). You can't
  give a team lead scoped admin.
- **Direct endpoint access bypasses the gateway** — see the note at the
  top. Gateway totals are a floor, not the true usage number.
- **Image-model spend reports `$0.00`.** The per-image cost key in
  `model_info` hasn't been verified against this LiteLLM version's
  pricing schema. Token-priced chat models are unaffected. Verify by
  generating one image and checking the cost field on its row in the
  Logs page before relying on any dollar figure.

## After the event

- Revoke keys in bulk: Virtual Keys → filter by team → delete. Keys
  minted with `duration` expire on their own, so this is a sweep for
  anything issued without one.
- Archive or delete the event's 1Password vault once keys are revoked,
  and delete the roster plus any `share-links.csv` or leftover
  `file_in_1password.*`. Anything
  left holding live credentials is the thing that outlives the event.
- Export the Usage dashboard first if the numbers feed a writeup —
  deleted keys drop out of the default view.
