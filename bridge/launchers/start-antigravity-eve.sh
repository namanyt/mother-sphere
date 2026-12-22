#!/usr/bin/env sh
# Start an Antigravity-backed Eve line on Mother Sphere.
# usage: start-antigravity-eve.sh <system-id> [eve_bridge.py args...]
#   e.g. start-antigravity-eve.sh tablet --cwd ~/work --intro "Tablet via Antigravity" \
#          --models "gemini-3-pro,gemini-3-flash"
set -eu
sid=${1:?usage: start-antigravity-eve.sh <system-id> [bridge args...]}
shift
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
bridge="${EVE_BRIDGE_DIR:-$here/..}/eve_bridge.py"
exec "${EVE_BRIDGE_PYTHON:-python3}" "$bridge" \
  --sphere "${EVE_SPHERE_URL:-http://100.125.64.7:5090}" \
  --harness antigravity --system "$sid" "$@"
