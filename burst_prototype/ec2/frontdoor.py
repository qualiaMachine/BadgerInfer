#!/usr/bin/env python3
"""Front door for the burst GPU server. Runs on a small always-on instance.

- Listens on HTTPS 443. Only the gateway can reach it (security group).
- Rejects any request without the vLLM API key, before doing anything else.
- GPU server up and healthy: forwards the request to it and streams the
  answer back.
- GPU server asleep or booting: answers 503 at once, so the gateway fails
  fast instead of hanging. WAKE_REQUESTS such requests within WAKE_WINDOW_S
  seconds launch the GPU server (./start.sh --no-follow). The GPU server
  shuts itself down when idle.
- Monthly cap: once MAX_GPU_HOURS_MONTH GPU hours are used this calendar
  month, it launches nothing more until the next month, and each launch is
  given only the hours left (start.sh --hours).

Every event that matters for judging bursting (launch attempts and their
result, cold-start time, GPU uptime, requests forwarded or refused) is
appended as one JSON line to EVENTS. ./frontdoor.sh events summarises it.

Settings come from ec2.env (the systemd unit sources it). Logs: journalctl -u frontdoor.
"""
import asyncio
import calendar
import collections
import hmac
import json
import logging
import math
import os
import ssl
import time

import aiohttp
import boto3
from aiohttp import web

REGIONS = os.environ["REGIONS"].split()
PREFIX = os.environ["PREFIX"]
GPU_PORT = int(os.environ["PORT"])
KEY_PARAM = os.environ["KEY_PARAM"]
WAKE_REQUESTS = int(os.environ.get("WAKE_REQUESTS", "3"))
WAKE_WINDOW_S = int(os.environ.get("WAKE_WINDOW_S", "120"))
RETRY_LAUNCH_S = int(os.environ.get("RETRY_LAUNCH_S", "300"))
LIFETIME_HOURS = int(os.environ.get("LIFETIME_HOURS", "4"))
MAX_GPU_HOURS_MONTH = float(os.environ.get("MAX_GPU_HOURS_MONTH", "0"))  # 0 = no cap
SCRIPTS = os.environ.get("SCRIPTS", "/opt/burst/ec2")
TLS = os.environ.get("TLS_DIR", "/etc/frontdoor-tls")
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "443"))
EVENTS = os.environ.get("EVENTS", "/var/lib/frontdoor/events.jsonl")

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
    if kind not in ("forwarded", "refused"):
        log.info("event %s", line)

ec2 = {r: boto3.client("ec2", region_name=r) for r in REGIONS}
API_KEY = boto3.client("ssm", region_name=REGIONS[0]).get_parameter(
    Name=KEY_PARAM, WithDecryption=True)["Parameter"]["Value"]


class State:
    gpu = None            # {"id", "region", "state", "ip"} of the live GPU server, or None
    ready = False         # vLLM answers /health
    launching = False
    last_failed_launch = 0.0
    last_launch_result = ""
    launch_started = 0.0  # when the current GPU server's launch began (0 if started by hand)
    demand = collections.deque()  # times of requests that arrived while asleep
    cap_logged = ""       # month ("2026-12") the cap_reached event was last logged


S = State()


def find_gpu():
    for region, client in ec2.items():
        res = client.describe_instances(Filters=[
            {"Name": "tag:Project", "Values": [PREFIX]},
            {"Name": "tag:Role", "Values": ["gpu"]},
            {"Name": "instance-state-name", "Values": ["pending", "running"]}])
        for rsv in res["Reservations"]:
            for i in rsv["Instances"]:
                return {"id": i["InstanceId"], "type": i["InstanceType"], "market": i.get("InstanceLifecycle", "on-demand"),
                        "region": region, "state": i["State"]["Name"],
                        "ip": i.get("PublicIpAddress"), "zone": i["Placement"]["AvailabilityZone"],
                        "launched": i["LaunchTime"].timestamp()}
    return None


async def watch(app):
    """Every 10 s: is there a GPU server, and does vLLM answer?"""
    while True:
        try:
            gpu = await asyncio.to_thread(find_gpu)
            ready = False
            if gpu and gpu["state"] == "running" and gpu["ip"]:
                try:
                    async with app["http"].get(f"https://{gpu['ip']}:{GPU_PORT}/health", ssl=False,
                                               timeout=aiohttp.ClientTimeout(total=3)) as r:
                        ready = r.status == 200
                except (aiohttp.ClientError, asyncio.TimeoutError):
                    pass
            old_id, new_id = (S.gpu or {}).get("id"), (gpu or {}).get("id")
            if ready != S.ready or old_id != new_id:
                log.info("GPU server: %s, ready=%s", gpu, ready)
            if old_id and old_id != new_id:
                up = time.time() - S.gpu["launched"]
                event("gpu_gone", instance=old_id, type=S.gpu["type"], market=S.gpu["market"],
                      region=S.gpu["region"], up_s=round(up))
            if ready and not S.ready and gpu:
                event("gpu_ready", instance=new_id, type=gpu["type"], market=gpu["market"], region=gpu["region"], zone=gpu["zone"],
                      cold_start_s=round(time.time() - gpu["launched"]),
                      since_wake_s=round(time.time() - S.launch_started) if S.launch_started else None)
            if ready is False and S.ready and gpu and old_id == new_id:
                event("gpu_unhealthy", instance=new_id)
            S.gpu, S.ready = gpu, ready
        except Exception:
            log.exception("watch failed")
        await asyncio.sleep(10)


def gpu_hours_this_month():
    """GPU server hours this calendar month (UTC): finished runs from the event
    log, plus the one running now."""
    t = time.gmtime()
    month_start = calendar.timegm((t.tm_year, t.tm_mon, 1, 0, 0, 0))
    secs = 0.0
    try:
        with open(EVENTS) as f:
            for line in f:
                if '"gpu_gone"' not in line:
                    continue
                e = json.loads(line)
                if e["ts"] >= month_start:
                    secs += e.get("up_s", 0)
    except (OSError, ValueError):
        log.exception("can't read %s", EVENTS)
    if S.gpu:
        secs += max(0.0, time.time() - max(S.gpu["launched"], month_start))
    return secs / 3600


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
    S.launch_started = time.time()
    left = hours_left()
    hours = LIFETIME_HOURS if left is None else max(1, min(LIFETIME_HOURS, math.ceil(left)))
    event("launch_start", reason=reason, lifetime_hours=hours)
    try:
        proc = await asyncio.create_subprocess_exec(
            "bash", "./start.sh", "--no-follow", "--hours", str(hours), cwd=SCRIPTS,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out, _ = await proc.communicate()
        text = out.decode(errors="replace")
        log.info("start.sh exit %s:\n%s", proc.returncode, text)
        S.last_launch_result = text.strip().splitlines()[-1] if text.strip() else ""
        # Every zone tried, and what AWS said: "us-east-2c   GOT ONE: i-..." or "...InsufficientInstanceCapacity".
        zones = [ln.strip() for ln in text.splitlines()
                 if ln.startswith("  ") and ln.split() and "-" in ln.split()[0]]
        if proc.returncode != 0:
            event("launch_failed", seconds=round(time.time() - S.launch_started), zones=zones,
                  result=S.last_launch_result)
            S.last_failed_launch = time.time()
            S.launch_started = 0.0
        else:
            S.gpu = await asyncio.to_thread(find_gpu)
            event("launch_ok", seconds=round(time.time() - S.launch_started), zones=zones,
                  instance=(S.gpu or {}).get("id"), region=(S.gpu or {}).get("region"))
    finally:
        S.launching = False


def note_demand():
    now = time.time()
    S.demand.append(now)
    while S.demand and now - S.demand[0] > WAKE_WINDOW_S:
        S.demand.popleft()
    if (len(S.demand) >= WAKE_REQUESTS and not S.launching and S.gpu is None
            and now - S.last_failed_launch > RETRY_LAUNCH_S and not over_cap()):
        S.demand.clear()
        asyncio.get_running_loop().create_task(launch("demand"))


def unavailable():
    if S.gpu or S.launching:
        why, reason = "BadgerInfer burst server is starting (about 7 minutes).", "starting"
    elif over_cap():
        why, reason = "BadgerInfer burst server: this month's GPU hours are used up.", "cap"
    elif time.time() - S.last_failed_launch <= RETRY_LAUNCH_S:
        why, reason = "BadgerInfer burst server: no GPU free on AWS right now.", "no_gpu"
    else:
        why, reason = "BadgerInfer burst server is asleep.", "asleep"
    event("refused", reason=reason)
    return web.json_response({"error": {"message": why, "type": "service_unavailable", "code": "503"}},
                             status=503, headers={"Retry-After": "60"})


def status():
    left = hours_left()
    return {"gpu": S.gpu, "ready": S.ready, "launching": S.launching,
            "gpu_hours_this_month": round(gpu_hours_this_month(), 2),
            "monthly_cap_hours": MAX_GPU_HOURS_MONTH or None,
            "cap_hours_left": None if left is None else round(left, 2),
            "demand_in_window": len(S.demand), "wake_requests": WAKE_REQUESTS,
            "last_launch_result": S.last_launch_result,
            "retry_blocked_s": max(0, int(RETRY_LAUNCH_S - (time.time() - S.last_failed_launch)))}


async def handle(request):
    if not hmac.compare_digest(request.headers.get("Authorization", ""), "Bearer " + API_KEY):
        return web.json_response({"error": {"message": "invalid API key", "code": "401"}}, status=401)
    if request.path == "/frontdoor/status":
        return web.json_response(status())
    if request.path == "/frontdoor/wake":
        if not S.launching and S.gpu is None and not over_cap():
            S.launching = True  # so the status below already says so
            asyncio.get_running_loop().create_task(launch("by hand"))
        return web.json_response(status())
    if not (S.ready and S.gpu):
        note_demand()
        return unavailable()

    url = f"https://{S.gpu['ip']}:{GPU_PORT}{request.rel_url}"
    headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP}
    body = await request.read()
    try:
        upstream = await request.app["http"].request(
            request.method, url, headers=headers, data=body, ssl=False,
            timeout=aiohttp.ClientTimeout(total=None, connect=5, sock_read=900))
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        log.warning("GPU server unreachable: %r", e)
        S.ready = False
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
        event("forwarded", path=request.path, status=upstream.status, seconds=round(time.time() - t0, 1),
              complete=ok)


async def startup(app):
    app["http"] = aiohttp.ClientSession(auto_decompress=False)
    app["watch"] = asyncio.get_running_loop().create_task(watch(app))


async def cleanup(app):
    app["watch"].cancel()
    await app["http"].close()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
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
