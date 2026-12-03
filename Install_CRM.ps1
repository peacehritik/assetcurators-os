# ============================================================================
# Install_CRM.ps1 - One-shot installer for a NEW computer (Windows, PowerShell 5.1+)
#
# Usage:
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\Install_CRM.ps1
#   (or just double-click Install_CRM.bat)
#
# Optional switch:
#   -Launch   starts the CRM right after a successful install
#
# What it does (never touches an existing .env or .venv):
#   1/6 Checks Python 3.10+ (py launcher, then python / python3 on PATH)
#   2/6 Creates the virtual environment .venv
#   3/6 Installs requirements.txt into .venv
#   4/6 Creates .env from .env.example (only if .env is missing)
#   5/6 Creates logs/ and backups/ folders
#   6/6 Compiles all project .py files (sanity check)
# ============================================================================
param([switch]$Launch)

$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
Set-Location $root

function Write-Step([string]$msg) {
    Write-Output ""
    Write-Output ("=== " + $msg + " ===")
}

function Test-PythonCandidate([string]$exe, [string[]]$preArgs) {
    if (-not (Get-Command $exe -ErrorAction SilentlyContinue)) { return $null }
    try {
        $out = (& $exe @preArgs -V 2>&1 | Out-String).Trim()
        if ($out -match 'Python\s+(\d+)\.(\d+)') {
            $major = [int]$Matches[1]
            $minor = [int]$Matches[2]
            if (($major -gt 3) -or ($major -eq 3 -and $minor -ge 10)) {
                return $out
            }
        }
    } catch { }
    return $null
}

# --- 1/6 Python detection (3.10+) -------------------------------------------
Write-Step "1/6 Python detection (3.10+ required)"
$pyExe = $null
$pyPre = @()
$candidates = @(
    @('py',      @('-3')),
    @('python',  @()),
    @('python3', @())
)
foreach ($c in $candidates) {
    $ver = Test-PythonCandidate -exe $c[0] -preArgs $c[1]
    if ($ver) {
        $pyExe = $c[0]
        $pyPre = $c[1]
        Write-Output ("Python found: " + $ver + "  (via " + $c[0] + ")")
        break
    }
}
if (-not $pyExe) {
    Write-Output ""
    Write-Output "[ERROR] Python 3.10+ not found on this machine."
    Write-Output "  1. Download Python from https://www.python.org/downloads/"
    Write-Output "  2. Check 'Add python.exe to PATH' during installation"
    Write-Output "  3. Re-run this script"
    exit 1
}

# --- 2/6 Virtual environment -------------------------------------------------
Write-Step "2/6 Virtual environment (.venv)"
$venvPy = Join-Path $root '.venv\Scripts\python.exe'
if (Test-Path $venvPy) {
    Write-Output ".venv already present - reusing it (no reinstall)."
} else {
    Write-Output "Creating .venv ..."
    & $pyExe @pyPre -m venv .venv
    if (-not (Test-Path $venvPy)) {
        Write-Output "[ERROR] The .venv could not be created."
        exit 1
    }
    Write-Output "[OK] .venv created."
}

# --- 3/6 Dependencies ---------------------------------------------------------
Write-Step "3/6 Dependencies (requirements.txt)"
$null = & $venvPy -m pip install --upgrade pip --quiet 2>$null
Write-Output "Installing dependencies (1 to 3 minutes) ..."
& $venvPy -m pip install -r (Join-Path $root 'requirements.txt') --no-warn-script-location
if ($LASTEXITCODE -ne 0) {
    Write-Output "[ERROR] Dependency installation failed."
    Write-Output "  Check your internet connection, then re-run the script."
    exit 1
}
Write-Output "[OK] Dependencies installed."

# --- 4/6 .env -----------------------------------------------------------------
Write-Step "4/6 Configuration file (.env)"
$envFile = Join-Path $root '.env'
if (Test-Path $envFile) {
    Write-Output ".env already present - leaving it untouched."
} else {
    $tpl = Join-Path $root '.env.example'
    if (Test-Path $tpl) {
        Copy-Item $tpl $envFile
        Write-Output "[OK] .env created from .env.example (empty values)."
        Write-Output ""
        Write-Output "  IMPORTANT: with no API keys filled in .env,"
        Write-Output "  the CRM still starts with an AUTO-GENERATED admin account."
        Write-Output "  The password is shown ONCE in the console"
        Write-Output "  at first startup (note it down). Then fill in .env"
        Write-Output "  with your keys (marketplaces, registrars, AI, Telegram...)."
    } else {
        Write-Output "[WARNING] .env.example not found - create .env manually."
    }
}

# --- 5/6 Working folders ------------------------------------------------------
Write-Step "5/6 Working folders"
foreach ($d in @('logs', 'backups')) {
    $p = Join-Path $root $d
    if (-not (Test-Path $p)) {
        New-Item -ItemType Directory -Path $p -Force | Out-Null
    }
    Write-Output ("[OK] " + $d + "/")
}

# --- 6/6 Sanity check (compile all project .py) -------------------------------
Write-Step "6/6 Verification (compiling all .py files)"
& $venvPy -m compileall -q app.py blueprints connectors services scripts
if ($LASTEXITCODE -ne 0) {
    Write-Output "[ERROR] A Python file contains a syntax error."
    exit 1
}
Write-Output "[OK] All code compiles without errors."

# --- Summary -------------------------------------------------------------------
Write-Output ""
Write-Output "=============================================="
Write-Output "  INSTALLATION COMPLETED SUCCESSFULLY"
Write-Output "=============================================="
Write-Output ""
Write-Output "  Next steps:"
Write-Output "    1. (optional) Fill in the keys in .env"
Write-Output "    2. Start the CRM:  double-click Lancer_CRM.bat"
Write-Output "       or in detached mode:  start_prod_crm.ps1"
Write-Output "    3. Open http://127.0.0.1:5000"
Write-Output "       (auto-generated admin account if ADMIN_PASSWORD is empty)"
Write-Output ""

if ($Launch) {
    Write-Output "=== Starting the CRM (detached mode) ==="
    powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $root 'start_prod_crm.ps1')
    if ($LASTEXITCODE -ne 0) {
        Write-Output "[WARNING] Startup was not confirmed - see logs/crm_prod_err.log"
    } else {
        Write-Output "CRM started - open the dashboard (http://127.0.0.1:5000 by default, see PORT in .env)"
    }
}
