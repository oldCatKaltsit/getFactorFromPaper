# Install quant-factor-miner Skill into local dsh (~/.dsh/skills/) for clean-agent reproduction
$ErrorActionPreference = "Stop"
$src = Join-Path $PSScriptRoot "..\skill\quant-factor-miner"
$dst = Join-Path $env:USERPROFILE ".dsh\skills\quant-factor-miner"

if (-not (Test-Path $src)) {
    throw "Source skill directory not found: $src"
}
New-Item -ItemType Directory -Path $dst -Force | Out-Null
Copy-Item -Path (Join-Path $src "*") -Destination $dst -Recurse -Force
Write-Host "Installed dsh skill to: $dst"
Get-ChildItem $dst | Select-Object Name, Length
