#!/bin/sh
# Integration check for the gnome-custom shortcut route on a headless display.
#
# Runs the real linux-gtk workspace under broadwayd (no host window, no host
# GNOME settings written) and asserts: portal registration disabled, one
# dispatch per desktop command, misrouted "Global shortcuts active" ignored,
# and the shortcuts enable switch closing/reopening the endpoint.
#
# Usage: ./scripts/verify-shortcut-route.sh   (requires broadwayd, python3-gi)
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
command -v broadwayd >/dev/null 2>&1 || { echo "broadwayd is required" >&2; exit 2; }
command -v python3 >/dev/null 2>&1 || { echo "python3 is required" >&2; exit 2; }

DISPLAY_NUM=:5
broadwayd "$DISPLAY_NUM" >/tmp/ss-broadway-route.log 2>&1 &
BROADWAY_PID=$!
trap 'kill "$BROADWAY_PID" 2>/dev/null || true' EXIT INT TERM
sleep 1

GDK_BACKEND=broadway BROADWAY_DISPLAY="$DISPLAY_NUM" \
    python3 "$ROOT/scripts/route_integration_check.py"
