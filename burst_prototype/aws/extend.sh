#!/usr/bin/env bash
# Pushes both shutdown deadlines out: ./extend.sh 2 = 2 hours from now.
# With several servers running: BURST_INSTANCE=i-0abc ./extend.sh 2
source "$(dirname "$0")/common.sh"
h="${1:?usage: ./extend.sh HOURS}"
find_instance
on_instance "$ID" "shutdown -c 2>/dev/null; shutdown -h +$((h * 60)) 'burst lifetime reached' && echo 'server shuts down in ${h} h'"
t="$(date -u -d "+${h} hours 10 minutes" +%Y-%m-%dT%H:%M:%S)"
arm_deadman "$ID" "$t"
echo "AWS terminates it at ${t} UTC at the latest. The idle shutdown and the nightly backstop still apply."
