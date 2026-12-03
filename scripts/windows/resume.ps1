<#
  Operator: review and end a failure-protocol halt (strategy, portfolio or system).
      powershell -ExecutionPolicy Bypass -File scripts\windows\resume.ps1
  Shows each open halt with its recovery checklist. Resuming needs every check passed and your name and reason; the lab
  refuses otherwise (a halt never ends because time passed). For a portfolio or system halt it then resets the kill
  switch. Uses the operator key from .env (NSEQL_API_TOKEN); nothing else is changed.
#>
$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "env.ps1")
$h = @{ Authorization = "Bearer $env:NSEQL_API_TOKEN" }
$base = "http://127.0.0.1:8000/api"
$r = Invoke-RestMethod -Uri "$base/failure" -Headers $h -TimeoutSec 60
if (-not $r.suspended -or $r.suspended.Count -eq 0) { Write-Host "No open halt."; exit 0 }
foreach ($s in $r.suspended) {
    Write-Host ""
    Write-Host "OPEN $($s.level.ToUpper()) HALT of '$($s.target)' since $($s.since): $($s.condition)" -ForegroundColor Yellow
    Write-Host "  $($s.detail)"
    foreach ($c in $s.recovery) {
        $col = if ($c.passed) { "Green" } else { "Red" }
        Write-Host ("  [{0}] {1}: {2}" -f $(if ($c.passed) { "PASS" } else { "FAIL" }), $c.check, $c.detail) -ForegroundColor $col
    }
    if (@($s.recovery | Where-Object { -not $_.passed }).Count -gt 0) { Write-Host "  Not all checks pass: this halt stays." -ForegroundColor Red; continue }
    $ans = Read-Host "  All checks pass. Resume? (yes/no)"
    if ($ans -ne "yes") { continue }
    $op = Read-Host "  Your name"
    $why = Read-Host "  Reason (at least 10 characters)"
    $body = @{ level = $s.level; target = $s.target; operator = $op; reason = $why } | ConvertTo-Json
    try {
        Invoke-RestMethod -Method Post -Uri "$base/failure/resume" -Headers $h -ContentType "application/json" -Body $body | Out-Null
        Write-Host "  Resumed." -ForegroundColor Green
        if ($s.level -in "portfolio", "system") {
            $kb = @{ operator = $op; reason = "resumed after failure-protocol recovery: $why" } | ConvertTo-Json
            Invoke-RestMethod -Method Post -Uri "$base/risk/reset" -Headers $h -ContentType "application/json" -Body $kb | Out-Null
            Write-Host "  Kill switch reset: new entries allowed again." -ForegroundColor Green
        }
    } catch { Write-Host "  Refused: $($_.ErrorDetails.Message)" -ForegroundColor Red }
}
