[CmdletBinding()]
param(
    [switch]$Foreground,
    [switch]$NoLockWait,
    [switch]$ForceLaunch,
    [switch]$AutoRestart,
    [switch]$NoAutoRestart
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$repoRoot = Split-Path -Parent $PSScriptRoot
$logsDir = Join-Path $repoRoot 'logs'
$logFile = Join-Path $logsDir 'self_update.log'
$lockFile = Join-Path $logsDir 'self_update.lock'
$buildScript = Join-Path $PSScriptRoot 'build_exe.ps1'
$outputExe = Join-Path $repoRoot 'GladronCore.exe'

New-Item -ItemType Directory -Force -Path $logsDir | Out-Null

function Append-SelfUpdateLogRaw {
    param(
        [Parameter(Mandatory = $false)]
        [AllowEmptyString()]
        [AllowNull()]
        [string]$TextLine = ''
    )
    if ($null -eq $TextLine) {
        $TextLine = ''
    }
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    $bytes = $utf8NoBom.GetBytes($TextLine + "`n")
    $stream = [System.IO.FileStream]::new(
        $logFile,
        [System.IO.FileMode]::Append,
        [System.IO.FileAccess]::Write,
        [System.IO.FileShare]::ReadWrite
    )
    try {
        $stream.Write($bytes, 0, $bytes.Length)
    }
    finally {
        $stream.Dispose()
    }
}

function Write-SelfUpdateLog {
    param([Parameter(Mandatory = $true)][string]$Message)
    $stamp = [DateTime]::UtcNow.ToString('yyyy-MM-ddTHH:mm:ssZ')
    $entry = "[$stamp] $Message"
    Append-SelfUpdateLogRaw $entry
    if (-not [Console]::IsOutputRedirected) {
        Write-Host $entry
    }
}

if (-not (Test-Path -LiteralPath $buildScript)) {
    $errMsg = "ERROR: Build script not found: $buildScript"
    Write-SelfUpdateLog $errMsg
    throw $errMsg
}

$psExe = (Get-Command powershell.exe -ErrorAction SilentlyContinue | Select-Object -First 1).Source
if (-not $psExe) {
    $psExe = 'powershell.exe'
}

if (-not $Foreground) {
    $childArgs = @(
        '-NoProfile',
        '-ExecutionPolicy', 'Bypass',
        '-File', $PSCommandPath,
        '-Foreground'
    )
    if ($NoLockWait) { $childArgs += '-NoLockWait' }
    if ($ForceLaunch) { $childArgs += '-ForceLaunch' }
    if ($AutoRestart) { $childArgs += '-AutoRestart' }
    if ($NoAutoRestart) { $childArgs += '-NoAutoRestart' }

    Write-SelfUpdateLog "Spawning detached self-update worker ($psExe $($childArgs -join ' '))"
    $child = Start-Process -FilePath $psExe -ArgumentList $childArgs -WorkingDirectory $repoRoot -WindowStyle Hidden -PassThru
    Write-SelfUpdateLog ("Detached self-update worker started (PID={0})" -f $child.Id)
    exit 0
}

$selfUpdateMutexName = 'Local\GladronCoreSelfUpdateMutex'
$selfUpdateMutex = [System.Threading.Mutex]::new($false, $selfUpdateMutexName)
$acquiredMutex = $false
try {
    try {
        $acquiredMutex = $selfUpdateMutex.WaitOne(0)
    }
    catch [System.Threading.AbandonedMutexException] {
        $acquiredMutex = $true
    }
    if (-not $acquiredMutex) {
        $busyMsg = "Another Gladron Core self-update worker is already running (mutex=$selfUpdateMutexName)."
        Write-SelfUpdateLog "ERROR: $busyMsg"
        exit 1
    }

    $lockPayload = (@{
        pid = $PID
        started_at = [DateTime]::UtcNow.ToString('yyyy-MM-ddTHH:mm:ssZ')
        state = 'running'
    } | ConvertTo-Json -Compress) + "`n"
    [System.IO.File]::WriteAllText($lockFile, $lockPayload, (New-Object System.Text.UTF8Encoding($false)))

    Write-SelfUpdateLog 'Starting Gladron Core self-update rebuild, swap, and relaunch flow...'

    $shouldAutoRestart = (-not $NoAutoRestart) -or [bool]$AutoRestart
    $buildArgs = @(
        '-NoProfile',
        '-ExecutionPolicy', 'Bypass',
        '-File', $buildScript
    )
    if ($shouldAutoRestart) {
        $buildArgs += '-AutoRestart'
    }
    if ($NoLockWait) {
        $buildArgs += '-NoLockWait'
    }

    $hadRunningGladron = (@(Get-Process -Name 'GladronCore' -ErrorAction SilentlyContinue).Count -gt 0)

    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $psExe @buildArgs 2>&1 | ForEach-Object {
            $lineText = if ($null -eq $_) { '' } else { $_.ToString() }
            try {
                Append-SelfUpdateLogRaw -TextLine $lineText
            }
            catch {
                # Transient log-append failure must not abort the build pipeline.
            }
            if (-not [Console]::IsOutputRedirected) {
                Write-Host $lineText
            }
        }
        $buildExit = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $prevEap
    }

    if ($buildExit -ne 0) {
        Write-SelfUpdateLog ("Self-update build failed with exit code {0}" -f $buildExit)
        exit $buildExit
    }

    if ($ForceLaunch -and -not $hadRunningGladron -and (@(Get-Process -Name 'GladronCore' -ErrorAction SilentlyContinue).Count -eq 0)) {
        Write-SelfUpdateLog 'ForceLaunch requested; starting GladronCore.exe...'
        $started = Start-Process -FilePath $outputExe -WorkingDirectory $repoRoot -PassThru
        Write-SelfUpdateLog ("Started GladronCore.exe (PID={0})" -f $started.Id)
    }

    Write-SelfUpdateLog 'Gladron Core self-update flow completed successfully.'
    exit 0
}
finally {
    Remove-Item -LiteralPath $lockFile -Force -ErrorAction SilentlyContinue
    if ($acquiredMutex) {
        try { $selfUpdateMutex.ReleaseMutex() } catch {}
    }
    $selfUpdateMutex.Dispose()
}
