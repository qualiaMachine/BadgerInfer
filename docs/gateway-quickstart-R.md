# BadgerInfer Quickstart — R

This is the R half of the
[BadgerInfer quickstart](../README.md) in the top-level README. Do
that page first: it
covers what's hosted, getting a key, saving it in 1Password, connecting
over GlobalProtect, and loading the key into your shell as
`OPENAI_API_KEY` (its First-time setup section). This page replaces the
README's "Set up your coding environment" section, using RStudio and
`ellmer` or `httr2`. Using Python instead? Stay on the
[README](../README.md#step-1--start-jupyterlab-with-your-key).

## Step 1 — Start RStudio with your key

**Why load the key again?** The last setup step put the key into your
terminal only. RStudio needs it too, every time it starts. Instead of
repeating that step each time, you save the key's `op://` path (not the
key itself) in a small file once. Then `op run` fetches the key from
1Password whenever it launches RStudio.

**1a. Once per project: go to your project folder.** In the terminal,
`cd` to the folder you want to work in.

**1b. Once per project: create an `rstudio.env` file.** It holds the
path to your key, not the key itself, so it's safe to keep next to your
code. Create and open it:

```powershell
# PowerShell
notepad rstudio.env
```

```bash
# bash / zsh
nano rstudio.env
```

Put this one line in it, using the same path you tested in the README's
[setup Step 5](../README.md#step-5--find-your-keys-path-and-test-it):

```
OPENAI_API_KEY=op://<vault>/<your item>/credential
```

Save and close the file.

**1c. Every time: connect to the VPN, then start RStudio through
`op run`.** Run this from your project folder. It's the launch command
from now on:

```powershell
# Windows PowerShell — close RStudio first
op run --env-file=.\rstudio.env -- "C:\Program Files\RStudio\rstudio.exe"
```

```bash
# macOS — run the app binary directly; `open -a` would not pass the key through
op run --env-file=./rstudio.env -- /Applications/RStudio.app/Contents/MacOS/RStudio
```

RStudio should open with your key loaded. `op run` fetches it from
1Password and hands it to RStudio as the `OPENAI_API_KEY` environment
variable, which R reads with `Sys.getenv()`.

> **Used the [hand-entry workaround](../README.md#op-wont-sign-in) because `op`
> wouldn't sign in?** Skip the `rstudio.env` file. Start RStudio from the
> same shell window where you entered the key. Programs started from a
> terminal inherit its environment variables, so RStudio gets
> `OPENAI_API_KEY` that way. If you've closed that window, enter the key
> again first.

```powershell
# Windows PowerShell — close RStudio first
& "C:\Program Files\RStudio\rstudio.exe"
```

```bash
# macOS
/Applications/RStudio.app/Contents/MacOS/RStudio
```

**1d. Check that RStudio has the key.** Run this in the R console:

```r
if (startsWith(Sys.getenv("OPENAI_API_KEY"), "sk-")) "Key loaded" else "OPENAI_API_KEY is not set"
```

It reports only whether the key is there, so nothing from the key ends
up in your saved history. If it says the key is not set, see
[Troubleshooting](#troubleshooting) below.

## Step 2 — Talk to BadgerInfer models

New to the chat API? The README's [API basics](../README.md#api-basics)
explains roles, why each call starts with no memory, and the common
settings. Its examples are in Python, but the ideas are the same in R.
`ellmer`'s chat object keeps the conversation history for you. With
`httr2`, you send the history yourself.

There are two recommended packages for communicating with remote models in R:

| | Use when |
|---|---|
| **`ellmer`** | Chat. Handles conversation state, streaming, tool calling and structured output. **No embeddings support.** |
| **`httr2`** | Embeddings, or when you want no LLM dependency and full control over the request |


Customize the code below by changing the chat text string, and/or the model name.

### A. ellmer (chat)

```r
install.packages("ellmer") #Exclude this line if ellmer is already installed
library(ellmer)

chat <- chat_openai_compatible(
  base_url = "https://llm-gw01.doit.wisc.edu/v1",
  model    = "qwen3.8-27b",
  api_key  = Sys.getenv("OPENAI_API_KEY")
)

chat$chat("Explain PCA in two sentences.")

# the object keeps the conversation, so follow-ups have context
chat$chat("Now give an example with gene expression data.")
```

Check `?chat_openai_compatible` if an argument name doesn't match —
ellmer changes between releases. `chat_vllm()` is the same thing reading
`VLLM_API_KEY` instead; either works.

### B. httr2 (can handle embeddings)

```r
install.packages("httr2") #Exclude this line of code if httr2 is already installed 
library(httr2)

gateway <- "https://llm-gw01.doit.wisc.edu/v1"
key     <- Sys.getenv("OPENAI_API_KEY")
stopifnot(nzchar(key))   # fails loudly if RStudio didn't inherit it

chat <- function(prompt, model = "qwen3.8-27b") {
  resp <- request(paste0(gateway, "/chat/completions")) |>
    req_auth_bearer_token(key) |>
    req_timeout(300) |>                       # cold starts, see below
    req_body_json(list(
      model    = model,
      messages = list(list(role = "user", content = prompt))
    )) |>
    req_perform() |>
    resp_body_json()

  resp$choices[[1]]$message$content
}

cat(chat("Explain PCA in two sentences."))
```

**Embeddings** in R:

```r
embed <- function(texts, model = "qwen3-vl-embedding-8b") {
  resp <- request(paste0(gateway, "/embeddings")) |>
    req_auth_bearer_token(key) |>
    req_timeout(300) |>
    req_body_json(list(model = model, input = as.list(texts))) |>
    req_perform() |>
    resp_body_json()

  # one row per input text
  do.call(rbind, lapply(resp$data, \(d) unlist(d$embedding)))
}

m <- embed(c("badgers dig burrows", "the mitochondria is the powerhouse"))
dim(m)   # 2 x 4096
```

## Troubleshooting

One error you might see could look like this:

**`Error: nzchar(key) is not TRUE` means `Sys.getenv("OPENAI_API_KEY")`
 came back empty** 
 
This happens when RStudio doesn't correctly inherit your shell
environment (Step 1). Your key is fine. The safest fix is to enter it
for this R session only, at a hidden prompt:

```r
Sys.setenv(OPENAI_API_KEY = rstudioapi::askForSecret("OPENAI_API_KEY"))
```

Copy the key from the item's "credential" field in the 1Password app
and paste it at the prompt. It lasts until you restart R. Check it with
`nchar(Sys.getenv("OPENAI_API_KEY"))`.

> **Bad practice: saving the key in `.Renviron`.** You'll see this
> suggested elsewhere. It stores the key in plain text in your home
> folder, where anything running as you can read it and backups or sync
> tools can copy it. Avoid it. If you do it anyway, use a machine only
> you use, and delete the line when you're done.

Other errors — connection hangs, `Malformed API Key`, 401, 404, cold-start
timeouts, 429 — are in the README's
[Troubleshooting](../README.md#troubleshooting) table. The
[Scope](../README.md#scope) section there covers what a key
does and doesn't give you.
