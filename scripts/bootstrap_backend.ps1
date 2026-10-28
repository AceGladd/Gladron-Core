$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
python scripts/make_requirements.py --lock tech-lock.json --out-dir backend
if ($LASTEXITCODE -ne 0) { throw "make_requirements failed" }
if (-not (Test-Path "backend/.venv")) { python -m venv backend/.venv }
$py = Join-Path $root "backend/.venv/Scripts/python.exe"
$uvCmd = Get-Command uv -ErrorAction SilentlyContinue
$uvExe = if ($uvCmd) { $uvCmd.Source } else { $null }
if (-not $uvExe) {
    $uvPin = & $py -c "import json,pathlib;d=json.loads(pathlib.Path('tech-lock.json').read_text(encoding='utf-8'));print(next((c['pinned'] for c in d['components'] if c['id']=='uv' and c.get('pinned')), ''))"
    if ($uvPin) {
        & $py -m pip install --only-binary=:all: "uv==$uvPin"
        if ($LASTEXITCODE -eq 0 -and (Test-Path "backend/.venv/Scripts/uv.exe")) {
            $uvExe = Join-Path $root "backend/.venv/Scripts/uv.exe"
        }
    }
}
if ($uvExe) {
    & $uvExe pip compile backend/requirements-runtime.in backend/requirements-runtime-extra.in backend/requirements-dev.in --generate-hashes -o backend/requirements.lock
    if ($LASTEXITCODE -ne 0) { throw "uv pip compile failed" }
    & $uvExe pip sync --python $py --require-hashes backend/requirements.lock
    if ($LASTEXITCODE -ne 0) { throw "uv pip sync failed" }
} else {
    Write-Warning "uv not found: installing WITHOUT hash locking (DEGRADED)"
    & $py -m pip install -r backend/requirements-runtime.in -r backend/requirements-runtime-extra.in -r backend/requirements-dev.in
    if ($LASTEXITCODE -ne 0) { throw "pip install failed" }
}
Write-Host "backend environment ready"
