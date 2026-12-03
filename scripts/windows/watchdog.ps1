<#
  Lab watchdog (scheduled every 5 minutes by doctor.ps1): if the lab does not answer, restart it hidden and log why.
  2026-12-02/03: the lab stopped without any error in api.log (process ended from outside, e.g. its window closed, a
  restart, or a crash that leaves no trace) and stayed down until someone noticed. Now it comes back by itself, and
  experiments\logs\watchdog.log records every restart with the last heartbeat the API wrote, so the cause can be traced.
  Never runs during an update, never changes code or settings.
#>
$ErrorActionPreference = "Continue"
$repo = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent
Set-Location $repo
$logs = Join-Path $repo "experiments\logs"
New-Item -ItemType Directory -Force -Path $logs | Out-Null
$wlog = Join-Path $logs "watchdog.log"
function Log($m) { "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $m" | Out-File -FilePath $wlog -Append -Encoding utf8 }
function Up($url) { try { return (Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 10).StatusCode -eq 200 } catch { return $false } }

# an update in progress restarts the lab itself: do not interfere
$updating = Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" | Where-Object { $_.CommandLine -match 'daily_update\.ps1|doctor\.ps1' }
if ($updating) { exit 0 }

$api = Up "http://127.0.0.1:8000/api/health"
$web = Up "http://127.0.0.1:3000"
if (-not $api) { Start-Sleep -Seconds 20; $api = Up "http://127.0.0.1:8000/api/health" }      # one slow answer is not an outage
if (-not $web) { Start-Sleep -Seconds 10; $web = Up "http://127.0.0.1:3000" }
if ($api -and $web) { exit 0 }

$hb = Join-Path $logs "heartbeat.txt"
$last = if (Test-Path $hb) { (Get-Content $hb -Raw).Trim() } else { "no heartbeat file" }
$boot = (Get-CimInstance Win32_OperatingSystem).LastBootUpTime
Log "DOWN: api=$api dashboard=$web; last API heartbeat: $last; Windows started at $boot; restarting the lab"
Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='node.exe'" | Where-Object { $_.CommandLine -match 'nseql|next' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 3
& powershell -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot "start.ps1") -Hidden
for ($k = 0; $k -lt 30; $k++) {
    if (Up "http://127.0.0.1:8000/api/health") { Log "restarted: API answers"; exit 0 }
    Start-Sleep -Seconds 5
}
Log "restart FAILED: API still not answering after 150 s (see api.log)"
exit 1
