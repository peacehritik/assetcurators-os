# start_prod_crm.ps1 - Starts / restarts the CRM in detached mode (no hardcoded personal paths).
# Usage: powershell -ExecutionPolicy Bypass -File .\start_prod_crm.ps1
$ErrorActionPreference = 'Stop'
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path

# Interpreter: the local virtualenv is preferred when present (portable dependencies)
$venvPy = Join-Path $dir '.venv\Scripts\python.exe'
$pythonExe = if (Test-Path $venvPy) { $venvPy } else { 'python' }

# Local production WITHOUT the Werkzeug reloader: avoids intermediate crashes
# during .py edits and Windows lock conflicts on RotatingFileHandler
$env:CRM_RELOADER = '0'

# BATCH-2: real-time log flushing - python stdout unbuffered (the -u flag is
# also passed to the interpreter) so logs/crm_prod.log shows job output live
# instead of only when the OS buffer fills or the process exits.
$env:PYTHONUNBUFFERED = '1'

# Optional read of PORT and CRM_LOG_DIR from the local .env file
$envFile = Join-Path $dir '.env'
$crmPort = if ($env:PORT) { [int]$env:PORT } else { 5000 }
$customLogDir = $env:CRM_LOG_DIR

if (Test-Path $envFile) {
    Get-Content $envFile | ForEach-Object {
        $line = $_.Trim()
        if ($line -and -not $line.StartsWith('#') -and $line.Contains('=')) {
            $parts = $line.Split('=', 2)
            $k = $parts[0].Trim()
            $v = $parts[1].Trim().Trim('"').Trim("'")
            if ($k -eq 'PORT' -and $v -match '^\d+$') {
                $crmPort = [int]$v
            }
            if ($k -eq 'CRM_LOG_DIR' -and $v) {
                $customLogDir = $v
            }
        }
    }
}

$logDir = if ($customLogDir) { $customLogDir } else { Join-Path $dir 'logs' }
if (-not (Test-Path $logDir)) {
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
}

Write-Output ("=== 1/3 Stopping any previous CRM instance (Port " + $crmPort + ") ===")
$conns = Get-NetTCPConnection -LocalPort $crmPort -State Listen -ErrorAction SilentlyContinue
foreach ($c in $conns) {
    Write-Output ("Stopping PID " + $c.OwningProcess + " (listening on port " + $crmPort + ")")
    Stop-Process -Id $c.OwningProcess -Force -ErrorAction SilentlyContinue
}

# Orphan cleanup RESTRICTED to this project ($dir) - it never kills
# ANY other app.py outside the script folder. A python process
# running app.py is stopped only if:
#   1. its command line explicitly references $dir, OR
#   2. its interpreter is this project venv python, OR
#   3. its PID is the one recorded by a previous start of this script
#      (.crm_runtime\crm_server.pid).
$dirLC = $dir.ToLower().TrimEnd('\')
$venvPyLC = if (Test-Path $venvPy) { $venvPy.ToLower() } else { $null }
$pidFile = Join-Path $dir '.crm_runtime\crm_server.pid'
$trackedPid = $null
if (Test-Path $pidFile) {
    try { $trackedPid = [int]((Get-Content $pidFile -Raw).Trim()) } catch { $trackedPid = $null }
}
Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object {
        $cl = [string]$_.CommandLine
        if ($cl -notlike '*app.py*') { return $false }
        if ($cl -like '*Temp*' -or $cl -like '*start_prod_crm*') { return $false }
        $clLC = $cl.ToLower()
        if ($clLC -like "*$dirLC*") { return $true }
        if ($venvPyLC -and $_.ExecutablePath -and $_.ExecutablePath.ToLower().TrimEnd('\') -eq $venvPyLC) { return $true }
        if ($trackedPid -and $_.ProcessId -eq $trackedPid) { return $true }
        return $false
    } |
    ForEach-Object {
        Write-Output ("Stopping PID " + $_.ProcessId + " (orphan app.py process of this project)")
        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
    }
Start-Sleep -Seconds 2

Write-Output '=== 2/3 Starting the CRM in the background ==='
$log = Join-Path $logDir 'crm_prod.log'
$err = Join-Path $logDir 'crm_prod_err.log'
$proc = Start-Process -FilePath $pythonExe -ArgumentList '-u','-X','utf8','app.py' -WorkingDirectory $dir -WindowStyle Hidden `
    -RedirectStandardOutput $log -RedirectStandardError $err -PassThru
# PID recording lets the next start identify
# its own orphan (criterion 3 of the cleanup above).
$pidDir = Split-Path $pidFile -Parent
if (-not (Test-Path $pidDir)) {
    New-Item -ItemType Directory -Path $pidDir -Force | Out-Null
}
if ($proc -and $proc.Id) {
    Set-Content -Path $pidFile -Value ([string]$proc.Id)
}
Start-Sleep -Seconds 6

Write-Output '=== 3/3 Health status verification (/api/health) ==='
$healthUrl = "http://127.0.0.1:$crmPort/api/health"
try {
    $r = Invoke-RestMethod -Uri $healthUrl -TimeoutSec 15
    Write-Output ("CRM OK on port " + $crmPort + ": " + ($r | ConvertTo-Json -Compress))
} catch {
    Write-Output ('Startup FAILED - check the logs: ' + $log + ' / ' + $err)
    exit 1
}