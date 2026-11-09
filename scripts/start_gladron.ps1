[CmdletBinding()]
param(
    [switch]$DryRun,
    [switch]$NoWindow,
    [switch]$SkipDoctor
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

# [1/6] Locate repository root from script directory
Write-Host "[1/6] Locating repository root..."
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if ($DryRun) {
    Write-Host "[DryRun] Located repository root: $RepoRoot"
}

# [2/6] Verify backend virtual environment
Write-Host "[2/6] Verifying backend virtual environment..."
$lockFile = Join-Path $RepoRoot "backend\requirements.lock"
if (-not (Test-Path $lockFile)) {
    throw "Backend requirements lock file missing: $lockFile"
}

$venvDir = Join-Path $RepoRoot "backend\.venv"
$pythonExe = Join-Path $venvDir "Scripts\python.exe"
$pipExe = Join-Path $venvDir "Scripts\pip.exe"

if (-not (Test-Path $venvDir)) {
    $techLockPath = Join-Path $RepoRoot "tech-lock.json"
    $pyVer = "3.11"
    if (Test-Path $techLockPath) {
        try {
            $lockContent = Get-Content $techLockPath -Raw | ConvertFrom-Json
            $pyComp = $lockContent.components | Where-Object { $_.id -eq "python" }
            if ($pyComp -and $pyComp.pinned) {
                $parts = $pyComp.pinned.Split('.')
                if ($parts.Length -ge 2) {
                    $pyVer = "$($parts[0]).$($parts[1])"
                }
            }
        } catch {
            Write-Warning "Could not parse python version from tech-lock.json; defaulting to $pyVer"
        }
    }

    $createCmd = "py -$pyVer -m venv `"$venvDir`""
    $installCmd = "`"$pipExe`" install --require-hashes --no-deps -r `"$lockFile`""

    if ($DryRun) {
        Write-Host "[DryRun] $createCmd (fallback to python -m venv)"
        Write-Host "[DryRun] $installCmd"
    } else {
        try {
            & py "-$pyVer" -m venv $venvDir
        } catch {
            & python -m venv $venvDir
        }
        & $pipExe install --require-hashes --no-deps -r $lockFile
    }
} else {
    if ($DryRun) {
        Write-Host "[DryRun] Virtual environment exists at $venvDir"
    }
}

# [3/6] Verify frontend build artifacts
Write-Host "[3/6] Verifying frontend build artifacts..."
$frontendIndex = Join-Path $RepoRoot "frontend\dist\index.html"

if (-not (Test-Path $frontendIndex)) {
    $nodeCmd = Get-Command node -ErrorAction SilentlyContinue
    if ($nodeCmd) {
        if ($DryRun) {
            Write-Host "[DryRun] In frontend: npm ci --ignore-scripts && npm run build"
        } else {
            Push-Location (Join-Path $RepoRoot "frontend")
            try {
                & npm ci --ignore-scripts
                & npm run build
            } finally {
                Pop-Location
            }
        }
    } else {
        Write-Host "Node.js not detected on PATH; proceeding without build (backend serves 503)"
    }
} else {
    if ($DryRun) {
        Write-Host "[DryRun] Frontend build artifact exists at $frontendIndex"
    }
}

# [4/6] Run system diagnostics (quick mode)
Write-Host "[4/6] Running system diagnostics..."
if (-not $SkipDoctor) {
    $docScript = Join-Path $RepoRoot ".gladron_brain\scripts\doctor.py"
    $docCmd = "& `"$pythonExe`" `"$docScript`" --quick"
    if ($DryRun) {
        Write-Host "[DryRun] $docCmd"
    } else {
        if (Test-Path $docScript) {
            & $pythonExe $docScript --quick
            if ($LASTEXITCODE -eq 2) {
                throw "Doctor quick check reported fatal failure (exit code 2)"
            }
        }
    }
} else {
    if ($DryRun) {
        Write-Host "[DryRun] Skipping diagnostics (-SkipDoctor)"
    }
}

# [5/6] Start Gladron Core application
Write-Host "[5/6] Starting Gladron Core application..."
$backendDir = Join-Path $RepoRoot "backend"
$launcherArgs = @("-m", "app.launcher")
if ($NoWindow) {
    $launcherArgs += "--no-window"
}
$startCmd = "Push-Location `"$backendDir`"; & `"$pythonExe`" $($launcherArgs -join ' ')"

$appExitCode = 0
if ($DryRun) {
    Write-Host "[DryRun] $startCmd"
} else {
    Push-Location $backendDir
    try {
        & $pythonExe @launcherArgs
        $appExitCode = $LASTEXITCODE
    } finally {
        Pop-Location
    }
}

# [6/6] Propagate application exit code
Write-Host "[6/6] Application exited."
if ($DryRun) {
    Write-Host "[DryRun] Propagate exit code 0"
    return 0
}
exit $appExitCode
