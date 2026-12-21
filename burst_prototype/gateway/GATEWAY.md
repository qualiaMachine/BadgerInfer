# Burst prototype: the gateway side

How the gateway (LiteLLM, `se-litellm`) sends `qwen4-35b-a3b` overflow to
the [AWS side](../ec2/RUNBOOK.md), why that stays fair across keys, and the
steps to test it and switch it on. Overview and what's left before
production: [README](../README.md).

**Status:** tested on the real gateway (LiteLLM 1.114.0) on Dec 21, 2026
with a hidden test model, `qwen4-35b-a3b-burst-test`: overflow was answered
on AWS. The real `qwen4-35b-a3b` isn't switched over yet (step 4). The
design was first checked against LiteLLM 1.113.4's source and docs and a
local run.

## How it works

AWS goes into the gateway config as **more deployments of
`qwen4-35b-a3b`**, not as a model of its own. Three entries share the name,
tried in `order`:

```yaml
  - model_name: qwen4-35b-a3b        # 1. the pilot, as now, capped
    litellm_params:
      ...                            # unchanged
      tpm: 50000
      order: 1
      max_parallel_requests: 16
  - model_name: qwen4-35b-a3b        # 2. AWS, through the front door
    litellm_params:
      model: hosted_vllm/qwen4-35b-a3b
      api_base: https://<front door IP>/v1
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

What each request does:

1. **The pilot first.** If the pilot has fewer than 16 requests in flight,
   it takes the request. That's every request outside a spike.
2. **Then AWS.** At 16, the gateway turns to entry 2. If the AWS server is
   up, it answers.
3. **Then the pilot's queue.** If AWS is asleep, starting, or found no GPU,
   the front door answers `503` in well under a second and the request goes
   to entry 3: the pilot, uncapped, where it waits as it would today. The
   gateway then skips AWS for about a minute. Those refused requests also
   wake AWS, which is ready about 7 minutes later.

So users get slower answers during a spike, never an error caused by
bursting.

**Nobody can call AWS directly.** It has no name of its own: users ask for
`qwen4-35b-a3b`, `/v1/models` lists it once, and the gateway decides where
it runs. Nor can anyone bypass the gateway: the front door only lets in the
gateway's IP and requires an API key only the gateway has.

**Fairness stays with the per-key limiter.** The limiter decides *whether*
a key's request runs, against the model's capacity; the router then
decides *where*. When the model is busy, each key still gets its share
(12,500 tokens a minute, [rate-limits.md](../../docs/rate-limits.md)). It's
the same model either way, so nobody is better or worse off for landing on
AWS.

**Capacity is the sum of the entries' `tpm`**: 50,000 + 25,000 = 75,000
(entry 3 has no `tpm` and adds nothing). AWS is counted at half its real
speed on purpose, because the config can't change with AWS's state:

- **AWS asleep:** fair shares kick in at about two-thirds of 75,000, which
  is 50,000. That's close to what the pilot alone really does (about
  54,000), so heavy users are held back when they should be.
- **AWS up:** up to 75,000 tokens a minute get through, half again the
  pilot's capacity.

Counting AWS at full speed (100,000) would delay fair shares until about
66,000 while AWS is asleep, which the pilot can't deliver, so heavy users
would crowd out light ones until AWS came up.

**Why 16 parallel requests:** the pilot runs 8 at once (`--max-num-seqs
8`); 16 lets 8 more queue briefly on the pilot before AWS takes the rest.
`max_parallel_requests` is counted per gateway worker. `se-litellm` runs one
(`--num_workers 1` in its Dockerfile); if that ever changes, divide by the
number of workers.

**Why `hosted_vllm/` and not `openai/`** like the other models: in
LiteLLM 1.113.4, `ssl_verify` on an `openai/` model is ignored in favour of
the gateway-wide setting, which would reject the front door's certificate.
`hosted_vllm/` honours it per model and speaks the same OpenAI-compatible
API. Checked against a stand-in server: for the same call both send
identical request bodies (messages, tools, `tool_choice`, `response_format`,
sampling settings, `chat_template_kwargs`, `reasoning_effort`) and return
the same content, reasoning, tool calls and cached-token counts, streaming
or not. Not checked: image inputs.

**Why a pinned certificate:** the front door has its own certificate for
its fixed IP (made by `setup.sh`). The gateway trusts that one certificate
and nothing else, so the connection is encrypted and the gateway knows it's
talking to our front door. A different certificate is refused (tested).

## Step 1: let the gateway in

The front door's firewall needs the gateway's **outbound** IP: the address
its requests come from, which can differ from the address people use to
reach it (campus traffic can leave through a shared NAT address). On the
gateway VM:

```bash
curl -s https://ifconfig.me
```

No shell there? Ask the service team. If it's a shared campus NAT address,
other campus machines can reach the front door too; they still need the API
key.

In CloudShell, with that IP in place of `x.x.x.x`:

```bash
cd ~/BadgerInfer/burst_prototype/ec2 && ./setup.sh --gateway "x.x.x.x/32" && ./frontdoor.sh check
```

It should print `port 443 open to: x.x.x.x/32`. The IP is saved in AWS, not
in this public repo, and reused on later runs.

**Later, on the campus side:** when the gateway moves to the Research
Backbone Network (not yet, Dec 2026), the RBN's ACLs are stateless:
allowing the requests out doesn't let the replies back in. Network Services
will need to add both:

- out: gateway → front door IP, TCP 443
- in: front door IP, TCP source port 443 → gateway

## Step 2: certificate and key in `se-litellm`

**Certificate** (public, safe to commit). In CloudShell:

```bash
./frontdoor.sh cert
```

Copy everything from `-----BEGIN CERTIFICATE-----` to
`-----END CERTIFICATE-----` into a new file
`config/burst-frontdoor-cert.pem` in `se-litellm`, and add to its
`Dockerfile`, after the line that copies the config:

```dockerfile
COPY config/burst-frontdoor-cert.pem /app/burst-frontdoor-cert.pem
```

**API key** (secret). Print it in CloudShell and paste it straight into
GitLab, nowhere else:

```bash
aws ssm get-parameter --region us-east-2 --name /badgerinfer-burst/vllm-api-key --with-decryption --query Parameter.Value --output text
```

In GitLab, **`se-litellm` > Settings > CI/CD > Variables > Add variable**:
key `BURST_VLLM_API_KEY`, the value you printed, **Protected** and
**Masked** ticked. Then add `BURST_VLLM_API_KEY=${BURST_VLLM_API_KEY}` to
the `.env` block written by the `deploy:vm` job in `.gitlab-ci.yml`, next to
the other variables there.

## Step 3: test with one user

Test on a separate, hidden model so real `qwen4-35b-a3b` traffic isn't
touched.

**Hide it.** Teams can only call the access groups on their model list
([Model scoping](../../docs/admin-gateway-access.md#model-scoping--access-groups)).
Every live model is in `general`, and every team's list is `general`, so a
model in a `burst-test` group is invisible to everyone except teams given
that group. Admins with `all-proxy-models` see everything.

**Add the test model** to `model_list` in `config/litellm_config.yaml`. The
same three entries, with the pilot capped at 1 request so a second one at
the same moment overflows:

```yaml
  # Burst test. Remove after testing.
  - model_name: qwen4-35b-a3b-burst-test
    litellm_params:
      model: <same as the qwen4-35b-a3b entry>
      api_base: <same as the qwen4-35b-a3b entry>
      api_key: <same as the qwen4-35b-a3b entry>
      order: 1
      max_parallel_requests: 1
    model_info:
      access_groups: ["burst-test"]
  - model_name: qwen4-35b-a3b-burst-test
    litellm_params:
      model: hosted_vllm/qwen4-35b-a3b
      api_base: https://<front door IP>/v1
      api_key: os.environ/BURST_VLLM_API_KEY
      ssl_verify: /app/burst-frontdoor-cert.pem
      order: 2
    model_info:
      access_groups: ["burst-test"]
  - model_name: qwen4-35b-a3b-burst-test
    litellm_params:
      model: <same as the qwen4-35b-a3b entry>
      api_base: <same as the qwen4-35b-a3b entry>
      api_key: <same as the qwen4-35b-a3b entry>
      order: 3
    model_info:
      access_groups: ["burst-test"]
```

Merge and wait for the pipeline. Unless your team already has
`all-proxy-models`, give it the group, from your BadgerInfer clone:

```powershell
python scripts\provision_gateway_keys.py --set-models <your team> --models general burst-test --overwrite --apply
```

**Test with AWS up.** In CloudShell, launch a GPU server and wait until
it's ready ([RUNBOOK step 4](../ec2/RUNBOOK.md#step-4-test-it)):

```bash
./frontdoor.sh wake && until ./frontdoor.sh check | grep -q '"ready": true'; do sleep 20; done; echo READY
```

Within 20 minutes of `READY` (or it shuts itself down), from PowerShell on
the campus network or GlobalProtect, with your own gateway key:

```powershell
$env:OPENAI_API_KEY = "<your gateway key>"; python burst_prototype\gateway\burst_test.py --aws-ip <front door IP>
```

It sends 4 requests at once and labels who answered each. Expected: 1
`pilot` and 3 `AWS`, all `200`. Dec 21 result: exactly that.

**Test waking on demand.** Put AWS to sleep with `./stop.sh`, then send 4
requests every 30 s for 10 minutes:

```powershell
python burst_prototype\gateway\burst_test.py --aws-ip <front door IP> --rounds 20 --every 30
```

Expected: the first rounds all `pilot`, all `200` (the overflow found AWS
asleep, went back to the pilot, and woke AWS); from about 8 minutes in, 3
of 4 per round on `AWS`. `./frontdoor.sh events` then shows the wake, the
zones tried, the cold start and the requests. Not yet run on the real
gateway; passed in the local run.

**Clean up:** remove the three `qwen4-35b-a3b-burst-test` entries and the
`burst-test` group from your team. Keep the certificate and
`BURST_VLLM_API_KEY`; production uses them.

## Step 4: production

Before this, see [What's left before production](../README.md#whats-left-before-production)
(at least: rotate the key, pin the LiteLLM version).

In `config/litellm_config.yaml`:

1. Add `order: 1` and `max_parallel_requests: 16` to the existing
   `qwen4-35b-a3b` entry.
2. Add entries 2 and 3 from [How it works](#how-it-works), with
   `access_groups: ["general"]` like the first.

Merge. Keys and users don't change anything.

**To turn bursting off**, delete entry 2. Don't take the front door down
while the config still points at it: requests to an address with nothing
behind it hang until they time out before moving on to the pilot.

## Watching it

- **What AWS did:** `./frontdoor.sh events` in CloudShell: wakes, whether a
  GPU was free, cold starts, GPU hours and cost, requests answered on AWS
  and refused while it was asleep or starting.
- **What the pilot kept versus AWS:** the gateway's spend logs. Each row's
  `api_base` is the front door's IP when AWS answered, the pilot's address
  otherwise. Requests AWS refused and the pilot then answered show the
  pilot's address; the front door's refused count says how many.
- **What it cost:** AWS Billing > Cost Explorer for the burst account,
  which holds nothing else. By tag: [README](../README.md#costs).

## Could be better

- **Wake only when the pilot is really busy.** The front door counts
  anything it receives as overflow. Checking the pilot's load before
  launching would also catch a config mistake that sends normal traffic to
  AWS.
- **A shorter cooldown** after AWS says "starting", so overflow reaches it
  sooner once it's ready (up to about a minute late now).
- **A campus DNS name and a public certificate** instead of the pinned one,
  if the front door's IP ever has to change.

## LiteLLM references

- [Routing](https://docs.litellm.ai/docs/routing): `order` (deployment
  priority) and how a failed `order: 1` request moves to `order: 2`;
  `max_parallel_requests`, the per-deployment cap (a request over it fails
  at once with a `429` the router handles like any other, without cooling
  the deployment down); and "When are deployments cooled down?", why the
  router rests AWS briefly after a `503`.
- [Dynamic rate limiting](https://docs.litellm.ai/docs/proxy/dynamic_rate_limit):
  the per-key limiter (`dynamic_rate_limiter_v3`, `borrow_idle_capacity`).
- [Fallbacks](https://docs.litellm.ai/docs/proxy/reliability): fallbacks to
  a *different* model name, and why this design doesn't use them. A key
  can only fall back to a model it's allowed to call directly, so a
  separately named burst model would be callable by name.
