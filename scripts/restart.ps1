param(
    [int]$Port = 8790,
    [int]$DrainTimeout = 180,
    [int]$ReadyTimeout = 180
)

$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $root
$daemon = Join-Path $PSScriptRoot 'daemon.ps1'
$logDir = Join-Path $root 'logs'
$log = Join-Path $logDir 'restart-run.log'
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONUTF8 = '1'

function Write-Log([string]$text) {
    $line = "[{0}] {1}" -f (Get-Date -Format 'HH:mm:ss'), $text
    if (-not (Test-Path $logDir)) { New-Item -ItemType Directory -Path $logDir -Force | Out-Null }
    Add-Content -LiteralPath $log -Value $line -Encoding UTF8
    Write-Host $line
}

function Invoke-Daemon {
    param([string[]]$DaemonArgs)
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $daemon @DaemonArgs -Port $Port *> $null
    return [int]$LASTEXITCODE
}

function Resolve-Python {
    $candidates = @(
        (Join-Path $root '.venv\Scripts\python.exe'),
        (Join-Path $root 'venv\Scripts\python.exe'),
        $env:PYTHON
    )
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path -LiteralPath $candidate)) {
            return (Resolve-Path -LiteralPath $candidate).Path
        }
    }
    $command = Get-Command python -ErrorAction SilentlyContinue
    if ($command -and $command.Source) { return $command.Source }
    $command = Get-Command py -ErrorAction SilentlyContinue
    if ($command -and $command.Source) { return $command.Source }
    return $null
}

function Get-WorkerInfo {
    $connection = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if (-not $connection) { return $null }
    $process = Get-Process -Id $connection.OwningProcess -ErrorAction SilentlyContinue
    if (-not $process) { return $null }
    return [pscustomobject]@{ Pid = $process.Id; Started = $process.StartTime }
}

function Wait-UntilReady {
    param([int]$TimeoutSec, $BeforeWorker = $null, $RestartProcess = $null)
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        $statusCode = Invoke-Daemon -DaemonArgs @('-Status')
        $afterWorker = Get-WorkerInfo
        $workerChanged = $false
        if ($afterWorker -and -not $BeforeWorker) {
            $workerChanged = $true
        } elseif ($afterWorker -and $BeforeWorker) {
            $workerChanged = ($afterWorker.Pid -ne $BeforeWorker.Pid) -or
                ($afterWorker.Started -gt $BeforeWorker.Started)
        }

        if ($statusCode -eq 0) {
            if (-not $RestartProcess) { return $true }
            $RestartProcess.Refresh()
            if (($RestartProcess.HasExited -and $RestartProcess.ExitCode -eq 0) -or $workerChanged) {
                return $true
            }
        }
        Start-Sleep -Seconds 2
    }
    return $false
}

Write-Log "restart requested: port=$Port drain_timeout=$DrainTimeout ready_timeout=$ReadyTimeout"
$python = Resolve-Python
if (-not $python) {
    Write-Log 'Python interpreter not found; cannot restart or start the service.'
    exit 1
}

# Let an in-flight start or drain finish before deciding whether to restart or start.
$statusCode = Invoke-Daemon -DaemonArgs @('-Status')
$settleDeadline = (Get-Date).AddSeconds($DrainTimeout)
while ($statusCode -eq 4 -and (Get-Date) -lt $settleDeadline) {
    Write-Log 'service is starting or draining; waiting for a stable state'
    Start-Sleep -Seconds 3
    $statusCode = Invoke-Daemon -DaemonArgs @('-Status')
}

if ($statusCode -eq 0) {
    # main.py --restart asks the live supervisor to drain the current worker and
    # start its replacement. It returns only after the new generation is ready.
    $before = Get-WorkerInfo
    $stdout = Join-Path $logDir 'restart-main.out.log'
    $stderr = Join-Path $logDir 'restart-main.err.log'
    Remove-Item -LiteralPath $stdout, $stderr -Force -ErrorAction SilentlyContinue
    try {
        $restartProcess = Start-Process -FilePath $python `
            -ArgumentList @('main.py', '--restart', '--port', "$Port", '--wait-timeout', "$DrainTimeout") `
            -WorkingDirectory $root -WindowStyle Hidden -PassThru `
            -RedirectStandardOutput $stdout -RedirectStandardError $stderr
    } catch {
        Write-Log "could not launch main.py --restart: $($_.Exception.Message)"
        exit 1
    }
    $waitSeconds = [Math]::Max(1, $DrainTimeout + $ReadyTimeout)
    if (Wait-UntilReady -TimeoutSec $waitSeconds -BeforeWorker $before -RestartProcess $restartProcess) {
        $restartProcess.Refresh()
        if ($restartProcess.HasExited) {
            $null = $restartProcess.WaitForExit()
            $restartExitCode = $restartProcess.ExitCode
        } else {
            $restartExitCode = $null
        }
        if ($null -ne $restartExitCode -and $restartExitCode -ne 0) {
            Write-Log "restart command returned $restartExitCode, but a new ready worker is listening"
        } else {
            Write-Log "restart done: service is ready on port $Port"
        }
        exit 0
    }
    $restartProcess.Refresh()
    $code = if ($restartProcess.HasExited) { $restartProcess.ExitCode } else { 'still running' }
    Write-Log "restart did not reach a verified ready state (command=$code); check logs\restart-main.*.log and logs\admin.log"
    exit 4
}

if ($statusCode -eq 5) {
    # No owner exists: detach the watchdog, which starts the service itself and
    # keeps it supervised. Never ask the user to launch the server manually.
    $detachCode = Invoke-Daemon -DaemonArgs @('-Detach', '-StartTimeoutSec', "$ReadyTimeout")
    if ($detachCode -ne 0) {
        Write-Log "could not launch the detached service watchdog (exit $detachCode)"
        exit $detachCode
    }
    if (Wait-UntilReady -TimeoutSec $ReadyTimeout) {
        Write-Log "service started and is ready on port $Port"
        exit 0
    }
    Write-Log "service did not become ready within ${ReadyTimeout}s; check logs\daemon.log, logs\admin.log, and logs\service.err.log"
    exit 4
}

if ($statusCode -eq 4) {
    Write-Log "service remained in a transitional state after ${DrainTimeout}s; no duplicate process was started"
    exit 4
}
Write-Log "service status is unavailable (exit $statusCode); preserving the current process state"
exit 6
