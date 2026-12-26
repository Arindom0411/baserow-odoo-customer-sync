<#
.SYNOPSIS
    Registers a Windows Task Scheduler job that runs the Baserow -> Odoo customer sync.

.EXAMPLE
    .\register_scheduled_task.ps1 -At 07:00
    .\register_scheduled_task.ps1 -At 07:00 -EveryHours 2
    .\register_scheduled_task.ps1 -At 07:00 -DryRun
#>
param(
    # First run time each day (24-hour clock).
    [Parameter(Mandatory = $true)]
    [string]$At,

    # Repeat every N hours after the first run. 0 = once a day.
    [int]$EveryHours = 0,

    # Schedule dry runs only (no records are created or changed).
    [switch]$DryRun,

    [string]$TaskName = "Customer Sync",

    # Script file in this folder to run.
    [string]$ScriptName = "sync_customers.py",

    # Defaults to the python.exe found on PATH.
    [string]$PythonPath = ""
)

$ErrorActionPreference = "Stop"

$projectDir = $PSScriptRoot
$scriptPath = Join-Path $projectDir $ScriptName

if (-not (Test-Path $scriptPath)) {
    throw "$ScriptName not found in $projectDir"
}
if (-not (Test-Path (Join-Path $projectDir ".env"))) {
    throw ".env not found in $projectDir. Copy .env.example to .env and fill it in first."
}

if (-not $PythonPath) {
    $PythonPath = (Get-Command python -ErrorAction Stop).Source
}
if ($PythonPath -like "*\WindowsApps\*") {
    throw "python on PATH is the Microsoft Store alias ($PythonPath). Pass -PythonPath with the real python.exe."
}

# --notify shows a Windows notification when a run does not complete.
$arguments = "`"$scriptPath`" --notify"
if ($DryRun) {
    $arguments += " --dry-run"
}

$action = New-ScheduledTaskAction `
    -Execute $PythonPath `
    -Argument $arguments `
    -WorkingDirectory $projectDir

$startTime = [datetime]::ParseExact($At, "HH:mm", $null)
$trigger = New-ScheduledTaskTrigger -Daily -At $startTime
if ($EveryHours -gt 0) {
    $repeat = New-ScheduledTaskTrigger -Once -At $startTime `
        -RepetitionInterval (New-TimeSpan -Hours $EveryHours) `
        -RepetitionDuration (New-TimeSpan -Hours 24)
    $trigger.Repetition = $repeat.Repetition
}

$settings = New-ScheduledTaskSettingsSet `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 1) `
    -StartWhenAvailable

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Description "Syncs approved Baserow customers to Odoo. Logs: $projectDir\logs\sync.log" `
    -Force | Out-Null

$mode = if ($DryRun) { "DRY RUN" } else { "LIVE" }
$repeatText = if ($EveryHours -gt 0) { ", every $EveryHours hour(s)" } else { "" }
Write-Host "Registered '$TaskName' ($mode): daily from $At$repeatText."
Write-Host "Python:  $PythonPath"
Write-Host "Folder:  $projectDir"
Write-Host "Run now: Start-ScheduledTask -TaskName '$TaskName'"
Write-Host "Remove:  Unregister-ScheduledTask -TaskName '$TaskName' -Confirm:`$false"
