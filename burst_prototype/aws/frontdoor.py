#!/usr/bin/env python3
"""Front door for the burst GPU servers. Runs on a small always-on instance.

- Listens on HTTPS 443. Only the gateway can reach it (security group).
- Rejects any request without the vLLM API key, before doing anything else.
- A GPU server up and healthy: forwards the request to it and streams the
  answer back.
- No GPU server ready: answers 503 at once, so the gateway fails fast
  instead of hanging. WAKE_REQUESTS such requests within WAKE_WINDOW_S
  seconds launch a GPU server (./start.sh --no-follow). Each GPU server
  shuts itself down when idle.
- Up to MAX_GPU_INSTANCES GPU servers. Requests go to the oldest one with a
  free slot (SEQS_PER_INSTANCE at once each), so newer ones empty out and
  shut down when load drops. When every one is full, requests are still
  forwarded, to the least busy, and WAKE_REQUESTS of them within
  WAKE_WINDOW_S launch another.
- Monthly cap: once MAX_GPU_HOURS_MONTH GPU hours are used this calendar
  month, it launches nothing more and forwards nothing more until the next
  month. A running GPU server finishes what it has and shuts down idle.
- Each GPU server has an AWS-side schedule that deletes it if it hangs. While
  a server is healthy and getting requests, this pushes that time out to
  DEADMAN_MINUTES from now (./deadman.sh), so one in use is never deleted.

Every event that matters for judging bursting (launch attempts and their
result, cold-start time, GPU uptime, requests forwarded or refused) is
appended as one JSON line to EVENTS. ./frontdoor.sh events summarises it.
The file is copied to S3 every minute (frontdoor/events.jsonl in the first
region's bucket) and fetched back when this server is rebuilt, because the
monthly cap is counted from it.

Settings come from ec2.env (the systemd unit sources it). Logs: journalctl -u frontdoor.
"""
import asyncio
import calendar
import collections
import hmac
import json
import logging
import os
import re
import ssl
import time

import aiohttp
import boto3
import botocore.exceptions
from aiohttp import web

REGIONS = os.environ["REGIONS"].split()
PREFIX = os.environ["PREFIX"]
GPU_PORT = int(os.environ["PORT"])
KEY_PARAM = os.environ["KEY_PARAM"]
WAKE_REQUESTS = int(os.environ.get("WAKE_REQUESTS", "3"))
WAKE_WINDOW_S = int(os.environ.get("WAKE_WINDOW_S", "120"))
RETRY_LAUNCH_S = int(os.environ.get("RETRY_LAUNCH_S", "300"))
DEADMAN_MINUTES = int(os.environ.get("DEADMAN_MINUTES", "60"))
RENEW_S = DEADMAN_MINUTES * 60 / 4  # how often a GPU server in use has its deletion time pushed out
MAX_GPU_HOURS_MONTH = float(os.environ.get("MAX_GPU_HOURS_MONTH", "0"))  # 0 = no cap
MAX_GPU_INSTANCES = max(1, int(os.environ.get("MAX_GPU_INSTANCES", "1")))
SEQS_PER_INSTANCE = max(1, int(os.environ.get("SEQS_PER_INSTANCE", "8")))
SCRIPTS = os.environ.get("SCRIPTS", "/opt/burst/ec2")
TLS = os.environ.get("TLS_DIR", "/etc/frontdoor-tls")
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "443"))
EVENTS = os.environ.get("EVENTS", "/var/lib/frontdoor/events.jsonl")
# The event log's permanent copy: one file in the first region's bucket (the
# front door's own region). The monthly cap is counted from this log, so it
# has to outlive this server.
EVENTS_KEY = "frontdoor/events.jsonl"
BACKUP_EVERY_S = int(os.environ.get("BACKUP_EVERY_S", "60"))

# Headers that belong to one connection, not the request.
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te",
       "trailer", "trailers", "transfer-encoding", "upgrade", "host", "content-length"}

log = logging.getLogger("frontdoor")


def event(kind, **fields):
    """One JSON line per event: the record for judging how bursting works out."""
    line = json.dumps({"ts": round(time.time(), 1), "event": kind, **fields})
    try:
        os.makedirs(os.path.dirname(EVENTS), exist_ok=True)
        with open(EVENTS, "a") as f:
            f.write(line + "\n")
    except OSError:
        log.exception("can't write %s", EVENTS)
    if kind == "gpu_gone":
        S.month_done = None  # the month's finished hours changed: recount
    if kind not in ("forwarded", "refused"):
        log.info("event %s", line)

ec2 = {r: boto3.client("ec2", region_name=r) for r in REGIONS}
s3 = boto3.client("s3", region_name=REGIONS[0])
EVENTS_BUCKET = os.environ.get("EVENTS_BUCKET") or "%s-%s-%s" % (
    PREFIX, boto3.client("sts", region_name=REGIONS[0]).get_caller_identity()["Account"], REGIONS[0])
API_KEY = boto3.client("ssm", region_name=REGIONS[0]).get_parameter(
    Name=KEY_PARAM, WithDecryption=True)["Parameter"]["Value"]


class State:
    gpus = []             # live GPU servers, oldest first: {"id", "region", "state", "ip", ...}
    ready = set()         # ids of those whose vLLM answers /health
    busy = collections.Counter()  # id -> requests in progress on it
    wake_started = {}     # id -> when the launch that got it began
    last_used = {}        # id -> when a request was last sent to it, or finished on it
    renewed = {}          # id -> when its AWS-side deletion time was last pushed out
    launching = False
    last_failed_launch = 0.0
    last_launch_result = ""
    demand = collections.deque()  # times of requests no GPU server had a free slot for
    cap_logged = ""       # month ("2026-12") the cap_reached event was last logged
    history_ok = False    # the event log is complete: nothing in S3 is missing from it
    restore_pending = False  # the log was missing at boot and S3 hasn't answered yet
    backed_up = None      # (size, mtime) of the event log as last copied to S3
    last_backup = 0.0     # when that copy was made
    month_done = None     # (month start, seconds of finished GPU runs in it), so the
                          # event log isn't re-read on every refused request


S = State()


def find_gpus():
    found = []
    for region, client in ec2.items():
        res = client.describe_instances(Filters=[
            {"Name": "tag:Project", "Values": [PREFIX]},
            {"Name": "tag:Role", "Values": ["gpu"]},
            {"Name": "instance-state-name", "Values": ["pending", "running"]}])
        for rsv in res["Reservations"]:
            for i in rsv["Instances"]:
                found.append({"id": i["InstanceId"], "type": i["InstanceType"], "market": i.get("InstanceLifecycle", "on-demand"),
                              "region": region, "state": i["State"]["Name"],
                              "ip": i.get("PublicIpAddress"), "zone": i["Placement"]["AvailabilityZone"],
                              "launched": i["LaunchTime"].timestamp()})
    return sorted(found, key=lambda g: (g["launched"], g["id"]))


async def healthy(app, gpu):
    if gpu["state"] != "running" or not gpu["ip"]:
        return False
    try:
        async with app["http"].get(f"https://{gpu['ip']}:{GPU_PORT}/health", ssl=False,
                                   timeout=aiohttp.ClientTimeout(total=3)) as r:
            return r.status == 200
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return False


async def watch(app):
    """Every 10 s: which GPU servers exist, and does vLLM answer on each?"""
    while True:
        try:
            gpus = await asyncio.to_thread(find_gpus)
            checks = await asyncio.gather(*(healthy(app, g) for g in gpus))
            ready = {g["id"] for g, ok in zip(gpus, checks) if ok}
            old, new = {g["id"]: g for g in S.gpus}, {g["id"]: g for g in gpus}
            if ready != S.ready or old.keys() != new.keys():
                log.info("GPU servers: %s, ready: %s", gpus, sorted(ready))
            now = time.time()
            for i, g in old.items():
                if i not in new:
                    event("gpu_gone", instance=i, type=g["type"], market=g["market"],
                          region=g["region"], up_s=round(now - g["launched"]))
                    for d in (S.busy, S.wake_started, S.last_used, S.renewed):
                        d.pop(i, None)
                    asyncio.get_running_loop().create_task(deadman(g, "--delete"))
            for i in ready - S.ready:
                g = new[i]
                event("gpu_ready", instance=i, type=g["type"], market=g["market"], region=g["region"], zone=g["zone"],
                      cold_start_s=round(now - g["launched"]),
                      since_wake_s=round(now - S.wake_started[i]) if i in S.wake_started else None)
            for i in (S.ready - ready) & new.keys():
                event("gpu_unhealthy", instance=i)
            S.gpus, S.ready = gpus, ready
        except Exception:
            log.exception("watch failed")
        await asyncio.sleep(10)


async def deadman(gpu, *extra):
    """Push a GPU server's AWS-side deletion time out, or with --delete remove
    the schedule. True if it worked."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "bash", "./deadman.sh", gpu["region"], gpu["id"], *extra, cwd=SCRIPTS,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out, _ = await proc.communicate()
        if proc.returncode != 0:
            log.warning("deadman.sh %s %s failed: %s", gpu["id"], extra, out.decode(errors="replace").strip()[-300:])
        return proc.returncode == 0
    except Exception:
        log.exception("deadman.sh %s", gpu["id"])
        return False


async def keep_alive():
    """A GPU server that is healthy and has had requests since its deletion
    time was last set gets that time pushed out, every RENEW_S at most. One
    that hangs or sits unused is left to the schedule."""
    while True:
        try:
            now = time.time()
            for g in list(S.gpus):
                i = g["id"]
                last = S.renewed.get(i, 0)
                if i in S.ready and now - last >= RENEW_S and (S.busy[i] > 0 or S.last_used.get(i, 0) > last):
                    if await deadman(g):
                        S.renewed[i] = now
                    else:  # try again in 5 minutes, and leave a trace: unfixed, a server in use gets deleted
                        S.renewed[i] = now - RENEW_S + min(300, RENEW_S)
                        event("deadman_renew_failed", instance=i)
        except Exception:
            log.exception("keep_alive failed")
        await asyncio.sleep(min(60, RENEW_S / 3))


def gpu_hours_this_month():
    """GPU server hours this calendar month (UTC): finished runs from the event
    log, plus those running now."""
    t = time.gmtime()
    month_start = calendar.timegm((t.tm_year, t.tm_mon, 1, 0, 0, 0))
    if S.month_done and S.month_done[0] == month_start:
        secs = S.month_done[1]
    else:
        secs = 0.0
        try:
            with open(EVENTS) as f:
                for line in f:
                    if '"gpu_gone"' not in line:
                        continue
                    e = json.loads(line)
                    if e["ts"] >= month_start:
                        secs += e.get("up_s", 0)
            S.month_done = (month_start, secs)
        except FileNotFoundError:
            S.month_done = (month_start, 0.0)  # nothing logged yet
        except (OSError, ValueError):
            log.exception("can't read %s", EVENTS)
    for g in S.gpus:
        secs += max(0.0, time.time() - max(g["launched"], month_start))
    return secs / 3600


def restore_events():
    """On a new server the local event log is missing: fetch the S3 copy and
    put it in front of anything logged since boot. Until this has succeeded
    (or S3 is known to hold no copy), nothing is launched and nothing is
    uploaded: an incomplete log would undercount the month's GPU hours, and
    uploading it would overwrite the real history."""
    if S.history_ok:
        return
    if os.path.exists(EVENTS) and not S.restore_pending:
        S.history_ok = True  # same server as before (restart or update)
        return
    S.restore_pending = True
    try:
        old = s3.get_object(Bucket=EVENTS_BUCKET, Key=EVENTS_KEY)["Body"].read()
    except botocore.exceptions.ClientError as e:
        if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
            S.history_ok, S.restore_pending = True, False
            log.info("no event log in s3://%s/%s yet; starting a new one", EVENTS_BUCKET, EVENTS_KEY)
        else:
            log.error("can't fetch the event log from s3://%s/%s (%s); not launching until it's restored",
                      EVENTS_BUCKET, EVENTS_KEY, e)
        return
    except Exception as e:
        log.error("can't fetch the event log from S3 (%r); not launching until it's restored", e)
        return
    new = b""
    if os.path.exists(EVENTS):
        with open(EVENTS, "rb") as f:
            new = f.read()
    os.makedirs(os.path.dirname(EVENTS), exist_ok=True)
    with open(EVENTS + ".tmp", "wb") as f:
        f.write(old if old.endswith(b"\n") or not old else old + b"\n")
        f.write(new)
    os.replace(EVENTS + ".tmp", EVENTS)
    S.month_done = None
    S.history_ok, S.restore_pending = True, False
    log.info("event log restored from s3://%s/%s (%d bytes)", EVENTS_BUCKET, EVENTS_KEY, len(old))


def backup_events():
    """Copy the event log to S3 if it changed since the last copy."""
    restore_events()
    if not S.history_ok or not os.path.exists(EVENTS):
        return
    st = os.stat(EVENTS)
    if (st.st_size, st.st_mtime) == S.backed_up:
        return
    try:
        s3.upload_file(EVENTS, EVENTS_BUCKET, EVENTS_KEY)
        S.backed_up, S.last_backup = (st.st_size, st.st_mtime), time.time()
    except Exception as e:
        log.error("can't copy the event log to s3://%s/%s: %r", EVENTS_BUCKET, EVENTS_KEY, e)


async def backup_loop():
    while True:
        await asyncio.to_thread(backup_events)
        await asyncio.sleep(BACKUP_EVERY_S)


def hours_left():
    """Hours of the monthly cap left, or None when there's no cap."""
    if MAX_GPU_HOURS_MONTH <= 0:
        return None
    return max(0.0, MAX_GPU_HOURS_MONTH - gpu_hours_this_month())


def over_cap():
    left = hours_left()
    if left is None or left > 0:
        return False
    month = time.strftime("%Y-%m", time.gmtime())
    if S.cap_logged != month:  # once a month, not on every refused request
        S.cap_logged = month
        event("cap_reached", cap_hours=MAX_GPU_HOURS_MONTH, used_hours=round(gpu_hours_this_month(), 2))
    return True


async def launch(reason):
    S.launching = True
    started = time.time()
    event("launch_start", reason=reason)
    try:
        proc = await asyncio.create_subprocess_exec(
            "bash", "./start.sh", "--no-follow", cwd=SCRIPTS,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out, _ = await proc.communicate()
        text = out.decode(errors="replace")
        log.info("start.sh exit %s:\n%s", proc.returncode, text)
        S.last_launch_result = text.strip().splitlines()[-1] if text.strip() else ""
        # Every zone tried, and what AWS said: "us-east-2c   GOT ONE: i-..." or "...InsufficientInstanceCapacity".
        zones = [ln.strip() for ln in text.splitlines()
                 if ln.startswith("  ") and ln.split() and "-" in ln.split()[0]]
        if proc.returncode != 0:
            event("launch_failed", seconds=round(time.time() - started), zones=zones,
                  result=S.last_launch_result)
            S.last_failed_launch = time.time()
        else:
            got = re.search(r"GOT ONE: (i-[0-9a-f]+)", text)
            new = got.group(1) if got else None
            if new:
                S.wake_started[new] = started
                S.renewed[new] = time.time()  # start.sh set its deletion time
            S.gpus = await asyncio.to_thread(find_gpus)
            event("launch_ok", seconds=round(time.time() - started), zones=zones, instance=new,
                  region=next((g["region"] for g in S.gpus if g["id"] == new), None))
    finally:
        S.launching = False


def room_to_launch():
    return not S.launching and len(S.gpus) < MAX_GPU_INSTANCES and S.history_ok


def note_demand():
    """A request no GPU server had a free slot for. Enough of them launch one
    more, but not while an earlier one is still starting."""
    now = time.time()
    S.demand.append(now)
    while S.demand and now - S.demand[0] > WAKE_WINDOW_S:
        S.demand.popleft()
    if (len(S.demand) >= WAKE_REQUESTS and room_to_launch()
            and all(g["id"] in S.ready for g in S.gpus)
            and now - S.last_failed_launch > RETRY_LAUNCH_S and not over_cap()):
        S.demand.clear()
        asyncio.get_running_loop().create_task(
            launch("demand" if not S.gpus else "demand: %d full" % len(S.gpus)))


def candidates():
    """Ready GPU servers in the order to try them: those with a free slot,
    oldest first, then the full ones, least busy first."""
    ready = [g for g in S.gpus if g["id"] in S.ready and g["ip"]]
    free = [g for g in ready if S.busy[g["id"]] < SEQS_PER_INSTANCE]
    full = sorted((g for g in ready if S.busy[g["id"]] >= SEQS_PER_INSTANCE), key=lambda g: S.busy[g["id"]])
    return free + full


def unavailable():
    if over_cap():
        why, reason = "BadgerInfer burst server: this month's GPU hours are used up.", "cap"
    elif S.gpus or S.launching:
        why, reason = "BadgerInfer burst server is starting (about 7 minutes).", "starting"
    elif not S.history_ok:
        why, reason = "BadgerInfer burst server: usage history not loaded yet.", "no_history"
    elif time.time() - S.last_failed_launch <= RETRY_LAUNCH_S:
        why, reason = "BadgerInfer burst server: no GPU free on AWS right now.", "no_gpu"
    else:
        why, reason = "BadgerInfer burst server is asleep.", "asleep"
    event("refused", reason=reason)
    return web.json_response({"error": {"message": why, "type": "service_unavailable", "code": "503"}},
                             status=503, headers={"Retry-After": "60"})


def status():
    left = hours_left()
    return {"gpus": [dict(g, ready=g["id"] in S.ready, busy=S.busy[g["id"]]) for g in S.gpus],
            "max_instances": MAX_GPU_INSTANCES,
            "ready": bool(S.ready), "launching": S.launching,
            "gpu_hours_this_month": round(gpu_hours_this_month(), 2),
            "monthly_cap_hours": MAX_GPU_HOURS_MONTH or None,
            "cap_hours_left": None if left is None else round(left, 2),
            "history_ok": S.history_ok,
            "events_backup_age_s": int(time.time() - S.last_backup) if S.last_backup else None,
            "demand_in_window": len(S.demand), "wake_requests": WAKE_REQUESTS,
            "last_launch_result": S.last_launch_result,
            "retry_blocked_s": max(0, int(RETRY_LAUNCH_S - (time.time() - S.last_failed_launch)))}


async def handle(request):
    if not hmac.compare_digest(request.headers.get("Authorization", ""), "Bearer " + API_KEY):
        return web.json_response({"error": {"message": "invalid API key", "code": "401"}}, status=401)
    if request.path == "/frontdoor/status":
        return web.json_response(status())
    if request.path == "/frontdoor/wake":
        if room_to_launch() and not over_cap():
            S.launching = True  # so the status below already says so
            asyncio.get_running_loop().create_task(launch("by hand"))
        return web.json_response(status())
    order = [] if over_cap() else candidates()  # over the cap: nothing new goes to AWS
    if not order:
        note_demand()
        return unavailable()
    if S.busy[order[0]["id"]] >= SEQS_PER_INSTANCE:
        note_demand()  # every GPU server is full: counts toward launching another

    headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP}
    body = await request.read()
    upstream = gid = None
    for g in order:
        gid = g["id"]
        S.busy[gid] += 1  # from here: a non-streamed answer sends nothing until it's done
        S.last_used[gid] = time.time()
        try:
            upstream = await request.app["http"].request(
                request.method, f"https://{g['ip']}:{GPU_PORT}{request.rel_url}", headers=headers, data=body, ssl=False,
                timeout=aiohttp.ClientTimeout(total=None, connect=5, sock_read=900))
            break
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            S.busy[gid] -= 1
            log.warning("GPU server %s unreachable: %r", gid, e)
            S.ready.discard(gid)
        except BaseException:
            S.busy[gid] -= 1
            raise
    if upstream is None:
        note_demand()
        return unavailable()
    t0 = time.time()
    ok = False
    try:
        async with upstream:
            resp = web.StreamResponse(status=upstream.status, headers={
                k: v for k, v in upstream.headers.items() if k.lower() not in HOP})
            await resp.prepare(request)
            async for chunk in upstream.content.iter_any():
                await resp.write(chunk)
            await resp.write_eof()
            ok = True
            return resp
    finally:
        S.busy[gid] -= 1
        S.last_used[gid] = time.time()
        event("forwarded", path=request.path, status=upstream.status, seconds=round(time.time() - t0, 1),
              complete=ok, instance=gid)


async def startup(app):
    app["http"] = aiohttp.ClientSession(auto_decompress=False)
    app["watch"] = asyncio.get_running_loop().create_task(watch(app))
    app["backup"] = asyncio.get_running_loop().create_task(backup_loop())
    app["keep_alive"] = asyncio.get_running_loop().create_task(keep_alive())


async def cleanup(app):
    app["watch"].cancel()
    app["backup"].cancel()
    app["keep_alive"].cancel()
    await app["http"].close()
    backup_events()  # last copy before a restart or shutdown


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    restore_events()
    app = web.Application(client_max_size=64 * 1024 * 1024)
    app.router.add_route("*", "/{tail:.*}", handle)
    app.on_startup.append(startup)
    app.on_cleanup.append(cleanup)
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(f"{TLS}/cert.pem", f"{TLS}/key.pem")
    log.info("front door on :%d, regions %s, wake after %d requests in %d s",
             LISTEN_PORT, REGIONS, WAKE_REQUESTS, WAKE_WINDOW_S)
    web.run_app(app, port=LISTEN_PORT, ssl_context=ctx, access_log=None)


if __name__ == "__main__":
    main()
