#Requires -RunAsAdministrator
<#
  Installs the repair-events worker (backend\python\repair_events_worker.py) as a scheduled task, the same way the
  Hiretrack Bitrix bot runs: SYSTEM, at startup, restarted every minute if it exits.  Does NOT touch the database.

  The worker only READS HireTrack (default DSN "HireTrack DSN" = read-only) and writes to Bitrix + its own state file.
  Recipients default to Bitrix user 4 only; other ids are refused by the worker unless -Rollout is given.
  E-mail is not part of this worker yet (postponed).
#>
[CmdletBinding()]
param(
  [string]$InstallRoot = 'C:\Services',
  [string]$Dsn = 'HireTrack DSN',
  [string]$Recipients = '4',
  [string]$BitrixConfig = 'C:\Services\hiretrack_bitrix_connector\hiretrack.config.json',
  [string]$Python = 'C:\Users\Admin\AppData\Local\Programs\Python\Python313-32\python.exe',
  [int]$PollSeconds = 30,
  [string]$Assignees = '',   # Bitrix ids of the task executors, first = responsible (needs -Rollout), e.g. '59,115'
  [string]$Watchers = '',    # explicit Bitrix ids of the auditors (needs -Rollout), e.g. '57,113'
  [string]$WatchDept = '',   # Bitrix department whose active members become auditors (needs -Rollout), e.g. '21' = warehouse
  [switch]$Rollout,
  [switch]$DryRun,
  [switch]$Start
)

$ErrorActionPreference = 'Stop'
$taskName = 'HiretrackRepairEvents'
$appDir = Join-Path $InstallRoot 'hiretrack_repair_events'
$dataDir = Join-Path $InstallRoot 'data'
$source = Join-Path $PSScriptRoot '..\..\backend\python\repair_events_worker.py'
if (-not (Test-Path -LiteralPath $source)) { throw "Worker script not found: $source" }
if (-not (Test-Path -LiteralPath $Python)) { throw "Python not found: $Python" }
if (-not (Test-Path -LiteralPath $BitrixConfig)) { throw "Bitrix connector config not found: $BitrixConfig" }
if (($Recipients -ne '4' -or $Assignees -or $WatchDept -or $Watchers) -and -not $Rollout) { throw 'Recipients other than 4, assignees or watchers need -Rollout (tests go to the owner only).' }

New-Item -ItemType Directory -Force -Path $appDir, $dataDir | Out-Null
Copy-Item -LiteralPath $source -Destination (Join-Path $appDir 'repair_events_worker.py') -Force

$slug = ($Dsn.ToLower() -replace '[^a-z0-9]+', '-').Trim('-')
$cmd = @(
  '@echo off',
  "set REPAIR_EVENTS_DSN=$Dsn",
  "set REPAIR_EVENTS_RECIPIENTS=$Recipients",
  "set REPAIR_EVENTS_BITRIX_CONFIG=$BitrixConfig",
  "set REPAIR_EVENTS_STATE=$dataDir\repair-events-$slug.json",
  "set REPAIR_EVENTS_POLL_SEC=$PollSeconds",
  $(if ($Rollout) { 'set REPAIR_EVENTS_ROLLOUT=1' } else { 'rem rollout off: recipients limited to Bitrix user 4' }),
  $(if ($Assignees) { "set REPAIR_EVENTS_ASSIGNEES=$Assignees" } else { 'rem no assignees' }),
  $(if ($Watchers) { "set REPAIR_EVENTS_WATCHERS=$Watchers" } else { 'rem no explicit watchers' }),
  $(if ($WatchDept) { "set REPAIR_EVENTS_WATCH_DEPT=$WatchDept" } else { 'rem no watcher department' }),
  $(if ($DryRun) { 'set REPAIR_EVENTS_DRY_RUN=1' } else { 'rem live mode' }),
  'set PYTHONIOENCODING=utf-8',
  "`"$Python`" `"$appDir\repair_events_worker.py`""
) -join "`r`n"
$cmdPath = Join-Path $appDir 'run_repair_events.cmd'
Set-Content -LiteralPath $cmdPath -Value $cmd -Encoding ASCII

$action = New-ScheduledTaskAction -Execute $cmdPath
$trigger = New-ScheduledTaskTrigger -AtStartup
$settings = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -User 'SYSTEM' -RunLevel Highest -Force | Out-Null
Write-Host "Scheduled task '$taskName' registered. State: $dataDir\repair-events-$slug.json (log next to it)." -ForegroundColor Green
if ($Start) { Start-ScheduledTask -TaskName $taskName; Write-Host 'Started.' }
else { Write-Host "Not started. Start with: Start-ScheduledTask -TaskName $taskName" }
