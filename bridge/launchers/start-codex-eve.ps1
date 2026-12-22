# Start a Codex-backed Eve line on Mother Sphere.
# usage: .\start-codex-eve.ps1 <system-id> [eve_bridge.py args...]
#   e.g. .\start-codex-eve.ps1 omnibook-codex --cwd $HOME\work --intro "OmniBook via Codex" `
#          --models "gpt-5.4-codex,gpt-5.4" --auto-approve
param(
  [Parameter(Mandatory = $true, Position = 0)][string]$SystemId,
  [Parameter(ValueFromRemainingArguments = $true)]$Rest
)
$ErrorActionPreference = "Stop"
if ($null -eq $Rest) { $Rest = @() }
$bridge = Join-Path (Split-Path -Parent $PSScriptRoot) "eve_bridge.py"
$py = if ($env:EVE_BRIDGE_PYTHON) { $env:EVE_BRIDGE_PYTHON } else { "python" }
$sphere = if ($env:EVE_SPHERE_URL) { $env:EVE_SPHERE_URL } else { "http://100.125.64.7:5090" }
& $py $bridge --sphere $sphere --harness codex --system $SystemId @Rest
exit $LASTEXITCODE
