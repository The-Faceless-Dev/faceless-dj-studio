$ErrorActionPreference = "Stop"
$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $python)) { throw "Studio is not installed. Run .\install.ps1 first." }
& $python -m faceless_dj_studio
