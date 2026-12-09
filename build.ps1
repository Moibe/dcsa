# Genera DCSA.exe (PyInstaller, un solo archivo, sin consola) junto a config.toml.
# Uso:  powershell -ExecutionPolicy Bypass -File build.ps1
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
if (-not (Test-Path .venv)) {
    python -m venv .venv
    .\.venv\Scripts\python -m pip install --quiet pyinstaller
}
.\.venv\Scripts\pyinstaller --onefile --noconsole --name DCSA --distpath . --workpath build --specpath build --noconfirm dcsa.py
