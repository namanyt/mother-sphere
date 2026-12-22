# Start a Codex-backed agent line on Mother Sphere.
# usage: .\start-codex-line.ps1 <system-id> [sphere_bridge.py args...]
#   e.g. .\start-codex-line.ps1 omnibook-codex --cwd $HOME\work --intro "OmniBook via Codex" `
#          --models "gpt-5.4-codex,gpt-5.4" --auto-approve
param(
  [Parameter(Mandatory = $true, Position = 0)][string]$SystemId,
  [Parameter(ValueFromRemainingArguments = $true)]$Rest
)
$ErrorActionPreference = "Stop"
if ($null -eq $Rest) { $Rest = @() }
$bridge = Join-Path (Split-Path -Parent $PSScriptRoot) "sphere_bridge.py"
$py = if ($env:SPHERE_BRIDGE_PYTHON) { $env:SPHERE_BRIDGE_PYTHON } else { "python" }
$sphere = if ($env:SPHERE_URL) { $env:SPHERE_URL } else { "http://100.125.64.7:5090" }
& $py $bridge --sphere $sphere --harness codex --system $SystemId @Rest
exit $LASTEXITCODE
