param([switch]$SkipAudit)
$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$failures = New-Object System.Collections.Generic.List[string]
$degraded = New-Object System.Collections.Generic.List[string]
$py = Join-Path $root "backend\.venv\Scripts\python.exe"
$boot = Join-Path $root ".venv-spikes\Scripts\python.exe"
if (-not (Test-Path $boot)) { $boot = $py }

function Invoke-Step([string]$Name, [scriptblock]$Block) {
    Write-Host "=== $Name ===" -ForegroundColor Cyan
    & $Block
    if ($LASTEXITCODE -ne 0) { $failures.Add($Name); Write-Host "FAILED: $Name" -ForegroundColor Red }
}

$stubTargets = @("backend", "scripts")
if (Test-Path "frontend/src") { $stubTargets += "frontend/src" }
Invoke-Step "stub check" { & $boot scripts/check_stubs.py @stubTargets }
Invoke-Step "config integrity" { & $boot scripts/check_config_integrity.py --root backend }
Push-Location backend
Invoke-Step "ruff" { & $py -m ruff check . }
Invoke-Step "mypy --strict" { & $py -m mypy }
Invoke-Step "pytest + coverage" { & $py -m pytest }
Invoke-Step "bandit" { & $py -m bandit -q -r app }
Pop-Location

if (-not $SkipAudit) {
    Write-Host "=== pip-audit ===" -ForegroundColor Cyan
    $auditOut = & $py -m pip_audit 2>&1 | Out-String
    $auditCode = $LASTEXITCODE
    if ($auditCode -ne 0) {
        if ($auditOut -match "ConnectionError|Max retries|Temporary failure|Name or service|timed out") {
            $degraded.Add("pip-audit (service unreachable)")
        } else { $failures.Add("pip-audit"); Write-Host $auditOut -ForegroundColor Red }
    }
}
if (Get-Command semgrep -ErrorAction SilentlyContinue) {
    Invoke-Step "semgrep" { semgrep scan --config auto --error --quiet backend/app }
} else { $degraded.Add("semgrep (not installed)") }
if (Get-Command gitleaks -ErrorAction SilentlyContinue) {
    Invoke-Step "gitleaks" { gitleaks detect --no-banner --redact }
} else { $degraded.Add("gitleaks (not installed)") }
if (Test-Path "frontend/package.json") {
    Push-Location frontend
    Invoke-Step "frontend lint" { npm run lint --silent }
    Invoke-Step "frontend tsc" { npx tsc --noEmit }
    Invoke-Step "frontend vitest" { npx vitest run }
    Pop-Location
}

foreach ($item in $degraded) { Write-Host "DEGRADED: $item" -ForegroundColor Yellow }
if ($failures.Count -gt 0) {
    Write-Host ("CHECK FAILED: " + ($failures -join ", ")) -ForegroundColor Red
    exit 1
}
Write-Host "CHECK OK" -ForegroundColor Green
exit 0
