#!/usr/bin/env python3
"""Provision LiteLLM gateway teams and per-user virtual keys from a roster.

Reads a CSV of people, creates any teams that don't exist yet, mints one
virtual key per person, files each key in 1Password, and emits a
recipient-restricted share link per person. Nothing is created by hand in
the dashboard.

The gateway's model catalogue is git-managed in the `se-litellm` repo
(`store_model_in_db: false`). Teams, users and keys are the opposite kind
of object -- rows in the proxy's Postgres -- so they are created through
the running proxy's API, which is what this script does. There is nothing
here to commit.

Two commands, no manual clicking and no key ever typed:

    $env:LITELLM_MASTER_KEY = op read 'op://<vault>/<item>/master key'
    python scripts/provision_gateway_keys.py roster.csv --apply
    .\file_in_1password.ps1        (or ./file_in_1password.sh)

The first mints the keys against the gateway and writes the second, which
files each key in 1Password, shares it with its owner, and deletes itself.

The split exists because 1Password's desktop integration authorizes by
calling application: a terminal you typed into is trusted, python.exe is
not, so `op` fails from inside this script while working when you run it
yourself. Emitting the commands sidesteps that. OP_SERVICE_ACCOUNT_TOKEN
is the only thing that lifts the restriction -- with one, pass --use-op
and this script does the 1Password half directly.

Usage:

    # 1. write a roster (see --example)
    python scripts/provision_gateway_keys.py --example > roster.csv

    # 2. see what would happen -- no changes, no keys minted
    python scripts/provision_gateway_keys.py roster.csv

    # 3. do it
    python scripts/provision_gateway_keys.py roster.csv --apply

Re-running is safe: anyone who already has a key item in the vault is
skipped, so you can add rows to the roster and re-run to onboard only the
new people.

To change the limits on keys that already exist (the key value stays the
same, so nobody needs a new one), edit KEY_MAX_PARALLEL or
KEY_MODEL_TPM_LIMIT below and run:

    python scripts/provision_gateway_keys.py --set-limits '!capacity-benchmark'
    python scripts/provision_gateway_keys.py --set-limits '!capacity-benchmark' --apply

To let some keys run more requests at once than KEY_MAX_PARALLEL:

    python scripts/provision_gateway_keys.py --set-limits 'MLM26-*' --parallel 24 --apply

To limit which models teams can call (new teams get TEAM_MODELS at
creation; this brings existing teams, and keys with no team, in line):

    python scripts/provision_gateway_keys.py --set-models
    python scripts/provision_gateway_keys.py --set-models --apply

To see what a team's keys can actually call (mints a 10-minute key in
that team, lists its models, makes one small call, deletes the key):

    python scripts/provision_gateway_keys.py --check-models test

Requires: python 3.9+. No pip installs.
"""

import argparse
import csv
import fnmatch
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request

DEFAULT_GATEWAY = "https://llm-gw01.doit.wisc.edu"
DEFAULT_VAULT = "BadgerBrain"
DEFAULT_MASTER_KEY_REF = "op://BadgerBrain/LITELLM_MASTER_KEY/credential"

# Requests one key may have in progress at once, across every model. More
# than this get a 429 straight away. Set to the number of requests a model
# runs at once (--max-num-seqs), so a key working alone loses no speed, and
# to half of what sends overflow to AWS (16 in progress), so one key can't
# start a burst by itself. New keys get it at --apply; existing keys get it
# with --set-limits, and --parallel N gives chosen keys a different number.
KEY_MAX_PARALLEL = 8

# Each key's share of a rate-limited model, in output tokens per minute.
# A key can go past its share while the model has spare capacity; once the
# model is busy, keys over their share get 429s until the minute rolls
# over. Only list models that have `tpm` set in the gateway config: on a
# model without it, the share is a fixed limit and the key is held to it
# even when the model is idle. New keys get these at --apply; existing keys
# get them with --set-limits. How the numbers were picked, and how to add a
# model: docs/rate-limits.md
KEY_MODEL_TPM_LIMIT = {
    "qwen4-35b-a3b": 12500,   # a quarter of the model's tpm (50000)
}

# What every team may call. These are LiteLLM access groups: names given to
# models with `model_info: access_groups: [...]` in se-litellm's
# config/litellm_config.yaml. Every model everyone should see gets
# "general" there; a model left out of it (a test or burst model) can only
# be called by a team whose list names its group. An empty list means every
# model, which is why teams get this list instead of nothing. A group that
# isn't in the config matches no model, so keys in that team get a 401 on
# every call: add the group to the config first, then set it here.
TEAM_MODELS = ["general"]

EXAMPLE_CSV = """\
netid,team,email,rpm_limit,duration
bbadger,wams,bbadger@wisc.edu,,
osky,wams,osky@wisc.edu,,
astudent,marathon-team-07,astudent@wisc.edu,,7d
bstudent,marathon-team-07,bstudent@wisc.edu,,7d
"""

COLUMNS = "name,netid,team,email,rpm_limit,duration"


class Fatal(Exception):
    pass


# --------------------------------------------------------------------------
# 1Password
# --------------------------------------------------------------------------

def _run_op(args, capture_stderr):
    """Invoke op. With capture_stderr=False, op keeps the real terminal on
    stderr, which is what lets the desktop app authorize the connection."""
    return subprocess.run(
        ["op", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE if capture_stderr else None,
        text=True,
    )


def op(*args, check=True):
    """Run the 1Password CLI and return (stdout, returncode, stderr).

    Capturing BOTH streams makes op non-interactive, and the desktop-app
    integration then refuses to authorize with "account is not signed in"
    -- which is why `op whoami` works when typed but not from a script.
    So: try captured first (clean error text), and on failure retry with
    stderr attached to the terminal so op can complete the handshake and
    surface any prompt.
    """
    try:
        r = _run_op(args, capture_stderr=True)
        if r.returncode != 0:
            r = _run_op(args, capture_stderr=False)
    except FileNotFoundError:
        raise Fatal(
            "1Password CLI not found. Install it:\n"
            "  Windows: winget install AgileBits.1Password.CLI\n"
            "  macOS:   brew install 1password-cli"
        )
    err = (r.stderr or "").strip()
    if check and r.returncode != 0:
        raise Fatal(f"op {' '.join(args)} failed:\n{err or '(see output above)'}")
    return r.stdout.strip(), r.returncode, err


def op_check_signin():
    """Preflight. Reports op's own error rather than guessing at the cause."""
    out, rc, err = op("whoami", check=False)
    if rc == 0:
        return
    raise Fatal(
        "`op whoami` failed. Its output was:\n"
        f"  {err or '(no error output)'}\n\n"
        "If `op whoami` works when you type it, the app is fine and this is\n"
        "about how op was invoked. In order:\n"
        "  - Watch for a 1Password popup asking to authorize a new\n"
        "    application and approve it. It appears once, on first use, and\n"
        "    can open behind your terminal window.\n"
        "  - Run from PowerShell rather than Git Bash.\n"
        "  - Drop --use-op: the default path emits a script you run\n"
        "    yourself, which op trusts because your terminal is its parent.\n"
    )


def first_name(row):
    """Greeting name from the roster's `name` column, falling back to the
    netid. Handles "Last, First" as well as "First Last"; anything with no
    name recorded just gets their netid."""
    full = (row.get("name") or "").strip()
    if not full:
        return (row.get("netid") or "").strip()
    if "," in full:                      # "Abdul Kadir, Khayyum"
        full = full.split(",", 1)[1].strip()
    return full.split()[0] if full.split() else (row.get("netid") or "").strip()


def item_title(team, netid):
    """The one identifier for a person: gateway key alias, 1Password item
    title, and the key the idempotency check matches on. These must agree,
    so everything derives it from here.

    ASCII only -- this string also lands in an emitted .ps1, and PowerShell
    5.1 reads scripts as ANSI unless they carry a BOM."""
    return f"{team}_{netid}"


def load_email_template(path):
    """First line 'Subject: ...', blank line, then the body. Placeholders:
    {first_name} {name} {netid} {team} {email} {link} {expires}."""
    with open(path, encoding="utf-8") as f:
        text = f.read()
    head, _, body = text.partition("\n\n")
    if not head.lower().startswith("subject:"):
        raise Fatal(f"{path}: first line must be 'Subject: ...'")
    return head[len("subject:"):].strip(), body.strip("\n")


def _ps_single_quoted(text):
    return "'" + text.replace("'", "''") + "'"


def emit_op_script(path, rows, vault, gateway, expires, view_once=False,
                   email=None, email_override=None):
    """Write the 1Password half as a shell script for the USER to run.

    op refuses to talk to the desktop app when its parent process is
    python.exe, but is trusted when the parent is the terminal. Emitting
    the commands sidesteps that without a service account.

    The keys are command-line arguments here, so on a shared multi-user
    host they are briefly visible in the process list while the script
    runs. That is the same exposure --use-op has, and is acceptable on a
    single-user admin workstation; it is a reason not to run either on a
    shared box.
    """
    win = path.endswith(".ps1")
    lines = []
    if win:
        lines += ["# Run this from PowerShell:  .\\" + os.path.basename(path),
                  "# It files each key in 1Password, shares it, then deletes",
                  "# itself. Contains live credentials until it does.",
                  "# Stops on the first failure without deleting itself, so a",
                  "# partial run can be fixed and re-run.",
                  "$ErrorActionPreference = 'Stop'",
                  "function Assert-Ok($what) {",
                  "  if ($LASTEXITCODE -ne 0) { throw \"FAILED: $what\" }",
                  "}",
                  "# Remove a leftover item with this title, if any, so a redo",
                  "# never produces two items with the same name. 'Not found'",
                  "# is the normal case and is ignored.",
                  "function Remove-Stale($title, $vault) {",
                  "  $prev = $ErrorActionPreference; $ErrorActionPreference = 'Continue'",
                  "  op item delete $title --vault $vault 2>&1 | Out-Null",
                  "  $ErrorActionPreference = $prev",
                  "}", ""]
        if email:
            # Outlook COM: sends as the signed-in user, no SMTP credentials,
            # copy lands in Sent Items. Outlook must be installed and set up.
            lines += ["$ol = New-Object -ComObject Outlook.Application",
                      "# Messages sent via COM don't reliably land in Sent Items",
                      "# unless told where to file themselves. 5 = olFolderSentMail.",
                      "$sent = $ol.GetNamespace('MAPI').GetDefaultFolder(5)", ""]
    else:
        if email:
            print("NOTE: --email is only implemented for the PowerShell "
                  "script (Outlook); share links will be printed instead.")
            email = None
        lines += ["#!/bin/sh", "# Files each key in 1Password, shares it, then",
                  "# deletes itself. Contains live credentials until it does.",
                  "set -e", ""]
    # PowerShell continues lines with a backtick, not a backslash, so keep
    # each command on one line there rather than getting that subtly wrong.
    # op rejects --expires-in together with --view-once ("the expiration
    # cannot be set when the share is only one view"), so pick one. Default
    # to an expiring, recipient-locked link: a fumbled single-view link
    # costs a re-share, while an expiry bounds the window either way.
    limit = "--view-once" if view_once else f'--expires-in "{expires}"'
    for netid, email_addr, key, team, greet, full in rows:
        title = item_title(team, netid)
        create = (f'op item create --category "API Credential" '
                  f'--vault "{vault}" --title "{title}" '
                  f'--tags "litellm,{team}" "credential={key}" '
                  f'"username={netid}" "base url[text]={gateway}/v1"')
        share = (f'op item share "{title}" --vault "{vault}" '
                 f'--emails "{email_addr}" {limit}')
        if win:
            lines += [f'Remove-Stale "{title}" "{vault}"',
                      create, f'Assert-Ok "create {title}"',
                      f'$link = ({share}) | Out-String',
                      f'Assert-Ok "share {title}"',
                      '$link = $link.Trim()']
            if email:
                subj, body = email
                fill = {"{netid}": netid, "{team}": team, "{email}": email_addr,
                        "{expires}": expires, "{first_name}": greet,
                        "{name}": full}
                for k, v in fill.items():
                    subj = subj.replace(k, v); body = body.replace(k, v)
                to = email_override or email_addr
                lines += [
                    "$m = $ol.CreateItem(0)",
                    f"$m.To = {_ps_single_quoted(to)}",
                    f"$m.Subject = {_ps_single_quoted(subj)}",
                    f"$m.Body = {_ps_single_quoted(body)}.Replace('{{link}}', $link)",
                    "$m.SaveSentMessageFolder = $sent",
                    "$m.Send()",
                    f'Write-Host "emailed {to}"',
                ]
            else:
                lines += [f'Write-Host "{title}: $link"']
            lines.append("")
        else:
            lines += [create, share, ""]
    lines.append("Remove-Item -LiteralPath $PSCommandPath -Force" if win
                 else 'rm -- "$0"')
    lines.append("")
    with open(path, "w", encoding="ascii", errors="replace", newline="") as f:
        f.write(("\r\n" if win else "\n").join(lines))
    if not win:
        os.chmod(path, 0o700)


def op_item_exists(title, vault):
    _, rc, _err = op("item", "get", title, "--vault", vault, check=False)
    return rc == 0


def op_item_create(title, vault, key, netid, gateway, tags):
    op(
        "item", "create",
        "--category", "API Credential",
        "--vault", vault,
        "--title", title,
        "--tags", ",".join(tags),
        f"credential={key}",
        f"username={netid}",
        f"base url[text]={gateway}/v1",
    )


def op_item_share(title, vault, email, expires):
    out, _rc, _err = op(
        "item", "share", title,
        "--vault", vault,
        "--emails", email,
        "--expires-in", expires,
        "--view-once",
    )
    # `op item share` prints the URL, sometimes with surrounding chatter.
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("https://"):
            return line
    return out


# --------------------------------------------------------------------------
# LiteLLM proxy API
# --------------------------------------------------------------------------

def api(gateway, master_key, path, payload=None, method=None):
    url = f"{gateway.rstrip('/')}{path}"
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method or ("POST" if data else "GET"),
        headers={
            "Authorization": f"Bearer {master_key}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")[:500]
        raise Fatal(f"{req.get_method()} {path} -> HTTP {e.code}\n{body}")
    except urllib.error.URLError as e:
        raise Fatal(
            f"Cannot reach {url}: {e.reason}\n"
            "Are you on GlobalProtect (campus VPN)?"
        )


def list_teams(gateway, master_key):
    """Return {team_alias: team_id}. Tolerates either response shape."""
    raw = api(gateway, master_key, "/team/list")
    teams = raw.get("teams", raw) if isinstance(raw, dict) else raw
    if not isinstance(teams, list):
        raise Fatal(f"Unexpected /team/list response: {str(raw)[:300]}")
    out = {}
    for t in teams:
        alias = t.get("team_alias") or t.get("team_id")
        if alias:
            out[alias] = t["team_id"]
    return out


def list_teams_full(gateway, master_key):
    """Every team as {alias, id, models}."""
    raw = api(gateway, master_key, "/team/list")
    teams = raw.get("teams", raw) if isinstance(raw, dict) else raw
    if not isinstance(teams, list):
        raise Fatal(f"Unexpected /team/list response: {str(raw)[:300]}")
    return [{"alias": t.get("team_alias") or t["team_id"], "id": t["team_id"],
             "models": list(t.get("models") or [])} for t in teams]


def create_team(gateway, master_key, alias):
    r = api(gateway, master_key, "/team/new",
            {"team_alias": alias, "models": list(TEAM_MODELS)})
    team_id = r.get("team_id")
    if not team_id:
        raise Fatal(f"/team/new returned no team_id: {str(r)[:300]}")
    return team_id


def existing_key_aliases(gateway, master_key):
    """Set of key aliases already on the gateway, or None if unavailable."""
    try:
        return {k["alias"] for k in list_keys(gateway, master_key) if k["alias"]}
    except Fatal:
        return None


def list_keys(gateway, master_key):
    """Every key on the gateway as {alias, token, team_id, user_id}.

    /key/list is paginated (10 per page by default). Missing that once
    meant the existing-alias check saw only the first page and tried to
    remint keys that already existed.
    """
    out, page = [], 1
    while True:
        raw = api(gateway, master_key,
                  f"/key/list?return_full_object=true&size=100&page={page}")
        keys = raw.get("keys", raw) if isinstance(raw, dict) else raw
        if not isinstance(keys, list):
            raise Fatal(f"Unexpected /key/list response: {str(raw)[:300]}")
        for k in keys:
            if isinstance(k, dict):
                meta = k.get("metadata") or {}
                if isinstance(meta, str):
                    try:
                        meta = json.loads(meta)
                    except ValueError:
                        meta = {}
                out.append({
                    "alias": k.get("key_alias") or "",
                    "token": k.get("token") or "",
                    "team_id": k.get("team_id") or "",
                    "user_id": k.get("user_id") or "",
                    "models": list(k.get("models") or []),
                    "model_tpm_limit": dict(meta.get("model_tpm_limit") or {}),
                    "max_parallel_requests": k.get("max_parallel_requests"),
                })
        total_pages = raw.get("total_pages") if isinstance(raw, dict) else None
        if not keys or total_pages is None or page >= int(total_pages):
            break
        page += 1
    return out


def set_key_limits(gateway, master_key, token, tpm=None, parallel=None):
    """Set a key's per-model tpm limits and/or how many requests it may
    have in progress; None leaves that one alone. /key/update stores the
    tpm limits in the key's metadata and keeps the rest of the metadata as
    it was. It replaces the whole dict, so pass every model's limit, not
    just the changed one. Takes the stored (hashed) token, like
    /key/delete."""
    payload = {"key": token}
    if tpm is not None:
        payload["model_tpm_limit"] = tpm
    if parallel is not None:
        payload["max_parallel_requests"] = parallel
    api(gateway, master_key, "/key/update", payload)


def delete_key(gateway, master_key, token):
    # /key/delete takes the stored (hashed) token as-is; only values that
    # start with "sk-" get re-hashed server-side.
    api(gateway, master_key, "/key/delete", {"keys": [token]})


def emit_revoke_script(path, aliases, vault):
    """1Password half of a revoke, for the user to run -- same reason as
    emit_op_script: op only trusts the terminal as its parent."""
    win = path.endswith(".ps1")
    lines = []
    if win:
        lines += ["# Run this from PowerShell:  .\\" + os.path.basename(path),
                  "# Deletes the 1Password item for each revoked key, then",
                  "# deletes itself. A missing item prints an error and is",
                  "# skipped -- keys that were never filed have none.", ""]
    else:
        lines += ["#!/bin/sh", "set -e", ""]
    # No Assert-Ok here on purpose: a key that was minted but never filed
    # (a crash between generate and emit) has no item, and the delete for
    # it should print an error and move on rather than stop the script.
    for a in aliases:
        lines.append(f'op item delete "{a}" --vault "{vault}"')
    lines.append("")
    lines.append("Remove-Item -LiteralPath $PSCommandPath -Force" if win
                 else 'rm -- "$0"')
    lines.append("")
    with open(path, "w", encoding="ascii", errors="replace", newline="") as f:
        f.write(("\r\n" if win else "\n").join(lines))
    if not win:
        os.chmod(path, 0o700)


def generate_key(gateway, master_key, netid, team_id, rpm, duration, team):
    payload = {
        "key_alias": item_title(team, netid),
        "team_id": team_id,
        "user_id": netid,
        "metadata": {"team": team, "netid": netid},
    }
    if rpm:
        payload["rpm_limit"] = int(rpm)
    if duration:
        payload["duration"] = duration
    if KEY_MODEL_TPM_LIMIT:
        payload["model_tpm_limit"] = dict(KEY_MODEL_TPM_LIMIT)
    if KEY_MAX_PARALLEL:
        payload["max_parallel_requests"] = KEY_MAX_PARALLEL
    # No "models" field: keys inherit the team's access (TEAM_MODELS).
    r = api(gateway, master_key, "/key/generate", payload)
    key = r.get("key")
    if not key:
        raise Fatal(f"/key/generate returned no key: {str(r)[:300]}")
    return key


# --------------------------------------------------------------------------
# Roster
# --------------------------------------------------------------------------

def read_roster(path):
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    # Drop rows that are entirely blank. Excel writes a trailing ",,,," line
    # whenever a cell below the data was ever touched, and that should not be
    # a hard error.
    rows = [r for r in rows
            if any((v or "").strip() for v in r.values())]
    if not rows:
        raise Fatal(f"{path} has no data rows.")
    missing = {"netid", "team", "email"} - set(rows[0])
    if missing:
        raise Fatal(
            f"{path} is missing column(s): {', '.join(sorted(missing))}\n"
            f"Expected header: {COLUMNS}"
        )
    # team and netid become the key alias and the 1Password item title, so
    # they must be one clean token. Spaces in particular produce aliases
    # like "ml marathon_bbadger" that then have to be revoked and reminted.
    ident = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    bad = []
    for r in rows:
        for col in ("netid", "team"):
            v = (r.get(col) or "").strip()
            if v and not ident.match(v):
                fix = re.sub(r"[^A-Za-z0-9._-]+", "-", v).strip("-")
                bad.append(f"  {col}={v!r}  ->  try {fix!r}")
    if bad:
        raise Fatal(
            f"{path}: team and netid can't contain spaces -- only letters, "
            "digits, '.', '_' or '-':\n" + "\n".join(bad)
        )

    for i, r in enumerate(rows, start=2):
        for col in ("netid", "team", "email"):
            if not (r.get(col) or "").strip():
                raise Fatal(
                    f"{path}: a row is missing '{col}'.\n"
                    f"  row {i - 1} of data: "
                    + ",".join((r.get(c) or "") for c in
                               ("netid", "team", "email", "rpm_limit", "duration"))
                )
    return rows


# --------------------------------------------------------------------------

def main():
    p = argparse.ArgumentParser(
        description="Provision LiteLLM teams and per-user keys from a roster CSV.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("roster", nargs="?", help=f"CSV with header: {COLUMNS}")
    p.add_argument("--apply", action="store_true",
                   help="actually create things (default: dry run)")
    p.add_argument("--gateway", default=os.environ.get("LITELLM_GATEWAY", DEFAULT_GATEWAY))
    p.add_argument("--vault", default=os.environ.get("OP_VAULT", DEFAULT_VAULT),
                   help="1Password vault to file keys in")
    p.add_argument("--master-key-ref", default=DEFAULT_MASTER_KEY_REF,
                   help="op:// reference to the gateway master key")
    p.add_argument("--expires-in", default="14d",
                   help="share-link lifetime (default 14d)")
    p.add_argument("--out", default="share-links.csv",
                   help="with --use-op, where to write netid,email,share_link "
                        "(default share-links.csv). Unused otherwise -- the "
                        "default path writes --op-script instead.")
    p.add_argument("--example", action="store_true",
                   help="print an example roster CSV and exit")
    p.add_argument("--list", action="store_true",
                   help="print every key alias on the gateway and exit")
    p.add_argument("--set-limits", nargs="*", metavar="PATTERN",
                   help="give existing keys KEY_MAX_PARALLEL and the "
                        "per-model limits in KEY_MODEL_TPM_LIMIT, keeping "
                        "any limits they have for other models. Optional "
                        "glob patterns pick keys by alias, e.g. 'MLM26-*'; "
                        "'!PATTERN' leaves keys out, e.g. "
                        "'!capacity-benchmark'. Default is every key. Only "
                        "fills in limits a key doesn't have; add "
                        "--overwrite to also reset existing values. "
                        "Dry run unless --apply.")
    p.add_argument("--parallel", type=int, metavar="N",
                   help="with --set-limits, set the picked keys' requests "
                        "in progress to N instead of KEY_MAX_PARALLEL, "
                        "replacing what they have. For keys that should be "
                        "able to send overflow to AWS by themselves")
    p.add_argument("--overwrite", action="store_true",
                   help="with --set-limits, replace a key's existing limits "
                        "with KEY_MAX_PARALLEL and KEY_MODEL_TPM_LIMIT; "
                        "with --set-models, replace a team's existing list")
    p.add_argument("--set-models", nargs="*", metavar="PATTERN",
                   help="give existing teams the model list in TEAM_MODELS "
                        "(or --models). Optional glob patterns pick teams by "
                        "name; '!PATTERN' leaves teams out. Default is every "
                        "team. Only changes teams that can call every model "
                        "(empty list); add --overwrite to also replace a "
                        "list someone set. Keys with no team get the same "
                        "list on the key. Dry run unless --apply.")
    p.add_argument("--models", nargs="+", metavar="NAME",
                   help="with --set-models, use this list instead of "
                        "TEAM_MODELS, e.g. --models general burst-test")
    p.add_argument("--check-models", metavar="TEAM",
                   help="mint a temporary key in TEAM, print the models it "
                        "can see, make one small call to each model named by "
                        "--try (default qwen4-35b-a3b), then delete the key")
    p.add_argument("--try", dest="try_models", nargs="+", metavar="MODEL",
                   default=["qwen4-35b-a3b"],
                   help="with --check-models, models to call")
    p.add_argument("--revoke", nargs="+", metavar="ALIAS",
                   help="delete these keys from the gateway and emit a "
                        "script that removes their 1Password items. Dry run "
                        "unless --apply.")
    p.add_argument("--team", action="append", metavar="PATTERN",
                   help="only rows whose team matches this glob, e.g. "
                        "'MLM26-*'. Repeatable. Applies to provisioning and "
                        "to --revoke-roster.")
    p.add_argument("--revoke-roster", action="store_true",
                   help="revoke every key the given roster would create "
                        "(team_netid for each row), for a clean redo. Keys "
                        "not in the roster are untouched. Dry run unless "
                        "--apply.")
    p.add_argument("--view-once", action="store_true",
                   help="share links die after one view instead of expiring. "
                        "op forbids combining the two, so this drops "
                        "--expires-in.")
    p.add_argument("--email", action="store_true",
                   help="have the emitted script email each person their "
                        "share link via Outlook, using --email-template")
    p.add_argument("--email-template",
                   default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                        "key_email.txt"),
                   help="'Subject: ...' line, blank line, body. Placeholders "
                        "{first_name} {name} {netid} {team} {email} {link} "
                        "{expires}")
    p.add_argument("--email-override", metavar="ADDR",
                   help="send every email to ADDR instead of the roster "
                        "address -- for testing the template on yourself")
    p.add_argument("--op-script",
                   help="path for the emitted 1Password script "
                        "(default file_in_1password.ps1 / .sh)")
    p.add_argument("--use-op", action="store_true",
                   help="also drive the 1Password CLI: read the master key "
                        "via --master-key-ref, file each key in --vault, and "
                        "emit share links instead of keys. Requires "
                        "OP_SERVICE_ACCOUNT_TOKEN (see module docstring).")
    args = p.parse_args()
    if args.parallel is not None and (args.set_limits is None or args.parallel < 1):
        p.error("--parallel N goes with --set-limits, and N must be at least 1")

    if args.example:
        # Prefer the committed template so the two can't drift; the
        # embedded copy keeps --example working if the script is run
        # on its own (e.g. copied onto a workspace).
        template = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "roster.example.csv")
        try:
            with open(template, encoding="utf-8") as f:
                print(f.read(), end="")
        except OSError:
            print(EXAMPLE_CSV, end="")
        return 0
    def filter_teams(rows):
        if not args.team:
            return rows
        kept = [r for r in rows
                if any(fnmatch.fnmatchcase(r["team"].strip(), pat) for pat in args.team)]
        if not kept:
            raise Fatal(f"no roster rows match --team {args.team}")
        return kept

    if args.revoke_roster:
        if not args.roster:
            p.error("--revoke-roster needs the roster CSV")
        args.revoke = [item_title(r["team"].strip(), r["netid"].strip())
                       for r in filter_teams(read_roster(args.roster))]

    if args.check_models:
        master_key = os.environ.get("LITELLM_MASTER_KEY", "").strip()
        if not master_key:
            raise Fatal(
                "Set the gateway master key first:\n"
                "  $env:LITELLM_MASTER_KEY = op read "
                "'op://BadgerBrain/LITELLM_MASTER_KEY/credential'"
            )
        teams = {t["alias"]: t for t in list_teams_full(args.gateway, master_key)}
        team = teams.get(args.check_models)
        if not team:
            raise Fatal(f"no team named {args.check_models!r}")
        print(f"Team {team['alias']}: list {team['models'] or '(every model)'}")
        r = api(args.gateway, master_key, "/key/generate",
                {"team_id": team["id"], "key_alias": "check-models-tmp",
                 "duration": "10m"})
        key = r.get("key")
        if not key:
            raise Fatal(f"/key/generate returned no key: {str(r)[:300]}")
        failed = 0
        try:
            seen = api(args.gateway, key, "/v1/models")
            print("Sees: " + ", ".join(sorted(m["id"] for m in seen.get("data", []))))
            for m in args.try_models:
                try:
                    out = api(args.gateway, key, "/v1/chat/completions",
                              {"model": m, "max_tokens": 20,
                               "messages": [{"role": "user", "content": "hi"}]})
                    print(f"Call {m}: ok")
                except Fatal as e:
                    failed += 1
                    print(f"Call {m}: refused -- {str(e).splitlines()[0]}")
        finally:
            api(args.gateway, master_key, "/key/delete", {"keys": [key]})
            print("Temporary key deleted.")
        return 1 if failed else 0

    if args.set_models is not None:
        master_key = os.environ.get("LITELLM_MASTER_KEY", "").strip()
        if not master_key:
            raise Fatal(
                "Set the gateway master key first:\n"
                "  $env:LITELLM_MASTER_KEY = op read "
                "'op://BadgerBrain/LITELLM_MASTER_KEY/credential'"
            )
        wanted = list(args.models or TEAM_MODELS)
        inc = [x for x in args.set_models if not x.startswith("!")] or ["*"]
        exc = [x[1:] for x in args.set_models if x.startswith("!")]

        def picked(name):
            return (any(fnmatch.fnmatchcase(name, x) for x in inc)
                    and not any(fnmatch.fnmatchcase(name, x) for x in exc))

        def needs(current):
            return current != wanted and (args.overwrite or not current)

        teams = [t for t in list_teams_full(args.gateway, master_key) if picked(t["alias"])]
        keys = list_keys(args.gateway, master_key)
        loose = [k for k in keys if not k["team_id"] and k["alias"] and picked(k["alias"])]
        team_changes = [t for t in sorted(teams, key=lambda t: t["alias"]) if needs(t["models"])]
        key_changes = [k for k in sorted(loose, key=lambda k: k["alias"]) if needs(k["models"])]

        print(f"Model list: {wanted}")
        print(f"{len(teams)} team(s) match; {len(team_changes)} need a change.")
        for t in team_changes:
            print(f"  team {t['alias']}: {t['models'] or '(every model)'} -> {wanted}")
        for t in teams:
            if t["models"] and t not in team_changes and t["models"] != wanted:
                print(f"  team {t['alias']}: keeps {t['models']} (--overwrite to replace)")
        print(f"{len(loose)} key(s) with no team match; {len(key_changes)} need a change.")
        for k in key_changes:
            print(f"  key {k['alias']}: {k['models'] or '(every model)'} -> {wanted}")
        # A key's own list narrows its team's further; worth seeing, not changing.
        own = [k for k in keys if k["team_id"] and k["models"]]
        for k in own:
            print(f"  note: key {k['alias'] or '(no alias)'} has its own list {k['models']}")
        if not team_changes and not key_changes:
            return 0
        if not args.apply:
            print("\nDry run. Re-run with --apply to update these.")
            return 0
        failed = 0
        for t in team_changes:
            try:
                api(args.gateway, master_key, "/team/update",
                    {"team_id": t["id"], "models": wanted})
                print(f"updated team: {t['alias']}")
            except Fatal as e:
                failed += 1
                print(f"FAILED: team {t['alias']} -- {str(e).splitlines()[0]}")
        for k in key_changes:
            try:
                api(args.gateway, master_key, "/key/update",
                    {"key": k["token"], "models": wanted})
                print(f"updated key: {k['alias']}")
            except Fatal as e:
                failed += 1
                print(f"FAILED: key {k['alias']} -- {str(e).splitlines()[0]}")
        print("\nDone. Key values are unchanged, so nobody needs a new key.")
        return 1 if failed else 0

    if args.set_limits is not None or args.list or args.revoke:
        master_key = os.environ.get("LITELLM_MASTER_KEY", "").strip()
        if not master_key:
            raise Fatal(
                "Set the gateway master key first:\n"
                "  $env:LITELLM_MASTER_KEY = op read "
                "'op://BadgerBrain/LITELLM_MASTER_KEY/credential'"
            )
        keys = list_keys(args.gateway, master_key)

        if args.set_limits is not None:
            inc = [x for x in args.set_limits if not x.startswith("!")] or ["*"]
            exc = [x[1:] for x in args.set_limits if x.startswith("!")]
            picked = [k for k in keys if k["alias"]
                      and any(fnmatch.fnmatchcase(k["alias"], x) for x in inc)
                      and not any(fnmatch.fnmatchcase(k["alias"], x) for x in exc)]
            changes = []
            for k in sorted(picked, key=lambda k: k["alias"]):
                if args.overwrite:
                    new = {**k["model_tpm_limit"], **KEY_MODEL_TPM_LIMIT}
                else:
                    # Keep a value someone set on purpose, e.g. a raised
                    # share for an app key; only fill in missing models.
                    new = {**KEY_MODEL_TPM_LIMIT, **k["model_tpm_limit"]}
                # Requests in progress: --parallel sets it; otherwise fill
                # it in where missing, or reset it with --overwrite.
                par = k["max_parallel_requests"]
                if args.parallel is not None:
                    par = args.parallel
                elif KEY_MAX_PARALLEL and (args.overwrite or par is None):
                    par = KEY_MAX_PARALLEL
                if new != k["model_tpm_limit"] or par != k["max_parallel_requests"]:
                    changes.append((k, new, par))
            print(f"{len(picked)} key(s) match; {len(changes)} need a change.")
            for k, new, par in changes:
                if par != k["max_parallel_requests"]:
                    print(f"  {k['alias']}: requests in progress "
                          f"{k['max_parallel_requests'] or '(no limit)'} -> {par}")
                if new != k["model_tpm_limit"]:
                    print(f"  {k['alias']}: {k['model_tpm_limit'] or '(none)'} -> {new}")
            if not changes:
                return 0
            if not args.apply:
                print("\nDry run. Re-run with --apply to update these keys.")
                return 0
            failed = 0
            for k, new, par in changes:
                try:
                    set_key_limits(
                        args.gateway, master_key, k["token"],
                        tpm=new if new != k["model_tpm_limit"] else None,
                        parallel=par if par != k["max_parallel_requests"] else None)
                    print(f"updated: {k['alias']}")
                except Fatal as e:
                    failed += 1
                    print(f"FAILED: {k['alias']} -- {str(e).splitlines()[0]}")
            print(f"\n{len(changes) - failed} key(s) updated. Key values are "
                  "unchanged, so nobody needs a new key.")
            return 1 if failed else 0

        if args.list:
            teams = {t["id"]: t for t in list_teams_full(args.gateway, master_key)}
            width = max((len(k["alias"]) for k in keys), default=5)
            twidth = max((len(t["alias"]) for t in teams.values()), default=4)
            print(f"{'alias':<{width}}  {'team':<{twidth}}  user_id  can call")
            for k in sorted(keys, key=lambda k: k["alias"]):
                t = teams.get(k["team_id"])
                tname = t["alias"] if t else (k["team_id"] or "(no team)")
                # A key's own list wins over its team's; "all-team-models"
                # (or no list) means it inherits the team's.
                own = [m for m in (k.get("models") or []) if m != "all-team-models"]
                if own:
                    can = f"{own} (key's own list)"
                elif t:
                    can = str(t["models"] or ["every model"])
                else:
                    can = "['every model'] (no team, no list)"
                print(f"{k['alias'] or '(no alias)':<{width}}  {tname:<{twidth}}  "
                      f"{k['user_id'] or '-'}  {can}")
            print(f"\n{len(keys)} key(s)")
            return 0

        by_alias = {k["alias"]: k for k in keys if k["alias"]}
        missing = [a for a in args.revoke if a not in by_alias]
        found = [a for a in args.revoke if a in by_alias]
        if missing:
            print("Not on the gateway (skipping): " + ", ".join(missing))
        if not found:
            print("Nothing to revoke.")
            return 0
        print("Will revoke:")
        for a in found:
            print(f"  - {a}")
        if not args.apply:
            print("\nDry run. Re-run with --apply to delete these.")
            return 0
        for a in found:
            delete_key(args.gateway, master_key, by_alias[a]["token"])
            print(f"deleted from gateway: {a}")
        script = "revoke_in_1password.ps1" if os.name == "nt" else "revoke_in_1password.sh"
        emit_revoke_script(script, found, args.vault)
        run = f".\\{script}" if os.name == "nt" else f"./{script}"
        print(f"\nNow run this from your terminal to remove the 1Password items:\n\n    {run}\n")
        return 0

    if not args.roster:
        p.error("roster CSV required (or --example, --list, --revoke, --set-limits, --set-models, --check-models)")

    rows = filter_teams(read_roster(args.roster))

    if not args.use_op:
        master_key = os.environ.get("LITELLM_MASTER_KEY", "").strip()
        if not master_key:
            raise Fatal(
                "Load the gateway master key from 1Password first. Run this\n"
                "in your own shell -- op trusts your terminal, so the key is\n"
                "never typed or displayed:\n\n"
                "  PowerShell:\n"
                "    $env:LITELLM_MASTER_KEY = op read "
                "'op://BadgerBrain/LITELLM_MASTER_KEY/credential'\n\n"
                "  bash:\n"
                "    export LITELLM_MASTER_KEY=$(op read "
                "'op://BadgerBrain/LITELLM_MASTER_KEY/credential')\n\n"
                "Adjust the op:// path to wherever the master key lives."
            )
    else:
        op_check_signin()
        master_key = op("read", args.master_key_ref)[0]
        if not master_key:
            raise Fatal(f"No value at {args.master_key_ref}")

    teams = list_teams(args.gateway, master_key)
    wanted = sorted({r["team"].strip() for r in rows})
    new_teams = [t for t in wanted if t not in teams]

    # ---- plan ----
    print(f"Gateway : {args.gateway}")
    print(f"Vault   : {args.vault if args.use_op else '(not used)'}")
    print(f"Roster  : {args.roster} ({len(rows)} people, {len(wanted)} teams)")
    print()

    if new_teams:
        print("Teams to create:")
        for t in new_teams:
            print(f"  + {t}")
    else:
        print("Teams: all exist already.")

    todo, skipped = [], []
    if not args.use_op:
        # No vault to check against, so fall back to the gateway's own key
        # aliases. Best effort: if the endpoint shape differs, say so rather
        # than silently minting duplicates.
        existing = existing_key_aliases(args.gateway, master_key)
        if existing is None:
            print("NOTE: could not list existing keys, so re-running this "
                  "roster would mint duplicates. Check the roster first.")
            todo = list(rows)
        else:
            for r in rows:
                alias = item_title(r["team"].strip(), r["netid"].strip())
                (skipped if alias in existing else todo).append(r)
    else:
        for r in rows:
            title = item_title(r["team"].strip(), r["netid"].strip())
            (skipped if op_item_exists(title, args.vault) else todo).append(r)

    print(f"\nKeys to mint: {len(todo)}")
    for r in todo:
        print(f"  + {r['netid']:<12} team={r['team']:<20} rpm={r.get('rpm_limit') or 'default'}"
              f" duration={r.get('duration') or 'none'}")
    if todo and KEY_MAX_PARALLEL:
        print(f"  each with {KEY_MAX_PARALLEL} requests in progress at most")
    if todo and KEY_MODEL_TPM_LIMIT:
        print(f"  each with model_tpm_limit {KEY_MODEL_TPM_LIMIT}")
    if skipped:
        where = args.vault if args.use_op else "the gateway"
        print(f"\nAlready have a key in {where} (skipping): "
              + ", ".join(r["netid"] for r in skipped))

    if not args.apply:
        if args.email and todo:
            subj, body = load_email_template(args.email_template)
            r = todo[0]
            fill = {"{netid}": r["netid"].strip(), "{team}": r["team"].strip(),
                    "{email}": r["email"].strip(), "{expires}": args.expires_in,
                    "{first_name}": first_name(r),
                    "{name}": (r.get("name") or "").strip(),
                    "{link}": "https://share.1password.com/s#<generated at send time>"}
            for k, v in fill.items():
                subj = subj.replace(k, v)
                body = body.replace(k, v)
            to = args.email_override or r["email"].strip()
            print("\n" + "=" * 72)
            print(f"Email preview ({len(todo)} will be sent, this is the first)")
            print("=" * 72)
            print(f"To:      {to}")
            if args.email_override:
                print(f"         (--email-override; real address is {r['email'].strip()})")
            print(f"Subject: {subj}\n")
            print(body)
            print("=" * 72)
            print(f"Template: {args.email_template}")

        print("\nDry run. Re-run with --apply to create these.")
        return 0
    if not todo and not new_teams:
        print("\nNothing to do.")
        return 0

    # ---- apply ----
    print()
    for t in new_teams:
        teams[t] = create_team(args.gateway, master_key, t)
        print(f"created team {t} ({teams[t]})")

    links, pending, failed = [], [], []
    for r in todo:
        netid, team = r["netid"].strip(), r["team"].strip()
        title = item_title(team, netid)
        try:
            key = generate_key(
                args.gateway, master_key, netid, teams[team],
                (r.get("rpm_limit") or "").strip(), (r.get("duration") or "").strip(), team,
            )
        except Fatal as e:
            # Keep going: a key's value is returned exactly once, so
            # aborting here would orphan everything minted so far.
            failed.append((title, str(e).splitlines()[0]))
            print(f"FAILED: {title} -- {str(e).splitlines()[0]}")
            continue
        if not args.use_op:
            pending.append((netid, r["email"].strip(), key, team,
                            first_name(r), (r.get("name") or "").strip()))
            print(f"minted: {netid}")
        else:
            op_item_create(title, args.vault, key, netid, args.gateway,
                           ["litellm", team])
            del key  # the value stays in 1Password, not in this process
            link = op_item_share(title, args.vault, r["email"].strip(),
                                 args.expires_in)
            links.append((netid, r["email"].strip(), link))
            print(f"minted + filed + shared: {netid}")

    if args.use_op:
        with open(args.out, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["netid", "email", "share_link"])
            w.writerows(links)
        print(f"\n{len(links)} key(s) issued. Share links -> {args.out}")
        print("That file holds links, not keys: each is restricted to one "
              "address,")
        print(f"single-view, and expires in {args.expires_in}. Safe to email.")
        return 0

    if failed:
        print(f"\n{len(failed)} key(s) NOT minted:")
        for title, why in failed:
            print(f"  {title}: {why}")
    if not pending:
        print("\nNothing was minted, so there is nothing to file in 1Password.")
        return 1 if failed else 0

    script = args.op_script or ("file_in_1password.ps1" if os.name == "nt"
                                else "file_in_1password.sh")
    email = load_email_template(args.email_template) if args.email else None
    emit_op_script(script, pending, args.vault, args.gateway,
                   args.expires_in, args.view_once,
                   email=email, email_override=args.email_override)
    run = f".\\{script}" if os.name == "nt" else f"./{script}"
    print(f"\n{len(pending)} key(s) minted on the gateway.")
    print(f"\nNow run this from your terminal to finish:\n\n    {run}\n")
    if email:
        who = f"everything to {args.email_override}" if args.email_override else "each person"
        print(f"It files each key in 1Password, shares it, emails {who} via")
        print("Outlook, then deletes itself.", end=" ")
    else:
        print("It files each key in 1Password, shares it with its owner, then")
        print("deletes itself.", end=" ")
    print("Run it from the terminal, not from an editor or")
    print("IDE task: op only trusts the desktop app when a terminal you are")
    print("typing in is its parent, which is the whole reason for this step.")
    print(f"\n!! Until you run it, {script} holds live credentials.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Fatal as e:
        print(f"\nERROR: {e}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
