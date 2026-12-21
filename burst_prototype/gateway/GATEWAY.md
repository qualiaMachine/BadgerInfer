# Burst prototype: connecting the gateway

How LiteLLM sends `qwen4-35b-a3b` overflow to the
[EC2 burst server](../ec2/RUNBOOK.md), how that stays fair across keys, and
the steps: a one-user test first, then production.

Checked against LiteLLM 1.113.4 in Dec 2026: its source, its docs and a
local run with a fake pilot and the real front door. The one-user test then
passed on the real gateway (LiteLLM 1.114.0) on Dec 21: overflow from the
hidden test model was answered on AWS. Production (step 4) not yet done.

## How it works

The AWS server goes into the gateway config as a **second deployment of
`qwen4-35b-a3b`**, not as a model of its own:

```yaml
  - model_name: qwen4-35b-a3b        # the pilot: as now, plus order and max_parallel_requests
    litellm_params:
      ...
      tpm: 50000
      order: 1
      max_parallel_requests: 16
  - model_name: qwen4-35b-a3b        # AWS, through the burst front door
    litellm_params:
      model: hosted_vllm/qwen4-35b-a3b
      api_base: https://<front door IP>/v1
      api_key: os.environ/BURST_VLLM_API_KEY
      ssl_verify: <path to burst-frontdoor-cert.pem>
      tpm: 25000
      order: 2
  - model_name: qwen4-35b-a3b        # the pilot again, uncapped: whatever AWS can't take waits here, as today
    litellm_params:
      model: <same as the first block>
      api_base: <same as the first block>
      api_key: <same as the first block>
      order: 3
```

- **Nobody can call AWS directly.** It has no name of its own: users ask for
  `qwen4-35b-a3b` as always, and only the router decides where it runs.
  `/v1/models` still lists `qwen4-35b-a3b` once. Nor can anyone skip the
  gateway and go to AWS: the front door's firewall only lets in the
  gateway's IP address, and it refuses any request without the vLLM API
  key, which only the gateway has.
- **The pilot goes first.** `order: 1` is always tried first. When the pilot
  already has `max_parallel_requests` requests in flight, the router turns
  the next one down at once and tries `order: 2`, AWS. Nothing else sends a
  request to AWS.
- **If AWS can't take it, the request goes back to the pilot.** `order: 3`
  is the pilot again with no cap. If AWS is asleep, booting or has no GPU,
  the request waits in the pilot's queue, as it does today. Users get
  slower answers during a spike, never an error caused by bursting.
- **Fairness stays where it is now: the per-key limiter.** It decides
  *whether* a key's request runs, against the model's capacity. The router
  then decides *where* it runs. Light users are never held back for heavy
  ones, and when the model is busy each key still gets its 12,500 tokens a
  minute ([rate-limits.md](../../docs/rate-limits.md)). It's the same model
  either way, so it doesn't matter to anyone which server answers.
- **Capacity is the sum of the deployments' `tpm`.** Confirmed in LiteLLM:
  50,000 + 25,000 = 75,000. The `order: 3` block has no `tpm`, so it adds
  nothing. AWS is counted at half its real speed on
  purpose. The config can't change while it runs, so this number has to
  work whether AWS is up or asleep:
  - **AWS asleep:** the limiter treats the model as busy at about
    two-thirds of 75,000, which is 50,000. That's close to what the pilot
    alone really does (about 54,000), so fair shares kick in about when
    they should.
  - **AWS awake:** up to 75,000 tokens a minute get through, half again the
    pilot's capacity.

  Counting AWS at full speed (100,000) would mean fair shares wait until
  about 66,000 while AWS is asleep. The pilot can't do that, so heavy users
  would crowd out light ones until AWS is up.
- **While AWS is asleep or booting**, overflow goes back to the pilot:
  - The front door answers `503` "burst server is starting" in well under a
    second, and the router moves the request on to `order: 3`.
  - The router then skips AWS for about a minute (cooldown), sending
    overflow straight to `order: 3`.
  - Those first overflow requests also wake AWS, which is ready about 7
    minutes later. From then on, overflow goes to AWS.

  Tested locally: 3 rounds of 4 requests at once while AWS woke, all
  answered by the pilot; then 3 of 4 per round on AWS, with no errors.
- **`max_parallel_requests` is counted per proxy worker.** The pilot runs 8
  requests at once (`--max-num-seqs 8`). 16 lets 8 more wait briefly on the
  pilot before AWS takes the rest. If the gateway runs more than one
  worker, divide by the number of workers. Check `num_workers` (or
  `--num_workers`) in `se-litellm`.

Why `hosted_vllm/` and not `openai/` like the other models: in 1.113.4,
`ssl_verify` on a single `openai/` model is ignored. That provider only
reads the gateway-wide setting, so it would refuse the front door's
certificate. `hosted_vllm/` honours it per model, and it's the same
OpenAI-compatible API underneath.

Mixing the two in one model group was checked against a stand-in server
(LiteLLM 1.113.4): for the same call, `openai/` and `hosted_vllm/` sent
byte-identical request bodies (messages, tools, `tool_choice`,
`response_format`, sampling settings, `top_k`, `chat_template_kwargs`,
`reasoning_effort`) and returned the same content, reasoning, tool calls and
cached-token counts, streaming or not. Not checked: image inputs.

Why `ssl_verify` is a file and not `false`: the front door has its own
certificate for its fixed IP (made by `setup.sh`, kept in SSM). The gateway
trusts that one certificate and nothing else, so the connection is both
encrypted and checked. A different certificate fails, which was tested.

## Step 1 — Let the gateway in

Find the gateway's **outbound** IP: the address its requests come from
when it calls other servers. It can differ from the address people use to
reach the gateway, for example when campus traffic leaves through a shared
NAT address. On the gateway VM, any "what's my IP" site shows it:

```bash
curl -s https://ifconfig.me
```

If you don't have a shell there, ask the service team. If it's a shared
campus NAT address, other campus machines can reach the front door too; they
still need the vLLM API key, so that's acceptable for a test.

In CloudShell, with that IP in place of `x.x.x.x`:

```bash
cd ~/BadgerInfer/burst_prototype/ec2 && ./setup.sh --gateway "x.x.x.x/32" && ./frontdoor.sh check
```

`setup.sh` saves the IP in SSM Parameter Store, not in this public repo, and
reuses it on later runs. It should print `port 443 open to: x.x.x.x/32`.

**Later: the campus side.** The gateway isn't on the Research Backbone
Network (RBN) yet (Dec 2026), so this doesn't affect testing. Once it moves
there: the RBN's ACLs are not stateful, so allowing the gateway's requests
out does not let the answers back in. Both directions need explicit ACL
entries from Network Services:

- out: gateway → front door IP, TCP 443
- in: front door IP, TCP source port 443 → gateway (the replies)

Details to follow from Network Services.

## Step 2 — The certificate and the key, for `se-litellm`

The certificate is public and safe to commit:

```bash
./frontdoor.sh cert
```

Copy the whole output, from `-----BEGIN CERTIFICATE-----` to
`-----END CERTIFICATE-----`, into a new file
`config/burst-frontdoor-cert.pem` in `se-litellm`.

The API key is a secret. Print it in CloudShell, paste it straight into
GitLab, and nowhere else:

```bash
aws ssm get-parameter --region us-east-2 --name /badgerinfer-burst/vllm-api-key --with-decryption --query Parameter.Value --output text
```

In GitLab: **`se-litellm` > Settings > CI/CD > Variables > Add variable**.

- Key: `BURST_VLLM_API_KEY`
- Value: the key you just printed
- Tick **Protected** and **Masked**.

Then add a matching `BURST_VLLM_API_KEY=${BURST_VLLM_API_KEY}` line to the
`.env` heredoc of the `deploy:vm` job in `.gitlab-ci.yml`, the same as the
`RUNAI_*` variables. The lint job fails without it.

## Step 3 — One-user test

**First, hide test models from everyone else.** Until teams have a model
list, every key can call every model, including this test one. Steps in
[Model scoping](../../docs/admin-gateway-access.md#model-scoping--access-groups):

1. In `se-litellm`, add `access_groups: ["general"]` to the `model_info`
   of every existing model. Merge. Nothing changes for users yet.
2. `python scripts\provision_gateway_keys.py --set-models`, check the dry
   run, then add `--apply`. Every team is now limited to `general`.
3. Give your own team the test group too (if others share your team, make
   yourself a one-person team first):
   `python scripts\provision_gateway_keys.py --set-models <your team> --models general burst-test --overwrite --apply`

Then the test model itself, so real `qwen4-35b-a3b` traffic isn't touched. The
pilot half is capped at one request at a time, so a second request at once
spills to AWS. Add to `model_list` in `config/litellm_config.yaml`:

```yaml
  # Burst test, Dec 2026. Remove after testing.
  # The pilot, capped at 1 request at a time so the next one overflows to AWS.
  - model_name: qwen4-35b-a3b-burst-test
    litellm_params:
      model: <same as the qwen4-35b-a3b block>
      api_base: <same as the qwen4-35b-a3b block>
      api_key: <same as the qwen4-35b-a3b block>
      order: 1
      max_parallel_requests: 1
    model_info:
      access_groups: ["burst-test"]   # only teams given this group can call it
  # AWS, through the burst front door (burst_prototype/ec2 in BadgerInfer).
  - model_name: qwen4-35b-a3b-burst-test
    litellm_params:
      model: hosted_vllm/qwen4-35b-a3b
      api_base: https://<front door IP>/v1
      api_key: os.environ/BURST_VLLM_API_KEY
      # The front door's own certificate (./frontdoor.sh cert); trusted for this model only.
      ssl_verify: <where config/ is mounted in the container>/burst-frontdoor-cert.pem
      order: 2
    model_info:
      access_groups: ["burst-test"]
  # The pilot again, uncapped: overflow AWS can't take waits here.
  - model_name: qwen4-35b-a3b-burst-test
    litellm_params:
      model: <same as the qwen4-35b-a3b block>
      api_base: <same as the qwen4-35b-a3b block>
      api_key: <same as the qwen4-35b-a3b block>
      order: 3
    model_info:
      access_groups: ["burst-test"]
```

For `ssl_verify`, use the path the container sees: find where `config/` is
mounted in the deploy job or compose file. Merge, and wait for the pipeline.

Only teams with the `burst-test` group can call `qwen4-35b-a3b-burst-test` or see it
in `/v1/models`.

**Test with AWS awake.** In CloudShell:

```bash
./frontdoor.sh wake && sleep 480 && ./frontdoor.sh check
```

Wait for `"ready": true`. Then, from PowerShell in your BadgerInfer clone,
with your own gateway key:

```powershell
$env:OPENAI_API_KEY = "<your gateway key>"
```

```powershell
python burst_prototype/gateway/burst_test.py --aws-ip <front door IP>
```

It sends 4 requests at once and labels each answer. Expected: 1 `pilot`
(more if the gateway runs several workers), the rest `AWS`, all `200`.

**Test waking on demand.** Put AWS to sleep, then send overflow every 30 s
for 10 minutes:

```bash
./stop.sh
```

```powershell
python burst_prototype/gateway/burst_test.py --aws-ip <front door IP> --rounds 20 --every 30
```

Expected:

1. The first rounds: all `pilot`, all `200`. The overflow went to AWS,
   found it asleep, came back to the pilot and woke AWS on the way.
2. About 8 minutes in: all but one start coming back `AWS`.

Then:

```bash
./frontdoor.sh events
```

That shows the wake, the zones tried, the cold start and the requests.

**Clean up:** remove the `qwen4-35b-a3b-burst-test` blocks from the config, and
`burst-test` from your team's list. Leave
`BURST_VLLM_API_KEY` and the certificate for production. The GPU server
shuts itself down after 20 idle minutes, or `./stop.sh`.

## Step 4 — Production

In `config/litellm_config.yaml`:

1. To the existing `qwen4-35b-a3b` block, add `order: 1` and
   `max_parallel_requests: 16` (divided by the number of proxy workers).
2. Add the `order: 2` (AWS) and `order: 3` (pilot again) blocks from
   [How it works](#how-it-works).

Keys don't change and users don't change anything.

To turn bursting off, delete the `order: 2` block. Don't take the front
door down while the config still points at it: requests to an address with
nothing behind it hang until they time out before moving on to `order: 3`.

## Watching it

- **What AWS did:** `./frontdoor.sh events` in CloudShell. It shows:
  - wakes, and whether a GPU was free (which zones said no);
  - cold-start time and GPU hours, with approximate cost;
  - requests answered on AWS, and requests refused while it was asleep or
    starting.
- **What the pilot absorbed versus AWS:** the gateway's request logs.
  - Each request's spend-log row records the deployment that answered it.
  - Its `api_base` is the front door's IP for AWS, the pilot's URL
    otherwise.
  - Requests AWS turned away that went back to the pilot show the
    pilot's `api_base`. The front door's `refused` count says how many
    there were.
- **The cost in AWS terms:** **AWS Billing > Cost Explorer** for the burst
  account (it holds nothing else), grouped by the `Project` tag
  (`badgerinfer-burst`), one of UW–Madison's pre-approved cost allocation
  tags. Only the instances and the fixed IP carry it so far (see FINDINGS
  open question 9).

## Not done yet

- **Wake only when the pilot is really busy.** Anything that reaches the
  front door counts as overflow, because only the router can send it there.
  Checking pilot load before launching would also catch a misconfiguration
  that sends normal traffic to AWS.
- **A shorter cooldown** after AWS says "starting", so overflow reaches it
  sooner once it's ready (up to about a minute late now).
- **A campus DNS name and a public certificate** instead of a pinned one,
  if the front door's IP ever has to change.

## LiteLLM references

- [Routing: Deployment Ordering (Priority)](https://docs.litellm.ai/docs/routing)
  covers `order`, and how a failed `order: 1` request moves to `order: 2`.
- On the same page, `max_parallel_requests`: the per-deployment cap. A
  request over it fails at once with a `429` the router treats like any
  other, and it doesn't put the deployment into cooldown.
- On the same page, "When are deployments cooled down?": why the router
  rests the AWS deployment briefly after a `503`.
- [Dynamic rate limiting](https://docs.litellm.ai/docs/proxy/dynamic_rate_limit)
  covers the per-key limiter (`dynamic_rate_limiter_v3`,
  `borrow_idle_capacity`).
- [Fallbacks and reliability](https://docs.litellm.ai/docs/proxy/reliability)
  covers fallbacks to a *different* model name, and why this design
  doesn't use them. A key can only fall back to a model it may call
  directly, and every key can call every model, so a separate burst model
  would be callable by name.
