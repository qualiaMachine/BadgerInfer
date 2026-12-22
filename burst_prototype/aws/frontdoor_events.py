#!/usr/bin/env python3
"""Summary of the front door's event log (./frontdoor.sh events runs this on it).

    python3 frontdoor_events.py [events.jsonl] [--days N]
"""
import calendar
import collections
import json
import os
import re
import sys
import time

# On demand, us-east-2 and us-west-2, Dec 2026 (ec2.env INSTANCE_TYPES).
PER_HOUR = {"g7e.2xlarge": 3.36, "g7e.4xlarge": 4.00, "g7e.8xlarge": 5.27}

args = [a for a in sys.argv[1:] if not a.startswith("--")]
path = args[0] if args else "/var/lib/frontdoor/events.jsonl"
days = float(sys.argv[sys.argv.index("--days") + 1]) if "--days" in sys.argv else 30
since = time.time() - days * 86400
try:
    ev = [e for e in map(json.loads, open(path)) if e["ts"] >= since]
except FileNotFoundError:
    sys.exit("No events yet.")

def when(ts):
    return time.strftime("%m-%d %H:%M", time.gmtime(ts))

count = collections.Counter(e["event"] for e in ev)
refused = collections.Counter(e["reason"] for e in ev if e["event"] == "refused")
fwd = [e for e in ev if e["event"] == "forwarded"]
answered = collections.Counter(e.get("instance") for e in fwd)
ready = [e for e in ev if e["event"] == "gpu_ready"]
gone = [e for e in ev if e["event"] == "gpu_gone"]
od = [e for e in gone if e.get("market", "on-demand") != "spot"]
spot = [e for e in gone if e.get("market") == "spot"]
hours = sum(e["up_s"] for e in od) / 3600
cost = sum(e["up_s"] / 3600 * PER_HOUR.get(e.get("type", "g7e.2xlarge"), 5.27) for e in od)
spot_hours = sum(e["up_s"] for e in spot) / 3600

# This calendar month's GPU hours against the cap in ec2.env (next to this script).
t = time.gmtime()
month_start = calendar.timegm((t.tm_year, t.tm_mon, 1, 0, 0, 0))
try:
    month_ev = [e for e in map(json.loads, open(path)) if e["ts"] >= month_start]
except FileNotFoundError:
    month_ev = []
month_h = sum(e["up_s"] for e in month_ev if e["event"] == "gpu_gone") / 3600
cap = 0.0
try:
    m = re.search(r"^MAX_GPU_HOURS_MONTH=([0-9.]+)", open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "ec2.env")).read(), re.M)
    cap = float(m.group(1)) if m else 0.0
except OSError:
    pass

print(f"This month: {month_h:.1f} GPU hours (finished runs)" + (f" of a {cap:g}-hour cap" if cap else ", no cap"))
print()
print(f"Last {days:g} days (UTC times)")
print(f"  wakes: {count['launch_start']}   got a GPU: {count['launch_ok']}   no GPU free: {count['launch_failed']}")
print(f"  GPU hours (finished runs): on demand {hours:.1f} = about ${cost:.0f};  spot {spot_hours:.1f} (price varies, Cost Explorer)")
print(f"  requests answered on AWS: {len(fwd)}  ({sum(1 for e in fwd if e['status'] == 200 and e['complete'])} complete 200s)")
print(f"  requests refused while AWS wasn't ready: {sum(refused.values())}  "
      + "  ".join(f"{k}={v}" for k, v in refused.most_common()))
if ready:
    cs = sorted(e["cold_start_s"] / 60 for e in ready)
    print(f"  cold start (launch to ready): min {cs[0]:.1f}  median {cs[len(cs) // 2]:.1f}  max {cs[-1]:.1f} min")
by_day = collections.defaultdict(collections.Counter)
for e in ev:
    if e["event"] == "forwarded":
        by_day[time.strftime("%Y-%m-%d", time.gmtime(e["ts"]))]["answered"] += 1
    elif e["event"] == "refused":
        by_day[time.strftime("%Y-%m-%d", time.gmtime(e["ts"]))][e["reason"]] += 1
if by_day:
    print()
    print("Overflow requests by day (UTC): answered on AWS, or refused and why")
    for day in sorted(by_day):
        c = by_day[day]
        no = sum(v for k, v in c.items() if k != "answered")
        why = "  ".join(f"{k}={v}" for k, v in sorted(c.items()) if k != "answered")
        print(f"  {day}  answered {c['answered']:>6}   refused {no:>6}" + (f"  ({why})" if why else ""))
print()
print("Timeline")
for e in ev:
    k = e["event"]
    if k == "launch_start":
        print(f"  {when(e['ts'])}  wake ({e.get('reason')})")
    elif k == "launch_ok":
        print(f"  {when(e['ts'])}    got {e.get('instance')} in {e.get('region')} after {e['seconds']} s; zones: {'; '.join(e['zones'])}")
    elif k == "launch_failed":
        print(f"  {when(e['ts'])}    NO GPU after {e['seconds']} s; zones: {'; '.join(e['zones'])}")
    elif k == "gpu_ready":
        print(f"  {when(e['ts'])}    ready, {e['cold_start_s'] / 60:.1f} min after launch ({e.get('type', '')} {e.get('market', '')} in {e.get('zone')})")
    elif k == "gpu_unhealthy":
        print(f"  {when(e['ts'])}    vLLM stopped answering on {e['instance']}")
    elif k == "deadman_renew_failed":
        print(f"  {when(e['ts'])}    COULD NOT push out the AWS-side deletion time of {e['instance']}: ./frontdoor.sh logs")
    elif k == "cap_reached":
        print(f"  {when(e['ts'])}  MONTHLY CAP REACHED ({e['used_hours']} of {e['cap_hours']:g} h): nothing more goes to AWS this month")
    elif k == "gpu_gone":
        print(f"  {when(e['ts'])}  {e.get('instance', 'GPU server')} gone, ran {e['up_s'] / 3600:.2f} h{' (spot)' if e.get('market') == 'spot' else ''}, answered {answered[e.get('instance')]} requests")
