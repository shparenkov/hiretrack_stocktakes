#Requires -RunAsAdministrator
<#
  One-off NIGHT job (user's decision 2026-12-06): install the PROD scan trigger Claude_trRepairActivated
  (AFTER UPDATE OF Defcon ON Sort) which needs EXCLUSIVE access to the table "Sort".

  Register (once, as admin on the server):   .\night-install-repair-scan-trigger.ps1 -At '2026-12-07 02:30'
  The registered task then runs this same script with -Run:
    1. warns every logged-on user (msg *) and waits 2 minutes
    2. disables the 10-minute retry task, stops the repair-events worker
    3. stops Navigator_Web_Service, Navigator_API_Service (Integration Server), Navigator_Email_Service
    4. closes the HireTrackNX client windows on this server (graceful, then kill)
    5. tries the installer; if Sort is still held (remote clients), RESTARTS Navigator_data_service (drops every session)
       and retries for up to ~2 minutes right after it is back, before anybody can reconnect
    6. ALWAYS (finally) starts everything that was running before and the worker again
  Result: C:\Services\data\repair-trigger-night.log   (success = line "INSTALLED").  Remote users simply reopen HireTrack.
#>
[CmdletBinding()]
param(
  [datetime]$At,
  [switch]$Run,
  [string]$Python = 'C:\Users\Admin\AppData\Local\Programs\Python\Python313-32\python.exe',
  [string]$Installer = 'C:\Services\hiretrack_repair_events\install_repair_triggers.py',
  [string]$Dsn = 'Claude'
)
$ErrorActionPreference = 'Continue'
$appDir = 'C:\Services\hiretrack_repair_events'
$log = 'C:\Services\data\repair-trigger-night.log'
$taskName = 'HiretrackRepairTriggerNight'
$runner = Join-Path $appDir 'night_install_scan_trigger.ps1'
New-Item -ItemType Directory -Force -Path $appDir, (Split-Path $log) | Out-Null

if (-not $Run) {
  if (-not $At) { throw 'Give -At "yyyy-MM-dd HH:mm"' }
  Copy-Item -LiteralPath $PSCommandPath -Destination $runner -Force
  $src = Join-Path $PSScriptRoot '..\..\backend\sql\repair-triggers\install_repair_triggers.py'
  if (Test-Path -LiteralPath $src) { Copy-Item $src $Installer -Force }
  # the runner must be UTF-8 with BOM so Windows PowerShell 5.1 reads the Russian warning text
  $txt = [IO.File]::ReadAllText($runner); [IO.File]::WriteAllText($runner, $txt, (New-Object Text.UTF8Encoding($true)))
  $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$runner`" -Run"
  $trigger = New-ScheduledTaskTrigger -Once -At $At
  $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 40) -StartWhenAvailable:$false
  Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -User 'SYSTEM' -RunLevel Highest -Force | Out-Null
  Write-Host "Task '$taskName' registered for $At. Log: $log" -ForegroundColor Green
  return
}

# ------------------------------------------------------------------ run
function Log($m) { Add-Content -LiteralPath $log -Value ("{0} {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $m) -Encoding UTF8 }
$env:PYTHONIOENCODING = 'utf-8'
$navServices = 'Navigator_Web_Service', 'Navigator_API_Service', 'Navigator_Email_Service'   # stop order; data service last
$wasRunning = @('Navigator_data_service') + $navServices | Where-Object { (Get-Service $_ -ErrorAction SilentlyContinue).Status -eq 'Running' }
$workerWasRunning = (Get-ScheduledTask HiretrackRepairEvents -ErrorAction SilentlyContinue).State -eq 'Running'
Log "start; running before: $($wasRunning -join ', '); worker running: $workerWasRunning"

function Try-Install {
  $out = & $Python $Installer install 'C:\Services\data\repair-trigger-night-last.json' --dsn $Dsn --prod-go --only activated 2>&1 | Out-String
  if ($out -match '\["Claude_trRepairActivated", "Sort"\]') { return $true }
  $why = if ($out -match 'exclusive access') { 'Sort is still held open' } else { 'failed: ' + $out.Substring(0, [Math]::Min(300, $out.Length)) }
  Log "install attempt: $why"
  return $false
}

# nothing to do (and nobody to kick out) if the 10-minute retry task already got the trigger in
$st = & $Python $Installer status 'C:\Services\data\repair-trigger-night-status.json' --dsn $Dsn --prod-go 2>&1 | Out-String
if ($st -match '\["Claude_trRepairActivated", "Sort"\]') {
  Log 'trigger already installed - nothing to do'
  Unregister-ScheduledTask -TaskName HiretrackRepairTriggerRetry -Confirm:$false -ErrorAction SilentlyContinue
  Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue
  return
}

$ok = $false
try {
  & msg.exe * /TIME:110 "HireTrack: ночное обслуживание. Через 2 минуты все сессии будут закрыты и службы перезапущены. Сохраните работу и выйдите из HireTrack." 2>$null
  Start-Sleep -Seconds 120
  Disable-ScheduledTask -TaskName HiretrackRepairTriggerRetry -ErrorAction SilentlyContinue | Out-Null
  Stop-ScheduledTask -TaskName HiretrackRepairEvents -ErrorAction SilentlyContinue
  Get-CimInstance Win32_Process -Filter "Name like 'python%'" | Where-Object { $_.CommandLine -like '*repair_events_worker*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
  foreach ($s in $navServices) { if ($wasRunning -contains $s) { Stop-Service $s -Force -ErrorAction SilentlyContinue; Log "stopped $s" } }
  # local HireTrackNX clients: graceful first, then kill
  Get-Process HireTrackNX -ErrorAction SilentlyContinue | ForEach-Object { [void]$_.CloseMainWindow() }
  Start-Sleep -Seconds 20
  Get-Process HireTrackNX -ErrorAction SilentlyContinue | ForEach-Object { Log "killing HireTrackNX pid $($_.Id) session $($_.SessionId)"; Stop-Process -Id $_.Id -Force }
  Start-Sleep -Seconds 5
  $ok = Try-Install
  if (-not $ok) {
    Log 'escalating: restarting Navigator_data_service (drops every remaining session)'
    Stop-Service Navigator_data_service -Force -ErrorAction SilentlyContinue
    Start-Service Navigator_data_service -ErrorAction SilentlyContinue
    for ($i = 0; $i -lt 24 -and -not $ok; $i++) {   # ~2 minutes, right after the DB is back
      Start-Sleep -Seconds 5
      $ok = Try-Install
    }
  }
} catch {
  Log "ERROR: $($_.Exception.Message)"
} finally {
  foreach ($s in @('Navigator_data_service') + $navServices) {
    if ($wasRunning -contains $s -and (Get-Service $s).Status -ne 'Running') { Start-Service $s -ErrorAction SilentlyContinue }
  }
  Start-Sleep -Seconds 10
  Log ("services now: " + ((@('Navigator_data_service') + $navServices | ForEach-Object { "$_=$((Get-Service $_).Status)" }) -join ', '))
  if ($workerWasRunning) { Start-ScheduledTask -TaskName HiretrackRepairEvents; Log 'worker started' }
  if ($ok) {
    Log 'INSTALLED Claude_trRepairActivated'
    Unregister-ScheduledTask -TaskName HiretrackRepairTriggerRetry -Confirm:$false -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue
  } else {
    Log 'NOT installed - re-enabling the 10-minute retry task'
    Enable-ScheduledTask -TaskName HiretrackRepairTriggerRetry -ErrorAction SilentlyContinue | Out-Null
  }
}
