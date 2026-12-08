#Requires -RunAsAdministrator
<#
  Registers the scheduled task "HiretrackRepairTriggerRetry": every N minutes it tries to create the PROD scan trigger
  Claude_trRepairActivated (AFTER UPDATE OF Defcon ON Sort).  NexusDB needs exclusive access to the table "Sort" for that,
  which only exists while no HireTrack client / service holds it open.  A failed attempt changes nothing (the installer drops
  and re-creates only this one trigger, the other two are untouched).  On success, or after -Until, the task removes itself.

  Run (as admin, on the server):  .\retry-install-repair-trigger.ps1 -Until '2026-12-07 12:00'
  Result log: C:\Services\data\repair-trigger-retry.log
#>
[CmdletBinding()]
param(
  [datetime]$Until = (Get-Date).AddHours(18),
  [int]$EveryMinutes = 10,
  [string]$Python = 'C:\Users\Admin\AppData\Local\Programs\Python\Python313-32\python.exe',
  [string]$Installer = 'C:\Services\hiretrack_repair_events\install_repair_triggers.py',
  [string]$Dsn = 'Claude'
)
$ErrorActionPreference = 'Stop'
$taskName = 'HiretrackRepairTriggerRetry'
$dir = 'C:\Services\hiretrack_repair_events'
$log = 'C:\Services\data\repair-trigger-retry.log'
New-Item -ItemType Directory -Force -Path $dir, (Split-Path $log) | Out-Null
if (-not (Test-Path -LiteralPath $Installer)) { Copy-Item (Join-Path $PSScriptRoot '..\..\backend\sql\repair-triggers\install_repair_triggers.py') $Installer -Force }

$body = @"
`$ErrorActionPreference = 'Continue'
`$env:PYTHONIOENCODING = 'utf-8'
function Log(`$m) { Add-Content -LiteralPath '$log' -Value ("{0} {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), `$m) }
if ((Get-Date) -gt [datetime]'$($Until.ToString('yyyy-MM-dd HH:mm'))') { Log 'deadline passed, removing task'; Unregister-ScheduledTask -TaskName '$taskName' -Confirm:`$false; exit }
`$out = & '$Python' '$Installer' install 'C:\Services\data\repair-trigger-retry-last.json' --dsn '$Dsn' --prod-go --only activated 2>&1 | Out-String
if (`$out -match '\["Claude_trRepairActivated", "Sort"\]') {
  Log 'INSTALLED Claude_trRepairActivated - removing task'; Unregister-ScheduledTask -TaskName '$taskName' -Confirm:`$false
} else {
  `$why = if (`$out -match 'exclusive access') { 'Sort is still held open' } else { 'failed: ' + `$out.Substring(0, [Math]::Min(200, `$out.Length)) }
  Log "not installed yet (`$why)"
}
"@
$runner = Join-Path $dir 'retry_install_trigger.ps1'
Set-Content -LiteralPath $runner -Value $body -Encoding UTF8

$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$runner`""
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes $EveryMinutes) -RepetitionDuration ($Until - (Get-Date))
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 5) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -User 'SYSTEM' -RunLevel Highest -Force | Out-Null
Write-Host "Task '$taskName' registered: every $EveryMinutes min until $Until. Log: $log" -ForegroundColor Green
