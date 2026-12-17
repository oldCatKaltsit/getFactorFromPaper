param(
    [int]$Port = 8765,
    [string]$Python = "python",
    [switch]$NoOpen
)
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
Set-Location -LiteralPath $root
$argsList = @("-B", "-m", "src.web_ui", "--port", "$Port")
if (-not $NoOpen) { $argsList += "--open" }
& $Python @argsList
