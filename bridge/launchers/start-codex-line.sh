#!/usr/bin/env sh
# Start a Codex-backed agent line on Mother Sphere.
# usage: start-codex-line.sh <system-id> [sphere_bridge.py args...]
#   e.g. start-codex-line.sh omnibook-codex --cwd ~/work --intro "OmniBook via Codex" \
#          --models "gpt-5.4-codex,gpt-5.4" --auto-approve
set -eu
sid=${1:?usage: start-codex-line.sh <system-id> [bridge args...]}
shift
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
bridge="${SPHERE_BRIDGE_DIR:-$here/..}/sphere_bridge.py"
exec "${SPHERE_BRIDGE_PYTHON:-python3}" "$bridge" \
  --sphere "${SPHERE_URL:-http://100.125.64.7:5090}" \
  --harness codex --system "$sid" "$@"
