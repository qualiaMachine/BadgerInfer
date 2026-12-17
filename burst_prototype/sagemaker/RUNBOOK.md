# Burst prototype: SageMaker scale-to-zero

> **Superseded by the [EC2 prototype](../ec2/RUNBOOK.md).** In Dec 2026
> SageMaker never got a GPU big enough for this model (every attempt failed
> with `InsufficientInstanceCapacity`). Kept for reference and because the
> EC2 prototype reuses its bucket and image (steps 1–4). Full story:
> [FINDINGS.md](../FINDINGS.md).

Prototype for sending the gateway's overflow to AWS **without changing the
model**. The burst copy runs the pilot's exact `qwen4-35b-a3b`: the same
weights (RadixArk NVFP4 checkpoint, `qwen4-35b-a3b-nvfp4`), the same pinned
vLLM nightly image and the same vLLM arguments.

The hardware differs: 4 NVIDIA L40S (SageMaker `ml.g6e.12xlarge`, or 4 L4
as a fallback) instead of
the pilot's RTX PRO 6000 (`ml.g7e`). AWS had no g7e to give: 5 attempts
across 2 regions and 2 accounts in Dec 2026 all failed, while an L40S came
up in 3 minutes. vLLM runs this checkpoint on L40S through its Marlin
kernels, split across the 4 GPUs (`--tensor-parallel-size 4`, the only
argument that changes). Same model; outputs aren't bit-identical to the
pilot's, as with any change of GPU type. Speed on L40S is measured in step 6.

How traffic flows for the test model group `qwen4-35b-a3b-burst`. The
real `qwen4-35b-a3b` that users call isn't touched:

| Order | Where | What it's for |
|-------|-------|---------------|
| 1 | Pilot Qwen, capped at 2 requests/min | Normal traffic |
| 2 | SageMaker endpoint | Overflow once the cap is hit |
| 3 | Pilot Qwen, no cap | Catches overflow while SageMaker is waking up |

When SageMaker has scaled to zero, the first overflow request fails there,
the gateway moves it to order 3, and that failure wakes SageMaker. A few
minutes later overflow lands on AWS.

## What keeps it from running up a bill

- **Scale to zero.** After about 15–20 idle minutes the endpoint drops to
  0 instances and stops billing for compute.
- **Dead-man's switch.** `03_deploy.sh` schedules deletion of the endpoint
  `LIFETIME_HOURS` (default 4) after you start it. This is armed *before*
  anything that costs money is created. Walk away and it's gone by then.
  `./extend.sh 2` pushes it out 2 hours from now.
- **Nightly backstop.** Every night at 2:00 Central the endpoint is deleted,
  even if you kept extending.
- **Failed deploy cleans up.** If any step of `03_deploy.sh` fails, it runs
  `teardown.sh` so a half-built endpoint never sits there.
- **Budget email.** Alerts at 50% and 100% of a monthly amount. Budgets lag
  by hours, so this is for slow leaks.
- **Max 1 instance.** $5.75–18.83/hour on demand in Ohio depending on
  which fallback size AWS gives you ($13.12 for the first choice), so a
  4-hour session costs at most about $75 if it never idles. Set `BUDGET_USD` with that in mind.

Run `./teardown.sh` when you're done for the day anyway. `./status.sh`
shows what exists and when it will be deleted.

## Before you start

- **The 60-second limit is the go/no-go.** AWS says SageMaker containers
  must answer within 60 seconds. Qwen4 writes about 160 tokens/s on the
  pilot, likely less on L40S, so any answer over about 6,000-10,000 tokens, reasoning included, takes longer than
  that. Long agent turns do. Step 6 tests it straight away,
  non-streamed and streamed. If both get cut off, stop there and run
  `./destroy_all.sh`: SageMaker can't carry this traffic no matter what the
  gateway does.
- The gateway VM has to reach `runtime.sagemaker.<region>.amazonaws.com`
  on 443.
- Gateway keys aren't scoped by model, so any key can call
  `qwen4-35b-a3b-burst`. Nobody knows it exists, and the dead-man's switch
  caps the cost, but don't announce it.

---

## Step 1 — Request GPU quota (one time, takes hours to days)

1. Log in to the AWS console with the funded account.
2. Pick the region in the top bar. `us-east-2` (Ohio) is the default in
   `burst.env`, and L40S capacity was easy to get there in Dec 2026.
3. Go to **Service Quotas > AWS services > Amazon SageMaker**.
4. Search **`g6`** and look at the **`for endpoint usage`** rows for
   `ml.g6e.12xlarge`, `ml.g6.12xlarge`, `ml.g6e.24xlarge` and
   `ml.g6.24xlarge`. Any that show 0: click **Request increase at account
   level** and ask for **1**.

   The deploy tries them in that order when AWS is out of capacity. All have
   4 GPUs: L40S (g6e, $13.12/h in Ohio) or the slower, cheaper L4 (g6,
   $5.75/h). The list and the reasoning are in `INSTANCE_TYPES` in
   `burst.env`. `./status.sh` shows which one you got.

Keep going with steps 2–5 while you wait. Step 5 needs the quota.

## Step 2 — Open CloudShell and get the scripts

1. In the AWS console, click the **CloudShell** icon (a `>_` box) in the
   top bar. Same region as step 1.
2. In CloudShell:

```bash
git clone https://github.com/qualiaMachine/BadgerInfer.git
```

```bash
cd BadgerInfer/burst_prototype/sagemaker
```

3. Edit the settings. Change `REGION` if needed, and set `ALERT_EMAIL`
   and `BUDGET_USD`:

```bash
nano burst.env
```

All later AWS commands run from this folder in CloudShell. If CloudShell
times out, reopen it and `cd ~/BadgerInfer/burst_prototype/sagemaker`.

## Step 3 — Budget, IAM, bucket, image (one time)

```bash
./00_budget.sh
```

Confirm the subscription email AWS sends you.

```bash
./01_iam.sh
```

This creates the S3 bucket, the ECR repo, four roles and the nightly
backstop. Each permission is limited to these named resources.

The UW AWS organization blocks creating IAM users, so there are no
long-lived access keys. The uploader and gateway are roles instead, and
`./creds.sh` hands out 1-hour credentials for them when needed.

```bash
./02_image.sh
```

Copies the pinned `vllm/vllm-openai:nightly-c6a0f55…` image (amd64) into ECR, then changes only its
entrypoint so it starts the way SageMaker expects. The layers aren't
rebuilt. Takes about 5–10 minutes. Check that the printed "Original
entrypoint" starts with `vllm`.

If you ran this step before for qwen3.8, run `./01_iam.sh` and
`./02_image.sh` again anyway: the permissions name the new endpoint and
weights folder, and the image is different. Both are safe to re-run.

## Step 4 — Copy the weights from the cluster to S3 (one time)

The weights go from the shared-models PVC, so S3 gets exactly what the pilot
serves.

**4a. Get 1-hour upload credentials.** In CloudShell:

```bash
./creds.sh uploader
```

Keep this output on screen; you paste it in 4c. Do 4b and 4c within the
hour. If they expire, run it again and paste the new lines.

**4b. Start an upload workspace on the cluster.** In PowerShell on your
computer:

```powershell
cd $HOME\runai
```

```powershell
.\runai-cli-amd64.exe login
```

```powershell
.\runai-cli-amd64.exe workspace submit burst-upload -p shared-models -i amazon/aws-cli:latest --existing-pvc claimname=shared-model-repository-project-3w4iu,path=/mnt/shared-models --command -- sleep infinity
```

Wait until it shows Running:

```powershell
.\runai-cli-amd64.exe workspace list -p shared-models
```

Open a shell in it:

```powershell
.\runai-cli-amd64.exe workspace bash burst-upload -p shared-models
```

**4c. Upload.** In that shell, paste the lines `./creds.sh uploader`
printed in 4a, from `export AWS_ACCESS_KEY_ID=` through `BUCKET=`. Then:

```bash
ls /mnt/shared-models/qwen4-35b-a3b-nvfp4
```

```bash
aws s3 sync /mnt/shared-models/qwen4-35b-a3b-nvfp4 s3://$BUCKET/qwen4-35b-a3b-nvfp4/
```

**4d. Check the sizes match.** Both numbers should be the same:

```bash
du -sb /mnt/shared-models/qwen4-35b-a3b-nvfp4
```

```bash
aws s3 ls s3://$BUCKET/qwen4-35b-a3b-nvfp4/ --recursive --summarize | tail -2
```

Type `exit`, then delete the workspace:

```powershell
.\runai-cli-amd64.exe workspace delete burst-upload -p shared-models
```

The upload credentials expire on their own within the hour. Nothing to
delete.

## Step 5 — Start the endpoint (each test session)

Needs the quota from step 1. In CloudShell:

```bash
./03_deploy.sh
```

Takes about 20–30 minutes: endpoint, weight download, vLLM startup. It
prints the dead-man's switch time first. When it finishes it shows
`./status.sh` with 1 instance and 1 copy.

`./status.sh` shows which size AWS gave you on the "running on" line.

If it fails, it prints AWS's reason and tears itself down.
`InsufficientInstanceCapacity` means AWS had none of the sizes free in this
region. Try again later, or switch regions (below). The vLLM log is in
**CloudWatch > Log groups > `/aws/sagemaker/InferenceComponents/badgerinfer-burst-qwen4-ic`**.

### Out of capacity: switch regions

Stay in the CloudShell you already use. `REGION` in `burst.env` decides
where everything goes, not the console's region. Check the new region has
endpoint quota for `INSTANCE_TYPES` first (step 1). Then, e.g. for Oregon:

```bash
sed -i 's/^REGION=.*/REGION=us-west-2/' burst.env && ./01_iam.sh && ./02_image.sh && aws s3 sync s3://badgerinfer-burst-$(aws sts get-caller-identity --query Account --output text)-us-east-2/qwen4-35b-a3b-nvfp4/ s3://badgerinfer-burst-$(aws sts get-caller-identity --query Account --output text)-us-west-2/qwen4-35b-a3b-nvfp4/ --source-region us-east-2 --region us-west-2 && ./03_deploy.sh
```

That creates the bucket, image repo, nightly backstop and scheduler group
in the new region, copies the image and the weights there (AWS-to-AWS, no
re-upload from the cluster; about $1 in transfer, plus about $2/month to
keep), and deploys. The roles cover every region, so the old one still
works: set `REGION` back to use it. Every script, including `status.sh`
and `teardown.sh`, acts on the region in `burst.env` only.

If every region keeps failing, check the account can get *any* GPU:
`./probe.sh ml.g6e.2xlarge` asks for one common GPU with no model attached
and tears itself down. If that works, the instance types in `INSTANCE_TYPES`
are just scarce right now; if it fails too, ask AWS support about the
account. (`./probe.sh ml.g6e.12xlarge` checks the real type the same way.)

Every step is safe to re-run if CloudShell logs you out partway.
`destroy_all.sh` removes one region's bucket and image repo at a time: run
it once per region you used.

## Step 6 — Test the endpoint directly (go/no-go)

```bash
./test_direct.sh
```

Should print a short answer and `finish: "stop"`.

Then the 60-second test. This asks for a long answer, up to 16,000
tokens, which takes well over 60 seconds. Note the speed it reports: this is
the first measurement of this model on L40S.

```bash
./test_direct.sh long
```

```bash
./test_direct.sh stream
```

Write down for each: did it finish, how long it took, and any error text.
If both fail near 60 seconds, stop here and run `./teardown.sh`. The
prototype has answered its main question.

## Step 7 — Test the cold start directly

Force it to zero copies instead of waiting 20 minutes:

```bash
aws sagemaker update-inference-component-runtime-config --inference-component-name badgerinfer-burst-qwen4-ic --desired-runtime-config CopyCount=0
```

Wait until `./status.sh` shows 0 copies (a minute or two), then:

```bash
./test_direct.sh
```

Write down the exact error. That's what the gateway will see during a cold
start. This request also sets off the wake alarm. Run `./status.sh` every
minute or two and note how long until copies is 1 again and
`./test_direct.sh` answers. That's the cold-start time.

## Step 8 — Gateway credentials for GitLab

In CloudShell:

```bash
./creds.sh gateway
```

In the `se-litellm` GitLab project, **Settings > CI/CD > Variables > Add
variable**. Add each value it printed as **Protected** and **Masked**:

| Key | Value |
|-----|-------|
| `BURST_AWS_ACCESS_KEY_ID` | from `creds.sh` |
| `BURST_AWS_SECRET_ACCESS_KEY` | from `creds.sh` |
| `BURST_AWS_SESSION_TOKEN` | from `creds.sh` |
| `BURST_AWS_REGION_NAME` | the `REGION` from `burst.env` (`creds.sh` prints it) |

These can only invoke this one endpoint, and they **expire after 1
hour**. After that the gateway's SageMaker requests fail, and overflow
goes back to the pilot (order 3), so users aren't affected. For another
hour of testing, run `./creds.sh gateway` again, update the first three
variables, and re-run the pipeline's deploy job. Step 9 only needs doing
once.

1 hour is fine for a test, not for real use. A permanent setup needs
credentials the gateway VM can refresh by itself (IAM Roles Anywhere, set
up on the VM), or an exception from the AWS organization admins.

## Step 9 — Gateway config (merge request on `se-litellm`)

**`.gitlab-ci.yml`**, in the `deploy:vm` `.env` heredoc, add:

```
      BURST_AWS_ACCESS_KEY_ID=${BURST_AWS_ACCESS_KEY_ID}
      BURST_AWS_SECRET_ACCESS_KEY=${BURST_AWS_SECRET_ACCESS_KEY}
      BURST_AWS_SESSION_TOKEN=${BURST_AWS_SESSION_TOKEN}
      BURST_AWS_REGION_NAME=${BURST_AWS_REGION_NAME}
```

**`config/litellm_config.yaml`**, under `model_list`. For orders 1 and 3,
copy the `model`, `api_base` and `api_key` lines from your existing
`qwen4-35b-a3b` entry. Don't copy its `tpm` line:

```yaml
  # Burst prototype. Remove when the test is over.
  - model_name: qwen4-35b-a3b-burst
    litellm_params:
      model: openai/qwen4-35b-a3b
      api_base: <same as qwen4-35b-a3b>
      api_key: <same as qwen4-35b-a3b>
      rpm: 2          # low on purpose, so the test overflows
      order: 1
    model_info:
      id: burst-local-capped
  - model_name: qwen4-35b-a3b-burst
    litellm_params:
      model: sagemaker_chat/badgerinfer-burst-qwen4
      model_id: badgerinfer-burst-qwen4-ic     # inference component
      hf_model_name: qwen4-35b-a3b             # sent to vLLM as the model name
      aws_access_key_id: os.environ/BURST_AWS_ACCESS_KEY_ID
      aws_secret_access_key: os.environ/BURST_AWS_SECRET_ACCESS_KEY
      aws_session_token: os.environ/BURST_AWS_SESSION_TOKEN
      aws_region_name: os.environ/BURST_AWS_REGION_NAME
      order: 2
    model_info:
      id: burst-sagemaker
  - model_name: qwen4-35b-a3b-burst
    litellm_params:
      model: openai/qwen4-35b-a3b
      api_base: <same as qwen4-35b-a3b>
      api_key: <same as qwen4-35b-a3b>
      order: 3
    model_info:
      id: burst-local-overflow
```

In `router_settings`, add these two lines under the existing ones:

```yaml
  enable_pre_call_checks: true   # makes the rpm cap a hard limit
  fallbacks: [{"qwen4-35b-a3b-burst": ["qwen4-35b-a3b"]}]
```

`enable_pre_call_checks` applies to every model. It skips a deployment
that's over its `rpm` or its context window. In LiteLLM's older code it
doesn't check `tpm`, so Qwen4's `tpm: 50000` shouldn't turn into a hard cap
for everyone. The current version is compiled and can't be read, so step
10 checks it: normal `qwen4-35b-a3b` has to keep working.

The per-key rate limits don't affect the test. Keys have a share for
`qwen4-35b-a3b`, not for `qwen4-35b-a3b-burst`.

Merge, wait for the pipeline, then check health as usual (all models
healthy, including the three burst entries).

## Step 10 — Test bursting through the gateway

From PowerShell on campus or GlobalProtect. `$k` is any gateway key.

```powershell
$k = op read "op://<vault>/<item>/credential"
```

```powershell
$body = @{ model = "qwen4-35b-a3b-burst"; max_tokens = 500; messages = @(@{ role = "user"; content = "Say hello in five words." }) } | ConvertTo-Json -Depth 5
```

```powershell
1..6 | ForEach-Object {
  $t = Measure-Command { $r = Invoke-WebRequest -UseBasicParsing -Method Post -ContentType 'application/json' -Body $body -Uri https://llm-gw01.doit.wisc.edu/v1/chat/completions -Headers @{ Authorization = "Bearer $k" } }
  "{0}  {1}  {2:N1}s" -f $_, $r.Headers['x-litellm-model-id'], $t.TotalSeconds
}
```

What to expect:

- **SageMaker awake:** requests 1–2 show `burst-local-capped`, 3–6 show
  `burst-sagemaker`.
- **SageMaker at zero:** 3–6 show `burst-local-overflow`, and SageMaker
  starts waking. Re-run the loop every few minutes; once it's awake, 3–6
  show `burst-sagemaker`.

Also check in the LiteLLM UI (**Logs**) that the SageMaker requests are
attributed to your key.

Then check normal Qwen4 still works with the pre-call checks turned on:

```powershell
$body2 = @{ model = "qwen4-35b-a3b"; max_tokens = 500; messages = @(@{ role = "user"; content = "Say hello in five words." }) } | ConvertTo-Json -Depth 5
```

```powershell
(Invoke-RestMethod -Method Post -ContentType 'application/json' -Body $body2 -Uri https://llm-gw01.doit.wisc.edu/v1/chat/completions -Headers @{ Authorization = "Bearer $k" }).choices[0].message.content
```

If that fails with "No deployments available", take
`enable_pre_call_checks` out of the config right away and merge. Real
users are affected.

## Step 11 — Confirm it goes back to zero

Stop sending requests. Run `./status.sh` every 5 minutes. Copies should
drop to 0 after about 15–20 minutes, and instances to 0 a few minutes after
that. Note the times.

## Step 12 — Done

For the day:

```bash
./teardown.sh
```

Next session, start again at step 5.

End of the prototype:

```bash
./destroy_all.sh
```

Then delete the `BURST_*` GitLab variables and revert the gateway MR.

## What to write down

| Question | Answer |
|----------|--------|
| Long answer, not streamed: finished? time? | |
| Long answer, streamed: finished? time? | |
| Error at zero copies | |
| Cold start: request to first answer from SageMaker | |
| Gateway: overflow went to SageMaker when awake? | |
| Gateway: overflow went to local while waking? | |
| Idle to 0 instances | |
| Cost for the session (Billing, next day) | |

## Files

| File | Runs | What it does |
|------|------|--------------|
| `burst.env` | — | Settings. No secrets. |
| `00_budget.sh` | once | Monthly cost budget with email alerts |
| `01_iam.sh` | once | Bucket, ECR repo, roles, nightly backstop |
| `creds.sh` | as needed | 1-hour credentials for the uploader or gateway role |
| `02_image.sh` | once | vLLM image into ECR with a SageMaker entrypoint |
| `03_deploy.sh` | each session | Arms the dead-man's switch, then starts the endpoint |
| `test_direct.sh` | testing | Calls the endpoint without the gateway |
| `status.sh` | any time | What exists and when it gets deleted |
| `probe.sh` | troubleshooting | Asks for one instance of a type with no model, to check capacity |
| `extend.sh` | as needed | Pushes the dead-man's switch out |
| `teardown.sh` | end of session | Deletes everything that bills by the hour |
| `destroy_all.sh` | end of prototype | Deletes everything, IAM and budget included |
