#!/usr/bin/env sh
# Start an Antigravity-backed agent line on Mother Sphere.
# usage: start-antigravity-line.sh <system-id> [sphere_bridge.py args...]
#   e.g. start-antigravity-line.sh myline-agy --cwd ~/work --intro "Agent on this machine — Antigravity CLI" \
#          --auto-approve
set -eu
sid=${1:?usage: start-antigravity-line.sh <system-id> [bridge args...]}
shift
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
bridge="${SPHERE_BRIDGE_DIR:-$here/..}/sphere_bridge.py"
exec "${SPHERE_BRIDGE_PYTHON:-python3}" "$bridge" \
  --sphere "${SPHERE_URL:-http://100.125.64.7:5090}" \
  --harness antigravity --system "$sid" "$@"
