[CmdletBinding()]
param(
    [string]$PythonPath,
    [switch]$WithVoiceConversion,
    [ValidateSet("cuda", "cpu")]
    [string]$VoiceDevice = "cuda",
    [switch]$InstallFfmpeg
)

$ErrorActionPreference = "Stop"
$root = $PSScriptRoot

function Resolve-Python311 {
    if ($PythonPath) {
        $candidate = (Resolve-Path -LiteralPath $PythonPath).Path
        $version = & $candidate -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"
        if ($version -ne "3.11") { throw "MeanVC2 requires Python 3.11; '$candidate' is Python $version." }
        return $candidate
    }

    $py = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($py) {
        $output = & $py.Source -3.11 -c "import sys; print(sys.executable)" 2>$null
        if ($LASTEXITCODE -eq 0) {
            return ($output | Select-Object -Last 1).Trim()
        }
    }

    $python = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($python) {
        $version = & $python.Source -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"
        if ($version -eq "3.11") { return $python.Source }
    }

    throw "Python 3.11 is required. Install it with 'winget install --id Python.Python.3.11 --exact', reopen PowerShell, then rerun install.ps1."
}

function Ensure-Ffmpeg {
    $ffmpeg = Get-Command ffmpeg.exe -ErrorAction SilentlyContinue
    $ffprobe = Get-Command ffprobe.exe -ErrorAction SilentlyContinue
    if ($ffmpeg -and $ffprobe) { return }
    if (-not $InstallFfmpeg) {
        throw "FFmpeg and FFprobe are required. Install the shared build with 'winget install --id Gyan.FFmpeg.Shared --exact', reopen PowerShell, then rerun install.ps1 (or pass -InstallFfmpeg)."
    }
    $winget = Get-Command winget.exe -ErrorAction SilentlyContinue
    if (-not $winget) { throw "winget was not found. Install FFmpeg and FFprobe, then rerun install.ps1." }

    & $winget.Source install --id Gyan.FFmpeg.Shared --exact --accept-source-agreements --accept-package-agreements
    if ($LASTEXITCODE -ne 0) { throw "winget failed to install FFmpeg (exit $LASTEXITCODE)." }
    $links = Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Links"
    if (Test-Path -LiteralPath $links) { $env:PATH = "$links;$env:PATH" }
    if (-not (Get-Command ffmpeg.exe -ErrorAction SilentlyContinue) -or -not (Get-Command ffprobe.exe -ErrorAction SilentlyContinue)) {
        throw "FFmpeg was installed, but this PowerShell session cannot see it yet. Close this window, open a new one, and rerun install.ps1."
    }
}

$python = Resolve-Python311
Ensure-Ffmpeg
Push-Location $root
try {
$venv = Join-Path $root ".venv"
if (-not (Test-Path -LiteralPath $venv)) { & $python -m venv $venv }
$venvPython = Join-Path $venv "Scripts\python.exe"
if (-not (Test-Path -LiteralPath $venvPython)) { throw "Virtual environment creation failed at $venv." }
& $venvPython -m pip install --upgrade pip
& $venvPython -m pip install ".[dev]"
if ($LASTEXITCODE -ne 0) { throw "Studio dependency installation failed (exit $LASTEXITCODE)." }

if ($WithVoiceConversion) {
    if ($VoiceDevice -eq "cuda" -and -not (Get-Command nvidia-smi.exe -ErrorAction SilentlyContinue)) {
        throw "CUDA voice conversion was requested, but nvidia-smi is unavailable. Install a current NVIDIA driver, or rerun with -VoiceDevice cpu."
    }
    & $venvPython (Join-Path $root "tools\setup_meanvc2.py") --python $python --device $VoiceDevice
    if ($LASTEXITCODE -ne 0) { throw "MeanVC2 setup failed (exit $LASTEXITCODE)." }
}

Write-Host "Faceless DJ Studio is installed." -ForegroundColor Green
Write-Host "Start it with: .\run.ps1"
Write-Host "Open: http://127.0.0.1:7878"
}
finally {
    Pop-Location
}
