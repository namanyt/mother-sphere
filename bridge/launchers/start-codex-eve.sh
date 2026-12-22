#!/usr/bin/env sh
# Start a Codex-backed Eve line on Mother Sphere.
# usage: start-codex-eve.sh <system-id> [eve_bridge.py args...]
#   e.g. start-codex-eve.sh omnibook-codex --cwd ~/work --intro "OmniBook via Codex" \
#          --models "gpt-5.4-codex,gpt-5.4" --auto-approve
set -eu
sid=${1:?usage: start-codex-eve.sh <system-id> [bridge args...]}
shift
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
bridge="${EVE_BRIDGE_DIR:-$here/..}/eve_bridge.py"
exec "${EVE_BRIDGE_PYTHON:-python3}" "$bridge" \
  --sphere "${EVE_SPHERE_URL:-http://100.125.64.7:5090}" \
  --harness codex --system "$sid" "$@"
