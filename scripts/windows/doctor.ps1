<#
  Repair the lab when it is not running: one command, a plain PASS / FAIL report.
      powershell -ExecutionPolicy Bypass -File scripts\windows\doctor.ps1
  It stops stuck lab processes, checks that Python and the lab code load, rebuilds the dashboard when needed, starts the
  lab, waits until it answers, and prints the last log lines when something fails. It never changes .env, never pulls
  code during market hours and never touches trading settings. Everything it does is also written to
  experiments\logs\doctor.log.
#>
$ErrorActionPreference = "Continue"
$repo = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent
Set-Location $repo
$vpy = Join-Path $repo ".venv\Scripts\python.exe"
$logs = Join-Path $repo "experiments\logs"
New-Item -ItemType Directory -Force -Path $logs | Out-Null
$dlog = Join-Path $logs "doctor.log"
function Say($ok, $m) {
    $tag = if ($ok -eq $true) { "PASS" } elseif ($ok -eq $false) { "FAIL" } else { "INFO" }
    $line = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') [$tag] $m"
    $line | Out-File -FilePath $dlog -Append -Encoding utf8
    $color = if ($ok -eq $true) { "Green" } elseif ($ok -eq $false) { "Red" } else { "Gray" }
    Write-Host $line -ForegroundColor $color
}
function Tail($name, $n = 25) {
    $p = Join-Path $logs $name
    if (Test-Path $p) { Write-Host "----- last $n lines of $name -----"; Get-Content $p -Tail $n } else { Write-Host "----- $name does not exist -----" }
}

Say $null "lab folder $repo, version $((git rev-parse --short HEAD 2>$null))"

# 0. a git command that was interrupted leaves .git\index.lock behind and blocks every later update
$lock = Join-Path $repo ".git\index.lock"
if (Test-Path $lock) {
    if (Get-Process git -ErrorAction SilentlyContinue) { Say $false "a git process is still running; .git\index.lock left in place" }
    else { Remove-Item $lock -Force; Say $true "removed a stale .git\index.lock (left by an interrupted git command)" }
}

# 1. stop anything left over (a dead or stuck API holds port 8000 and makes every new start fail)
$old = Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='node.exe'" | Where-Object { $_.CommandLine -match 'nseql|next' }
foreach ($p in $old) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }
Say $null "stopped $(@($old).Count) old lab process(es)"
Start-Sleep -Seconds 3
foreach ($port in 8000, 3000) {
    $busy = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
    if ($busy) {
        $owner = Get-Process -Id $busy[0].OwningProcess -ErrorAction SilentlyContinue
        Say $false "port $port is still taken by $($owner.ProcessName) (pid $($busy[0].OwningProcess)); stopping it"
        Stop-Process -Id $busy[0].OwningProcess -Force -ErrorAction SilentlyContinue
    } else { Say $true "port $port is free" }
}

# 2. Python environment and the lab code
if (-not (Test-Path $vpy)) { Say $false "no Python environment (.venv): run scripts\windows\setup.ps1"; exit 1 }
$imp = & $vpy -c "import nseql.api.main; print('ok')" 2>&1 | Out-String
if ($imp -match "(?m)^ok") { Say $true "the lab code loads" } else {
    Say $false "the lab code does not load; reinstalling packages"
    $imp | Out-File -FilePath $dlog -Append -Encoding utf8
    & $vpy -m pip install -e . -q 2>&1 | Out-File -FilePath $dlog -Append -Encoding utf8
    $imp = & $vpy -c "import nseql.api.main; print('ok')" 2>&1 | Out-String
    if ($imp -match "(?m)^ok") { Say $true "the lab code loads after reinstalling" } else { Say $false "still failing:"; Write-Host $imp; exit 1 }
}
. (Join-Path $PSScriptRoot "env.ps1")
foreach ($k in "ANGEL_API_KEY", "ANGEL_CLIENT_CODE", "ANGEL_PIN", "ANGEL_TOTP_SECRET", "NSEQL_LIVE_SCREENING") {
    if ([Environment]::GetEnvironmentVariable($k)) { Say $true "$k is set" } else { Say $false "$k is missing in .env" }
}

# 3. dashboard build
if (-not (Test-Path (Join-Path $repo "apps\web\.next\BUILD_ID"))) {
    Say $false "the dashboard is not built; building it (a few minutes)"
    Push-Location (Join-Path $repo "apps\web")
    & npm.cmd install --no-audit --no-fund 2>&1 | Out-File -FilePath $dlog -Append -Encoding utf8
    & npm.cmd run build 2>&1 | Out-File -FilePath $dlog -Append -Encoding utf8
    $ok = $LASTEXITCODE -eq 0
    Pop-Location
    if ($ok) { Say $true "dashboard built" } else { Say $false "dashboard build failed (see doctor.log)" }
} else { Say $true "the dashboard is built" }

# 4. watchdog: every 5 minutes, restart the lab if it does not answer (no windows that can be closed by mistake)
try {
    $wa = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-ExecutionPolicy Bypass -WindowStyle Hidden -File `"$(Join-Path $PSScriptRoot 'watchdog.ps1')`""
    $wt = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(2) -RepetitionInterval (New-TimeSpan -Minutes 5)
    $ws = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew `
        -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
    Register-ScheduledTask -TaskName "NSE AI Quant Lab watchdog" -Action $wa -Trigger $wt -Settings $ws -Force `
        -Description "Restarts the lab if it stops answering (checks every 5 minutes; logs to experiments\logs\watchdog.log)." | Out-Null
    Say $true "watchdog installed: checks the lab every 5 minutes and restarts it if needed"
} catch { Say $false "could not install the watchdog task: $($_.Exception.Message)" }
$sleep = (powercfg /query SCHEME_CURRENT SUB_SLEEP STANDBYIDLE 2>$null | Select-String "Current AC Power Setting Index" | Select-Object -First 1)
if ($sleep) { Say $null "sleep after idle (on charger): $($sleep.ToString().Split(':')[-1].Trim()) (0x00000000 = never; the lab stops trading while the laptop sleeps)" }

# 5. start (hidden: no windows to close) and wait
Say $null "starting the lab (hidden)"
& powershell -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot "start.ps1") -Hidden
$api = $false
for ($k = 0; $k -lt 36; $k++) {
    try { if ((Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/health" -TimeoutSec 5).status -eq "ok") { $api = $true; break } } catch {}
    Start-Sleep -Seconds 5
}
Say $api ("API on port 8000 " + $(if ($api) { "answers" } else { "did not answer within 3 minutes" }))
$web = $false
for ($k = 0; $k -lt 12; $k++) {
    try { if ((Invoke-WebRequest -Uri "http://127.0.0.1:3000" -UseBasicParsing -TimeoutSec 5).StatusCode -eq 200) { $web = $true; break } } catch {}
    Start-Sleep -Seconds 5
}
Say $web ("dashboard on port 3000 " + $(if ($web) { "answers" } else { "did not answer within 1 minute" }))
if (-not $api) { Tail "api.log" 40 }
if (-not $web) { Tail "web.log" 20 }
if ($api -and $web) { Say $true "the lab is running: http://localhost:3000" ; Start-Process "http://localhost:3000/today" }
