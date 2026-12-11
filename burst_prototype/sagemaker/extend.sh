#!/usr/bin/env bash
# Push the dead-man's switch out to N hours from now (default LIFETIME_HOURS).
# Usage: ./extend.sh 2
source "$(dirname "$0")/common.sh"
arm_deadman "${1:-$LIFETIME_HOURS}"
