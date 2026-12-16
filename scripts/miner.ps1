[CmdletBinding()]
param(
    [Parameter(Mandatory=$true)]
    [ValidateSet("check","collect","start","status","stop","resume","install","uninstall")]
    [string]$Action,
    [string]$Python = "python",
    [ValidateSet("DSH","API")][string]$Engine = "DSH",
    [switch]$EnablePaid
)
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
Set-Location -LiteralPath $root
$name = "getFactorFromPaper-24h"
New-Item -ItemType Directory -Force -Path runs | Out-Null
if ($Action -eq "status") {
    if (Test-Path runs/status.json) {Get-Content runs/status.json -Raw -Encoding UTF8}
    else {Write-Output "No live run yet."}
    if (Test-Path runs/STOP) {Write-Output "Paused by STOP file."}
    Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue | Select-Object TaskName,State
    exit 0
}
if ($Action -eq "stop") {
    New-Item -ItemType File -Force -Path runs/STOP | Out-Null
    Write-Output "Pause requested. In-flight work can finish. Resume explicitly."
    exit 0
}
if ($Action -eq "uninstall") {
    New-Item -ItemType File -Force -Path runs/STOP | Out-Null
    Unregister-ScheduledTask -TaskName $name -Confirm:$false
    exit 0
}
$exe = (Get-Command $Python -CommandType Application | Select-Object -First 1).Source
if ($Action -eq "check") {
    & $exe -B -m unittest discover -s tests -v
    if ($LASTEXITCODE) {exit $LASTEXITCODE}
    & $exe -B -m src.runner run --daemon --mock --max-cycles 1
    exit $LASTEXITCODE
}
if ($Action -eq "collect") {
    & $exe -B -m src.runner run --daemon --collect-only --max-cycles 1
    exit $LASTEXITCODE
}
if (!$EnablePaid) {throw "Real model calls require -EnablePaid."}
if ($Action -eq "resume") {
    if (Test-Path runs/STOP) {Remove-Item -LiteralPath runs/STOP}
    Write-Output "Resumed. Start manually or wait for the next scheduled trigger."
    exit 0
}
if (Test-Path runs/STOP) {throw "Paused. Use resume first."}
$extra = @()
if ($Engine -eq "DSH") {
    Get-Command dsh -ErrorAction Stop | Out-Null
    $extra = @("--dsh")
}
if ($Action -eq "start") {
    & $exe -B -m src.runner run --daemon --interval 600 @extra
    exit $LASTEXITCODE
}
if (!(Get-Command Register-ScheduledTask -ErrorAction SilentlyContinue)) {throw "Windows Task Scheduler required."}
if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {throw "Task already exists."}
if ($Engine -eq "API" -and ![Environment]::GetEnvironmentVariable("DEEPSEEK_API_KEY","User") -and
    ![Environment]::GetEnvironmentVariable("DEEPSEEK_API_KEY","Machine")) {
    throw "Set persistent DEEPSEEK_API_KEY for the Windows user and sign in again before installing."
}
& $exe -B -c "from src.runner import load_config; from src.scheduler import Scheduler; load_config(None)"
if ($LASTEXITCODE) {throw "Check Python dependencies and config."}
$job = New-ScheduledTaskAction -Execute $exe -Argument ("-B -m src.runner run --daemon --max-cycles 1 --limit 15 " + ($extra -join " ")) -WorkingDirectory $root
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$login = New-ScheduledTaskTrigger -AtLogOn -User $user
$timer = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 10)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 2) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 3) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $name -Action $job -Trigger @($timer,$login) -Settings $settings -Principal $principal
