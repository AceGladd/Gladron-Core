[CmdletBinding()]
param(
    [switch]$DryRun,
    [switch]$NoWindow,
    [switch]$SkipDoctor,
    [switch]$Foreground
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

# [1/6] Locate repository root from script directory
Write-Host "[1/6] Locating repository root..."
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if ($DryRun) {
    Write-Host "[DryRun] Located repository root: $RepoRoot"
}

# Resolve the Gladron data directory (same rule as the Python launcher)
if ($env:GLADRON_DATA_DIR) {
    $DataDir = $env:GLADRON_DATA_DIR
} elseif ($env:LOCALAPPDATA) {
    $DataDir = Join-Path $env:LOCALAPPDATA "Gladron"
} else {
    throw "Neither GLADRON_DATA_DIR nor LOCALAPPDATA is set"
}
$LogsDir = Join-Path $DataDir "logs"
$DoctorLog = Join-Path $LogsDir "startup-doctor.txt"
$Port = 8420
if ($env:GLADRON_API_PORT) {
    $Port = [int]$env:GLADRON_API_PORT
}

# [2/6] Verify backend virtual environment
Write-Host "[2/6] Verifying backend virtual environment..."
$lockFile = Join-Path $RepoRoot "backend\requirements.lock"
if (-not (Test-Path $lockFile)) {
    throw "Backend requirements lock file missing: $lockFile"
}

$venvDir = Join-Path $RepoRoot "backend\.venv"
$pythonExe = Join-Path $venvDir "Scripts\python.exe"
$pythonwExe = Join-Path $venvDir "Scripts\pythonw.exe"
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

# [4/6] Run system diagnostics (quick mode) and save the transcript
Write-Host "[4/6] Running system diagnostics..."
if (-not $SkipDoctor) {
    $docScript = Join-Path $RepoRoot ".gladron_brain\scripts\doctor.py"
    $docCmd = "& `"$pythonExe`" `"$docScript`" --quick | Tee-Object -FilePath `"$DoctorLog`""
    if ($DryRun) {
        Write-Host "[DryRun] $docCmd"
        Write-Host "[DryRun] Doctor output will be written to $DoctorLog"
    } else {
        New-Item -ItemType Directory -Force -Path $LogsDir | Out-Null
        if (Test-Path $docScript) {
            $doctorOutput = & $pythonExe $docScript --quick 2>&1
            $doctorExit = $LASTEXITCODE
            $doctorOutput | Tee-Object -FilePath $DoctorLog
            if ($doctorExit -eq 2) {
                throw "Doctor quick check reported fatal failure (exit code 2)"
            }
        } else {
            "Doctor script not found: $docScript" | Tee-Object -FilePath $DoctorLog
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

if ($Foreground) {
    $startCmd = "Push-Location `"$backendDir`"; & `"$pythonExe`" $($launcherArgs -join ' ')"
    if ($DryRun) {
        Write-Host "[DryRun] Foreground mode: $startCmd"
    } else {
        Push-Location $backendDir
        try {
            & $pythonExe @launcherArgs
            $appExitCode = $LASTEXITCODE
        } finally {
            Pop-Location
        }
        Write-Host "[6/6] Application exited."
        exit $appExitCode
    }
} else {
    $argList = $launcherArgs -join " "
    $startCmd = "Start-Process -FilePath `"$pythonwExe`" -ArgumentList '$argList' -WorkingDirectory `"$backendDir`" -WindowStyle Hidden"
    if ($DryRun) {
        Write-Host "[DryRun] $startCmd"
        Write-Host "[DryRun] Poll http://127.0.0.1:$Port/api/health for up to 60 seconds"
        Write-Host "[DryRun] Print progress dots, then the newest log and launcher-crash.txt on failure"
        Write-Host "[DryRun] On failure: print log path and exit 4"
    } else {
        if (-not (Test-Path $pythonwExe)) {
            throw "pythonw.exe not found in the backend virtual environment: $pythonwExe"
        }
        Start-Process -FilePath $pythonwExe -ArgumentList $argList -WorkingDirectory $backendDir -WindowStyle Hidden | Out-Null

        $deadline = (Get-Date).AddSeconds(60)
        $healthy = $false
        $healthUrl = "http://127.0.0.1:$Port/api/health"
        $pollCount = 0
        Write-Host -NoNewline "Waiting for Gladron Core"
        while ((Get-Date) -lt $deadline) {
            try {
                Invoke-RestMethod -Uri $healthUrl -TimeoutSec 1 -ErrorAction Stop | Out-Null
                $healthy = $true
                break
            } catch {
                Start-Sleep -Milliseconds 500
                $pollCount += 1
                if (($pollCount % 2) -eq 0) {
                    Write-Host -NoNewline "."
                }
            }
        }
        Write-Host ""
        if (-not $healthy) {
            Write-Host "Gladron Core did not become healthy within 60 seconds."
            Write-Host "Check the logs at: $LogsDir"
            $newestLog = Get-ChildItem -Path $LogsDir -Filter "gladron.log*" -File -ErrorAction SilentlyContinue |
                Sort-Object LastWriteTime -Descending |
                Select-Object -First 1
            if ($newestLog) {
                Write-Host "--- Last 30 lines of $($newestLog.FullName) ---"
                Get-Content -Path $newestLog.FullName -Tail 30
            }
            $crashLog = Join-Path $LogsDir "launcher-crash.txt"
            if (Test-Path $crashLog) {
                Write-Host "--- Last 30 lines of $crashLog ---"
                Get-Content -Path $crashLog -Tail 30
            }
            exit 4
        }
    }
}

# [6/6] Done
Write-Host "[6/6] Application started."
if ($DryRun) {
    Write-Host "[DryRun] Propagate exit code 0 after the 60 second health check"
    return 0
}
exit 0
