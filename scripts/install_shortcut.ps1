[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [switch]$Uninstall
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

# Refuse to run outside the Gladron repository.
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$launcherModule = Join-Path $RepoRoot "backend\app\launcher.py"
$backendDir = Join-Path $RepoRoot "backend"
$pythonExe = Join-Path $backendDir ".venv\Scripts\python.exe"
$pythonwExe = Join-Path $backendDir ".venv\Scripts\pythonw.exe"

if (-not (Test-Path $launcherModule) -or -not (Test-Path (Join-Path $RepoRoot "backend\pyproject.toml"))) {
    throw "install_shortcut.ps1 must run from inside the Gladron Core repository"
}

if ($env:GLADRON_DATA_DIR) {
    $DataDir = $env:GLADRON_DATA_DIR
} elseif ($env:LOCALAPPDATA) {
    $DataDir = Join-Path $env:LOCALAPPDATA "Gladron"
} else {
    throw "Neither GLADRON_DATA_DIR nor LOCALAPPDATA is set"
}
$IconPath = Join-Path $DataDir "gladron.ico"

$DesktopShortcut = Join-Path ([Environment]::GetFolderPath("Desktop")) "Gladron Core.lnk"
$StartMenuShortcut = Join-Path ([Environment]::GetFolderPath("Programs")) "Gladron Core.lnk"
$Targets = @($DesktopShortcut, $StartMenuShortcut)
$iconCode = "from pathlib import Path; from app.launcher import ensure_app_icon; from app.core.config import default_data_dir; ensure_app_icon(Path(default_data_dir()))"

Write-Host "Gladron Core shortcut installer"
Write-Host "Repository: $RepoRoot"
Write-Host "Target: $pythonwExe -m app.launcher"
Write-Host "Working directory: $backendDir"
Write-Host "Icon: $IconPath"

if ($Uninstall) {
    foreach ($shortcut in $Targets) {
        if ($PSCmdlet.ShouldProcess($shortcut, "Remove shortcut")) {
            if (Test-Path $shortcut) {
                Remove-Item -LiteralPath $shortcut -Force
                Write-Host "Removed: $shortcut"
            } else {
                Write-Host "Not found: $shortcut"
            }
        } else {
            Write-Host "[WhatIf] Would remove: $shortcut"
        }
    }
    exit 0
}

if (-not $WhatIfPreference) {
    if (-not (Test-Path $pythonwExe)) {
        throw "pythonw.exe not found: $pythonwExe"
    }
    if (-not (Test-Path $pythonExe)) {
        throw "python.exe not found: $pythonExe"
    }
    Push-Location $backendDir
    try {
        & $pythonExe -c $iconCode
        if ($LASTEXITCODE -ne 0) {
            throw "Icon generation failed (exit code $LASTEXITCODE)"
        }
    } finally {
        Pop-Location
    }
} else {
    Write-Host "[WhatIf] Would generate icon with: $pythonExe -c `"$iconCode`""
}

function New-GladronShortcut {
    param([Parameter(Mandatory = $true)][string]$Path)

    if ($WhatIfPreference) {
        Write-Host "[WhatIf] Would create shortcut: $Path"
        return
    }

    $shell = New-Object -ComObject WScript.Shell
    try {
        $shortcut = $shell.CreateShortcut($Path)
        $shortcut.TargetPath = $pythonwExe
        $shortcut.Arguments = "-m app.launcher"
        $shortcut.WorkingDirectory = $backendDir
        $shortcut.IconLocation = "$IconPath,0"
        $shortcut.Description = "Launch Gladron Core"
        $shortcut.Save()
    } finally {
        [System.Runtime.InteropServices.Marshal]::ReleaseComObject($shell) | Out-Null
    }
    Write-Host "Created: $Path"
}

foreach ($shortcutPath in $Targets) {
    New-GladronShortcut -Path $shortcutPath
}

if ($WhatIfPreference) {
    Write-Host "[WhatIf] Target: $pythonwExe"
    Write-Host "[WhatIf] Arguments: -m app.launcher"
    Write-Host "[WhatIf] Working directory: $backendDir"
    Write-Host "[WhatIf] Icon: $IconPath,0"
}

exit 0
