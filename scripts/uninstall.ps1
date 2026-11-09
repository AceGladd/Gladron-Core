[CmdletBinding(SupportsShouldProcess = $true, ConfirmImpact = "High")]
param(
    [string]$DataDir = $(if ($env:GLADRON_DATA_DIR) { $env:GLADRON_DATA_DIR } else { "$env:LOCALAPPDATA\Gladron" }),
    [string]$ConfirmText = "",
    [switch]$RemoveCredentials,
    [switch]$Force
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

if ($Force) {
    $ConfirmPreference = 'None'
}

# Validate path safety
$trimmedDataDir = $DataDir.TrimEnd('\', '/')
$resolvedDataDir = [System.IO.Path]::GetFullPath($trimmedDataDir)

# 1. Must end with Gladron
if ($resolvedDataDir -notmatch '(?i)[\\/]Gladron$') {
    throw "Safety check failed: DataDir must end with 'Gladron' (got: $resolvedDataDir)"
}

# 2. Must not be a drive root
if ($resolvedDataDir -match '^[A-Za-z]:[\\/]?$') {
    throw "Safety check failed: DataDir cannot be a drive root (got: $resolvedDataDir)"
}

# 3. Must not be the user profile
if ($env:USERPROFILE) {
    $userProf = [System.IO.Path]::GetFullPath($env:USERPROFILE.TrimEnd('\', '/'))
    if ($resolvedDataDir -ieq $userProf) {
        throw "Safety check failed: DataDir cannot be the user profile directory"
    }
}

# 4. Must not be Program Files
if ($env:ProgramFiles) {
    $pf = [System.IO.Path]::GetFullPath($env:ProgramFiles.TrimEnd('\', '/'))
    if ($resolvedDataDir -ilike "$pf*") {
        throw "Safety check failed: DataDir cannot be inside Program Files"
    }
}

# Step (1): python -m app.hygiene uninstall-hooks through venv
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$pythonExe = Join-Path $repoRoot "backend\.venv\Scripts\python.exe"
if (Test-Path $pythonExe) {
    if ($PSCmdlet.ShouldProcess("Git repositories", "Uninstall Gladron hooks and restore backups")) {
        try {
            Push-Location (Join-Path $repoRoot "backend")
            & $pythonExe -m app.hygiene uninstall-hooks
        } catch {
            Write-Warning "Failed running app.hygiene uninstall-hooks: $_"
        } finally {
            Pop-Location
        }
    }
}

# Step (2): remove managed tool environments under <DataDir>\tools
$toolsDir = Join-Path $resolvedDataDir "tools"
if (Test-Path $toolsDir) {
    if ($PSCmdlet.ShouldProcess($toolsDir, "Remove managed tool environments")) {
        Remove-Item -Path $toolsDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}

# Step (3): unregister scheduled tasks whose name starts with 'Gladron'
if ($PSCmdlet.ShouldProcess("Scheduled Tasks", "Unregister scheduled tasks matching 'Gladron*'")) {
    try {
        $tasks = Get-ScheduledTask -TaskName "Gladron*" -ErrorAction SilentlyContinue
        foreach ($task in $tasks) {
            Unregister-ScheduledTask -TaskName $task.TaskName -Confirm:$false -ErrorAction SilentlyContinue
        }
    } catch {
        Write-Warning "Could not query or unregister scheduled tasks: $_"
    }
}

# Step (4): delete <DataDir> only when confirmed with DELETE
$confirmed = ($ConfirmText -eq "DELETE")
if (-not $confirmed -and -not $Force) {
    $inputConfirm = Read-Host "Type DELETE to confirm complete removal of $resolvedDataDir"
    $confirmed = ($inputConfirm -eq "DELETE")
}

if ($confirmed) {
    if (Test-Path $resolvedDataDir) {
        if ($PSCmdlet.ShouldProcess($resolvedDataDir, "Delete Gladron data directory")) {
            Remove-Item -Path $resolvedDataDir -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
} else {
    Write-Warning "Skipped deletion of ${resolvedDataDir}: confirmation text 'DELETE' was not provided."
}

# Step (5): remove credentials if requested
if ($RemoveCredentials) {
    $credConfirmed = ($ConfirmText -eq "DELETE")
    if (-not $credConfirmed -and -not $Force) {
        $inputCred = Read-Host "Type DELETE to confirm removing Gladron credentials from Credential Manager"
        $credConfirmed = ($inputCred -eq "DELETE")
    }

    if ($credConfirmed) {
        if ($PSCmdlet.ShouldProcess("Credential Manager", "Delete Gladron credentials matching prefix 'gladron'")) {
            try {
                $cmdkeyOutput = cmdkey /list
                foreach ($line in ($cmdkeyOutput -split "`r?`n")) {
                    if ($line -match '(?i)Target:\s*(gladron[^\s]*)') {
                        $target = $matches[1]
                        cmdkey /delete:$target | Out-Null
                    }
                }
            } catch {
                Write-Warning "Failed clearing credentials via cmdkey: $_"
            }
        }
    }
}
