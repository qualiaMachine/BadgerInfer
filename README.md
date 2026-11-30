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

## Getting a key

Fill in the [BadgerInfer access form](https://forms.gle/vkcLzApNrX7KbkTP9).
It asks which group or project you're with, so your usage lands under
the right team, and your NetID, so the firewall rule can be updated.
Keys are for UW-Madison NetIDs and require the campus VPN.

The key arrives as a **1Password share link** — that's the only way keys
go out here. The link is locked to your `@wisc.edu` address and expires.
If it has expired or you lose it, request another.

You call the models over HTTP from your own laptop, notebook, or server.
You don't need a Run:ai account, and you never log into the cluster.

## What's hosted

The gateway is at **`https://llm-gw01.doit.wisc.edu/v1`** and speaks the
OpenAI API, so any client that lets you set a base URL works unmodified:
the `openai` Python package, `httr2` in R, LangChain, LlamaIndex, curl,
Postman.

| Model | Type | Availability | Use it for |
|-------|------|-------------|-----------|
| `qwen3.8-27b` | chat | always on | General text: writing, reasoning, code, summarization |
| `churro-3b` | chat + vision | **wakes on demand** | OCR of historical documents and handwriting; send page images |
| `qwen3-vl-embedding-8b` | embeddings | **wakes on demand** | 4096-dim vectors for search / RAG; handles text and images |

**"Wakes on demand" means your first call can take a few minutes.** The
pilot has two GPUs: one is dedicated to `qwen3.8-27b`, and everything
else shares the second and releases it when idle. If you're the first
person to prompt a sleeping model in a while, your request starts it up
and waits — usually a minute or two, sometimes longer. The connection is
held open and nothing is lost; it just sits there.

So: **use a client timeout of 300 seconds** (the examples
below do) —
a 30- or 60-second default gives up mid-startup and looks like a
failure. A slow first call isn't a fault; if the second comes back
quickly, that was a cold start. Models stay warm for a few minutes after
the last request, so you won't hit this repeatedly during active work,
but it's worth sending a throwaway request a few minutes before a demo.

That's the catalogue as of September 2026. It changes: check this page for
the latest, or once you're connected, run the command under
[Listing models](#listing-models) to see exactly what your key can call.
Want a model that isn't hosted? Email Chris at
[endemann@wisc.edu](mailto:endemann@wisc.edu).

Hardware today: one Dell PowerEdge node with two NVIDIA RTX PRO 6000
Blackwell GPUs (96 GB each), scheduled by Run:ai. A Phase 1 expansion
onto NVLinked B300 nodes is proposed.

> **A key gets you these models, not the cluster.** Training and
> fine-tuning belong on
> [CHTC](https://chtc.cs.wisc.edu/uw-research-computing/gpu-jobs), not
> here. Running your own model or getting a GPU workspace on this
> cluster is a separate request, and GPU time isn't guaranteed — see
> [Scope](#scope). Interactive notebook sessions on shared GPUs go
> through BadgerCompute.

## First-time setup

### Step 1 — Save your key in 1Password

>If you don't already have 1Password, you will need to request an
>account and download the desktop app. Request the account at 
><https://profile.wisc.edu/doit-services> (1Password under Eligible Services → Request Activation).
>For instructions on downloading the desktop app, see <https://kb.wisc.edu/security/144301#install>.

Once you have 1Password set up, go to the email you were sent, follow the **1Password share link**,
and save the shared key. For details on this step, see [KB 144574](https://kb.wisc.edu/security/144574).
This makes the key yours. Don't paste the key into a file, a notebook, or a chat
message — it identifies you, and everything you run is recorded against it.

### Step 2 — Install the 1Password command-line tool (CLI)

From here on you'll run commands in a terminal. On Windows, use
**PowerShell**, not Git Bash, which 1Password doesn't work reliably
with. On macOS and Linux, use the default terminal (bash or zsh).
Commands are given for both.

The **1Password CLI** reads the key from your vault, ensuring the private
credential never appears in your shell history or code. It's called using the command `op`.

**First**, install the CLI in your shell:

```powershell
# Windows
winget install AgileBits.1Password.CLI
```

```bash
# macOS
brew install 1password-cli
```

Full instructions, including Linux:
<https://developer.1password.com/docs/cli/get-started/>

**Second**, enable the desktop integration. In the **1Password desktop app**,
go to **Settings → Developer → "Integrate with 1Password CLI"**, then quit and reopen the app.
This lets `op` unlock through the app instead of asking for a password.

### Step 3 — Connect to the GlobalProtect VPN

This is mandatory even if you're already on campus wifi.
If you don't have the vpn set up yet, find instructions here:
<https://kb.wisc.edu/ns/90370>.

The VPN alone isn't enough: your NetID also has to be added to the
gateway's firewall rule. That's arranged when you request a key, but it's
a manual step with a lead time. If you're on the VPN and still get
`Unable to connect to the remote server`, the rule probably isn't in
place yet — email Chris.

### Step 4 — Log in to 1Password in the shell

Run the following code chunk. The first line will unlock 1Password.
With the desktop integration on it may print nothing and returns immediately —
that's fine. The second line, `op whoami`, is the check to ensure the login
was successful. It should print your account and email; if it says *"account is not signed in"*,
see [`op` won't sign in](#op-wont-sign-in) under Troubleshooting.

```
op signin
op whoami
```

### Step 5 — Find your key's path and test it

This step finds the `op://` path to your key in 1Password and checks
that it works. [Starting JupyterLab](#step-1--start-jupyterlab-with-your-key) needs that path. It also loads the key into this
terminal, which the commands under
[Additional Information](#additional-information) use.
(If you used the [hand-entry workaround](#op-wont-sign-in) instead, skip this step.)

Your item's path is determined by how it is saved in your 1Password.
It will start with `op://`, followed by the name of the vault. If you get
1Password through the University of Wisconsin and haven't customized your set-up,
the vault name is likely `Employee`, but you can check by looking at the Vault tab on the left-hand
menu of 1Password. Then give the name of the item, followed by `credential`. A complete
path might read something like: "op://Employee/BadgerInfer/credential". In the following code,
replace `Your Pathway` with your item's actual path.

```powershell
# PowerShell
$env:OPENAI_API_KEY = op read "Your Pathway"
```

```bash
# bash / zsh
export OPENAI_API_KEY=$(op read 'Your Pathway')
```

To confirm the key is set, ask your shell to print the first few characters:

```powershell
$env:OPENAI_API_KEY.Substring(0,6)     # PowerShell
```

```bash
echo ${OPENAI_API_KEY:0:6}             # bash / zsh
```

An error or blank line means it isn't set. Don't put the key in your
code.

## Set up your coding environment

> **Using R?** This section is for Python in JupyterLab. Follow
> the [R quickstart](docs/gateway-quickstart-R.md) instead. Any other
> OpenAI-compatible client works too: point it at
> `https://llm-gw01.doit.wisc.edu/v1`, give it `OPENAI_API_KEY`, and set
> a 300-second timeout.

### Step 1 — Start JupyterLab with your key

**Why load the key again?** The last setup step put the key into your
terminal only. JupyterLab needs it too, every time it starts. Instead of
repeating that step each time, you save the key's `op://` path (not the
key itself) in a small file once. Then `op run` fetches the key from
1Password whenever it launches JupyterLab.

**1a. Once per project: go to your project folder.** In the terminal,
`cd` to the folder you want to work in.

**1b. Once per project: create a `jupyter.env` file.** It holds the
path to your key, not the key itself, so it's safe to keep next to your
code. Create and open it:

```powershell
# PowerShell
notepad jupyter.env
```

```bash
# bash / zsh
nano jupyter.env
```

Put this one line in it, using the same path you tested in
[setup Step 5](#step-5--find-your-keys-path-and-test-it):

```
OPENAI_API_KEY=op://<vault>/<your item>/credential
```

Save and close the file.

**1c. Every time: connect to the VPN, then start JupyterLab through
`op run`.** Run this from your project folder. It's the launch command
from now on:

```powershell
# PowerShell
op run --env-file=.\jupyter.env -- jupyter lab
```

```bash
# bash / zsh
op run --env-file=./jupyter.env -- jupyter lab
```
JupyterLab should open with your key loaded. `op run` fetches it from
1Password and hands it to JupyterLab as the `OPENAI_API_KEY`
environment variable. Python code can read that variable, and the
`openai` package picks it up on its own.

> **Used the [hand-entry workaround](#op-wont-sign-in) because `op` wouldn't sign
> in?** Skip the `jupyter.env` file. Run plain `jupyter lab` from the
> same shell window where you entered the key. Programs started from a
> terminal inherit its environment variables, so JupyterLab gets
> `OPENAI_API_KEY` that way. If you've closed that window, enter the key
> again first.

**1d. Check that JupyterLab has the key.** In JupyterLab, open a new
notebook (**File → New → Notebook**, Python 3 kernel) and run this in
the first cell:

```python
import os
key = os.environ.get("OPENAI_API_KEY", "")
print("Key loaded" if key.startswith("sk-") else "OPENAI_API_KEY is not set")
```

It reports only whether the key is there, so nothing from the key ends
up saved in your notebook. If it says the key is not set, close
JupyterLab and start it again with the 1c command.

### Step 2 — Talk to BadgerInfer models

Keep working in the notebook from Step 1d. First, install the `openai`
package. You only need to do this once:

```python
%pip install openai  # skip if openai is already installed
```

Then create a client that points at BadgerInfer. Run this cell each
time you open or restart the notebook. It reads your key from the
`OPENAI_API_KEY` environment variable on its own, so the key never
appears in your code:

```python
from openai import OpenAI

client = OpenAI(base_url="https://llm-gw01.doit.wisc.edu/v1", timeout=300)
```

#### API basics

New to the OpenAI-style chat API? Four things explain the examples
below. Skip ahead if you've used it before.

**Messages and roles.** Every request sends a list of messages. Each
message has a `role`, which says who it's from, and its `content`, which
is the text:

- **`system`** is from you, the developer. It sets instructions for the
  whole conversation, like tone or output format. It's optional and
  goes first.
- **`user`** is the person asking. It holds the question or request.
- **`assistant`** is the model itself. You don't normally write these.
  When you ask a follow-up, you copy the model's earlier answer back in
  with this role, so it can see what it already said.

Here's a conversation as the API sees it, with one earlier answer from
the model:

```python
messages = [
    {"role": "system", "content": "You are a concise assistant."},
    {"role": "user", "content": "Explain PCA in two sentences."},
    {"role": "assistant", "content": "PCA finds the directions of greatest variance..."},  # the model's earlier answer
    {"role": "user", "content": "Now give an example with gene expression data."},
]
```

**No memory between calls.** Each call starts from scratch, which is
why the `assistant` message is needed. To ask a follow-up, add the
model's reply and your next question to the list, and send the whole
thing again. In code:

```python
messages = [{"role": "user", "content": "Explain PCA in two sentences."}]
resp = client.chat.completions.create(model="qwen3.8-27b", messages=messages)
reply = resp.choices[0].message.content

messages.append({"role": "assistant", "content": reply})
messages.append({"role": "user", "content": "Now give an example with gene expression data."})
resp = client.chat.completions.create(model="qwen3.8-27b", messages=messages)
print(resp.choices[0].message.content)
```

The whole history counts toward the model's context length and your
token usage, so very long conversations get slower.

**Reading the response.** The answer is at
`resp.choices[0].message.content`. `choices` is a list because the API
can return several alternative answers, and you get one by default.
`resp.usage` reports how many tokens you sent and received.

**Two settings worth knowing**, passed alongside `model` and `messages`:

- `temperature`: low, like `0`, for consistent answers such as data
  extraction. Higher, like `0.8`, for more varied, creative output.
- `max_tokens`: caps the length of the reply. If an answer stops
  mid-sentence, this limit is the likely cause, and
  `resp.choices[0].finish_reason` reads `"length"`.

Everything else is in OpenAI's
[chat API reference](https://platform.openai.com/docs/api-reference/chat).
Not every option there is supported by every hosted model.

#### Examples

Now you are ready to start querying the BadgerInfer models! Below are a few 
pieces of code that will do that, depending on how you want to communicate
and what data you're working with. The content variables here are examples only;
change them to ask the models what you want to know. Also, change the model variable 
to query the model you're looking for.

**A. Default approach**
```python
resp = client.chat.completions.create(
    model="qwen3.8-27b",
    messages=[
        {"role": "system", "content": "You are a concise assistant."},
        {"role": "user", "content": "Explain PCA in two sentences."},
    ],
)
print(resp.choices[0].message.content)
```

**B. Streaming**, so long answers appear as they're generated:

```python
stream = client.chat.completions.create(
    model="qwen3.8-27b",
    messages=[{"role": "user", "content": "Write a haiku about badgers."}],
    stream=True,
)
for chunk in stream:
    if chunk.choices[0].delta.content:
        print(chunk.choices[0].delta.content, end="", flush=True)
```

**C. Embeddings** — one call, many texts:

```python
texts = ["the mitochondria is the powerhouse", "badgers dig burrows"]
resp = client.embeddings.create(model="qwen3-vl-embedding-8b", input=texts)
vectors = [d.embedding for d in resp.data]
print(len(vectors), "vectors of", len(vectors[0]), "dimensions")
```

**D. Images** (CHURRO for document OCR) — images go inline as base64:

```python
import base64

with open("scan.png", "rb") as f:
    b64 = base64.b64encode(f.read()).decode()

resp = client.chat.completions.create(
    model="churro-3b",
    messages=[{"role": "user", "content": [
        {"type": "text", "text": "Transcribe this page."},
        {"type": "image_url",
         "image_url": {"url": f"data:image/png;base64,{b64}"}},
    ]}],
)
print(resp.choices[0].message.content)
```

# Additional Information

## Listing models

The table at the top is a snapshot. To see exactly what your key can call:

```powershell
# PowerShell
(Invoke-RestMethod https://llm-gw01.doit.wisc.edu/v1/models `
   -Headers @{ Authorization = "Bearer $env:OPENAI_API_KEY" }).data.id
```

```bash
# bash / zsh
curl -s https://llm-gw01.doit.wisc.edu/v1/models \
  -H "Authorization: Bearer $OPENAI_API_KEY"
```

## Use the gateway URL, not model hostnames

You may come across a direct model hostname ending in
`deepthought.doit.wisc.edu`. **Don't use it.** Those answer without a key,
so calls that bypass the gateway don't appear in usage reporting. Use
`https://llm-gw01.doit.wisc.edu/v1` for everything.

## Check your own usage

Your key can query itself:

```powershell
# PowerShell
Invoke-RestMethod https://llm-gw01.doit.wisc.edu/key/info `
  -Headers @{ Authorization = "Bearer $env:OPENAI_API_KEY" }
```

```bash
# bash / zsh
curl -s https://llm-gw01.doit.wisc.edu/key/info \
  -H "Authorization: Bearer $OPENAI_API_KEY"
```

That shows your key's limits and what it's spent so far.

## Troubleshooting

| What you see | What it usually means |
|---|---|
| `op whoami` says *account is not signed in* | See [`op` won't sign in](#op-wont-sign-in) below |
| Hang, or `Unable to connect to the remote server` | Not on GlobalProtect, or your NetID isn't in the firewall rule yet — see [setup Step 3](#step-3--connect-to-the-globalprotect-vpn) |
| `Malformed API Key ... Ensure Key has 'Bearer ' prefix` | Your key never made it into the header. In PowerShell, check you wrote `$env:OPENAI_API_KEY` and not `$OPENAI_API_KEY`, and that any `$headers` variable was built *after* setting it — it captures the value at assignment. In Python, restart the process after setting the variable |
| `Cannot bind parameter 'Headers'` or `A drive with the name 'https' does not exist` | You ran a bash `curl` command in PowerShell, where `curl` aliases `Invoke-WebRequest`. Use `Invoke-RestMethod`, or `curl.exe` |
| `Invalid proxy key` / 401 | Wrong key, or it expired — ask for a new share link |
| `404 ... Model Group=...` | Model name typo, or it was removed. Re-check `/v1/models` |
| Timeout on the first call | Cold start — raise your client timeout to 300s and retry |
| 429 | Rate limited. Back off and retry; if it's persistent, ask for a higher limit |

Lost your key? Request a replacement through the
[access form](https://forms.gle/vkcLzApNrX7KbkTP9). Anything else:
contact Chris with the model name and the exact error text.

### `op` won't sign in

Try these first. They fix almost every case:

- In the 1Password desktop app, turn on **Settings → Developer →
  "Integrate with 1Password CLI"**, then quit and reopen the app.
- On Windows, use PowerShell, not Git Bash.
- Run `op signin` again, then `op whoami`.

Still stuck? Email Chris before working around it.

<details>
<summary><b>Last resort, bad practice: entering the key by hand.</b> Only if the steps above failed and Chris can't help. Click to expand.</summary>

<br>

This is a workaround, not a supported setup. The key leaves 1Password,
so nothing protects it once it's in your shell. **Never** type it into a
command like `export OPENAI_API_KEY="sk-..."` — that writes the key in
plain text to your shell's history file, where it stays.

If you have no other option, use a hidden prompt so the key is neither
shown nor saved to history. Copy the key from the item's "credential"
field in the 1Password app, run the line for your shell, paste at the
prompt, and press Enter:

```powershell
# LAST RESORT ONLY. PowerShell 7+
$env:OPENAI_API_KEY = Read-Host -MaskInput "Key"
```

```powershell
# LAST RESORT ONLY. Windows PowerShell 5.1 (the version that ships with Windows)
$env:OPENAI_API_KEY = [System.Net.NetworkCredential]::new("", (Read-Host -AsSecureString "Key")).Password
```

```bash
# LAST RESORT ONLY. bash / zsh; waits silently for the paste
read -rs OPENAI_API_KEY && export OPENAI_API_KEY
```

The key lasts only as long as that shell window. Skip setup Step 5, and
start your editor from that same window.

</details>

## Scope

A gateway key lets you **call** the models in the catalogue. It doesn't
give you a Run:ai account, a GPU, storage on the cluster, or the ability
to host your own model.

**Training and fine-tuning go to CHTC.** The gateway is for inference.
If you need GPUs to train or fine-tune a model, submit the job to
[CHTC's GPU pool](https://chtc.cs.wisc.edu/uw-research-computing/gpu-jobs)
(HTCondor, 1–4 GPUs per job, no BadgerInfer account needed). The
[GPU Lab](https://chtc.cs.wisc.edu/uw-research-computing/gpu-lab) page
covers what's available and how to request it. If you've fine-tuned a
model on CHTC and want it served through the gateway, ask Chris.

**Cluster access is available on request, not by default.** If you want
to run something the gateway can't do and CHTC doesn't fit, talk to
Chris. The pilot has two RTX Pro 6000s (96 GB each) for at least the next
six months, and the shared endpoints already live on them, so GPU time
for your own workload can't be promised.

**Asking for another model is fine.** It's a config change plus a
pipeline deploy on our side, not a rebuild of anything. A model already
on the cluster can usually be exposed within minutes; one that has to be
downloaded and given its own GPU workload takes longer. Either way, ask
sooner rather than at the moment you need it.

If you do get an account, the
[Cluster Guide](docs/README.md#cluster-guide) describes what's involved,
starting with [00 Overview](docs/00-overview.md).

This is a **pilot**. Read the
[Usage Policy](docs/usage-policy.md) before putting real data through it —
public data only, and no availability guarantees.

## Author

- **Chris Endemann** — Research Cyberinfrastructure Consultant, RCI/DoIT, UW-Madison
