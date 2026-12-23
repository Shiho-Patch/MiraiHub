# =============================================================================
# MiraiHub 重载服务脚本（reload / full / status）
# -----------------------------------------------------------------------------
# 解决的问题（现场两条）：
#   1. 手动敲 `python main.py --restart --port 8790` 会「卡住」：
#      没有活实例时它退化成前台常驻 supervisor，命令一直不返回 —— 服务其实
#      已经起来了，看起来却像没反应。（main.py 已改为后台拉起 + 等到就绪。）
#   2. 改了 .env 之后 restart 也不生效：worker 继承的是 supervisor 启动时的
#      os.environ 快照，而 python-dotenv 默认不覆盖已有变量，于是新代读到的
#      还是旧值。（main.py 的换代环境已改为按 .env 最新值覆盖。）
#
# 两种重载的区别 —— 选错就会「改了没生效」：
#   reload  只换代 worker。admin/*.py、.env、模板、静态资源都生效。
#           supervisor（main.py 本体 + scripts/）保持原进程，不中断控制通道。
#   full    连 supervisor 一起换：先正常排空停止整个所有者，再后台重新拉起。
#           main.py / scripts/*.ps1 / 启动参数的改动要这样才能生效。
#
# 用法：
#   powershell -File scripts\reload.ps1                  # reload，端口 8790
#   powershell -File scripts\reload.ps1 -Mode full
#   powershell -File scripts\reload.ps1 -Mode status
#   powershell -File scripts\reload.ps1 -Port 8800 -Timeout 300
#
# 退出码（与 main.py 对齐）：
#   0 已就绪    4 过渡态/超时（没有强退）    5 没有运行中的所有者
#   6 状态暂不可用（保留现场）              1 起不来 / 找不到解释器
# =============================================================================
param(
    [ValidateSet('reload', 'full', 'status', 'reap')]
    [string]$Mode = 'reload',
    [int]$Port = 0,
    [int]$Timeout = 180,
    [switch]$Force
)

$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $root

$MainPy = Join-Path $root 'main.py'
$logDir = Join-Path $root 'logs'
if (-not (Test-Path -LiteralPath $logDir)) {
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
}
$log = Join-Path $logDir 'reload-run.log'

# Python 输出是 UTF-8。不设置这两项，Windows PowerShell 会用当前代码页解码，
# 中文日志全变乱码 —— 现场看起来就像「命令什么都没干」。
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONUTF8 = '1'
try {
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    [Console]::OutputEncoding = $utf8
    $OutputEncoding = $utf8
} catch { }

if ($Port -le 0) {
    $fromEnv = 0
    if ($env:WB_PORT) { [void][int]::TryParse($env:WB_PORT, [ref]$fromEnv) }
    if ($fromEnv -gt 0) { $Port = $fromEnv } else { $Port = 8790 }
}
if ($Timeout -le 0) { $Timeout = 180 }

function Write-Log([string]$text) {
    $line = '[{0}] {1}' -f (Get-Date -Format 'HH:mm:ss'), $text
    try { Add-Content -LiteralPath $log -Value $line -Encoding UTF8 } catch { }
    Write-Host $line
}

function Write-Raw([string]$text) {
    Write-Host $text
    try { Add-Content -LiteralPath $log -Value $text -Encoding UTF8 } catch { }
}

# 解释器解析：venv 优先，其次 PYTHON，最后 PATH 里的 python / py。
# 不硬编码 .venv：这条仓库两种部署方式都支持，写死会让另一条路静默起不来。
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

$Python = Resolve-Python

# 调 main.py：参数原样传，输出原样回显并落日志。
# 返回 @{ Code; Lines }：调用方按真实退出码决定下一步，不靠端口通不通去猜。
function Invoke-Main {
    param([string[]]$Arguments, [switch]$Quiet)
    if (-not $Python) {
        Write-Log '找不到 Python 解释器（已试 venv / PYTHON / PATH）：无法重载'
        return [pscustomobject]@{ Code = 1; Lines = @() }
    }
    $lines = @()
    $code = 1
    try {
        $lines = @(& $Python $MainPy @Arguments 2>&1)
        $code = [int]$LASTEXITCODE
    } catch {
        Write-Log ('调用 main.py 失败：{0}' -f $_.Exception.Message)
        return [pscustomobject]@{ Code = 1; Lines = @() }
    }
    foreach ($line in $lines) {
        $text = "$line"
        if ($Quiet) { continue }
        Write-Host $text
        try { Add-Content -LiteralPath $log -Value $text -Encoding UTF8 } catch { }
    }
    return [pscustomobject]@{ Code = $code; Lines = $lines }
}

function Get-RunBase {
    $local = $env:LOCALAPPDATA
    if (-not $local) { $local = Join-Path $env:USERPROFILE 'AppData\Local' }
    return (Join-Path $local 'MiraiHub\run')
}

# 轻量探活：只读 owner.json + 查 pid（毫秒级，完全不启动 python）。
# 为什么需要它：`python main.py --status` 冷启动约 11 秒。reload 预热阶段若
# 反复调它，用户看到的就是「命令卡着不动」—— 而这条路径本来可以秒回。
function Get-FastOwner {
    $base = Get-RunBase
    if (-not (Test-Path -LiteralPath $base)) { return $null }
    $mine = $root.TrimEnd('\')
    $dirs = @(Get-ChildItem -Path $base -Directory -Filter ('deploy-*-{0}' -f $Port) -ErrorAction SilentlyContinue)
    foreach ($dir in $dirs) {
        $file = Join-Path $dir.FullName 'owner.json'
        if (-not (Test-Path -LiteralPath $file)) { continue }
        $record = $null
        try { $record = Get-Content -LiteralPath $file -Raw -Encoding UTF8 | ConvertFrom-Json } catch { continue }
        if (-not $record -or -not $record.owner_pid) { continue }
        if ($record.root -and (([string]$record.root).TrimEnd('\') -ne $mine)) { continue }
        $recordedPort = 0
        try { $recordedPort = [int]$record.port } catch { $recordedPort = 0 }
        if ($recordedPort -ne $Port) { continue }
        $proc = Get-CimInstance Win32_Process -Filter ('ProcessId={0}' -f [int]$record.owner_pid) -ErrorAction SilentlyContinue
        if (-not $proc) { continue }
        $cmd = [string]$proc.CommandLine
        if ($cmd -and ($cmd -notmatch 'main\.py')) { continue }
        $phase = 'starting'
        if ($record.phase_hint) { $phase = [string]$record.phase_hint }
        return [pscustomobject]@{
            Pid        = [int]$record.owner_pid
            Phase      = $phase
            InstanceId = [string]$record.instance_id
            Generation = $record.generation
            Host       = [string]$record.host
            Port       = $recordedPort
            Record     = $record
        }
    }
    return $null
}

function Format-Fast($fast) {
    if (-not $fast) { return '没有运行中的所有者' }
    return ('阶段={0} · owner pid={1} · 第 {2} 代 · instance_id={3}' -f `
            $fast.Phase, $fast.Pid, $fast.Generation, $fast.InstanceId)
}

# 本部署的 python 进程清单（只认两种身份，别的 python 一律不碰）：
#   worker     : 命令行是 admin.managed_worker，且 control-dir 落在本部署的 gen-*
#   supervisor : 命令行是 main.py，且带 --port <本端口>
# 判据只依赖本部署的路径与端口，所以机器上别人的 python / 别的端口实例不会被卷进来。
function Get-DeploymentProcesses {
    $workerPattern = ('deploy-[0-9a-f]+-{0}\\gen-' -f $Port)
    $portPattern = ('--port\s+{0}(\s|$)' -f $Port)
    $rows = @()
    $all = @(Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" -ErrorAction SilentlyContinue)
    foreach ($proc in $all) {
        $cmd = [string]$proc.CommandLine
        if (-not $cmd) { continue }
        $role = ''
        if ($cmd -match 'admin\.managed_worker' -and $cmd -match $workerPattern) {
            $role = 'worker'
        } elseif ($cmd -match 'main\.py' -and $cmd -match $portPattern) {
            $role = 'supervisor'
        }
        if (-not $role) { continue }
        $rows += [pscustomobject]@{
            Pid     = [int]$proc.ProcessId
            Parent  = [int]$proc.ParentProcessId
            Role    = $role
            Started = $proc.CreationDate
            Cmd     = $cmd
        }
    }
    return $rows
}

# 回收旧代控制目录：每代一个 gen-*，不清理就会一直涨。
function Prune-GenerationDirs([int]$Keep = 10) {
    $removed = @()
    $base = Get-RunBase
    if (-not (Test-Path -LiteralPath $base)) { return $removed }
    $dirs = @(Get-ChildItem -Path $base -Directory -Filter ('deploy-*-{0}' -f $Port) -ErrorAction SilentlyContinue)
    foreach ($dir in $dirs) {
        $gens = @(Get-ChildItem -Path $dir.FullName -Directory -Filter 'gen-*' -ErrorAction SilentlyContinue |
                  Sort-Object LastWriteTime -Descending)
        if ($gens.Count -le $Keep) { continue }
        for ($i = $Keep; $i -lt $gens.Count; $i++) {
            try {
                Remove-Item -LiteralPath $gens[$i].FullName -Recurse -Force -ErrorAction Stop
                $removed += $gens[$i].Name
            } catch { }
        }
    }
    return $removed
}

# 唯一性自检：期望只有 owner.json 记的那一棵进程树（supervisor + 当前 worker）。
function Show-Uniqueness([switch]$Quiet) {
    $fast = Get-FastOwner
    $expected = @()
    $childPid = 0
    if ($fast) {
        $expected += [int]$fast.Pid
        try { $childPid = [int]$fast.Record.child_pid } catch { $childPid = 0 }
        if ($childPid -gt 0) { $expected += $childPid }
    }
    $rows = @(Get-DeploymentProcesses)
    $stray = @()
    foreach ($row in $rows) {
        if ($expected -contains $row.Pid) { continue }
        $stray += $row
    }
    if (-not $Quiet) {
        if ($fast) {
            Write-Raw ('  期望存活：supervisor pid={0} + worker pid={1}（端口 {2}）' -f $fast.Pid, $childPid, $Port)
        } else {
            Write-Raw ('  端口 {0} 当前没有所有者' -f $Port)
        }
        if ($rows.Count -eq 0) {
            Write-Raw '  本部署没有 python 进程在跑'
        }
        foreach ($row in $rows) {
            $mark = 'keep'
            if ($stray -contains $row) { $mark = 'STRAY' }
            Write-Raw ('  [{0}] pid={1} ppid={2} {3} started={4}' -f $mark, $row.Pid, $row.Parent, $row.Role, $row.Started)
        }
    }
    return [pscustomobject]@{ Rows = $rows; Stray = $stray; Expected = $expected; ChildPid = $childPid }
}

# 读所有者状态：只认 --status --json 那一行，其它噪音（依赖告警等）忽略。
function Get-Status {
    $result = Invoke-Main -Arguments @('--status', '--port', "$Port", '--json') -Quiet
    $snapshot = $null
    foreach ($line in $result.Lines) {
        $text = "$line".Trim()
        if (-not $text.StartsWith('{')) { continue }
        try { $snapshot = $text | ConvertFrom-Json } catch { $snapshot = $null }
        if ($snapshot) { break }
    }
    $phase = 'none'
    if ($snapshot -and $snapshot.phase) { $phase = "$($snapshot.phase)" }
    return [pscustomobject]@{ Code = $result.Code; Phase = $phase; Snapshot = $snapshot }
}

function Format-Status($status) {
    $snapshot = $status.Snapshot
    if (-not $snapshot) { return ('阶段={0}（退出码 {1}）' -f $status.Phase, $status.Code) }
    return ('阶段={0} · owner pid={1} · 第 {2} 代 · 孩子 pid={3} · instance_id={4}' -f `
            $status.Phase, $snapshot.owner_pid, $snapshot.generation,
            $snapshot.child_pid, $snapshot.instance_id)
}

Write-Log ('===== reload 开始：mode={0} port={1} timeout={2}s =====' -f $Mode, $Port, $Timeout)

if (-not $Python) {
    Write-Log '找不到 Python 解释器：先确认 .venv 存在，或把 python 放进 PATH'
    exit 1
}

if ($Mode -eq 'status') {
    $status = Get-Status
    Write-Host ''
    Write-Raw ('  ' + (Format-Status $status))
    $snapshot = $status.Snapshot
    if ($snapshot -and $snapshot.host -and $snapshot.port) {
        Write-Raw ('  管理后台 : http://{0}:{1}/admin' -f $snapshot.host, $snapshot.port)
    }
    if ($snapshot -and $snapshot.operation_id) {
        Write-Raw ('  进行中   : operation_id={0}，剩余 {1} 个请求、{2} 个后台任务' -f `
                   $snapshot.operation_id, $snapshot.active_requests, $snapshot.active_jobs)
    }
    Write-Host ''
    if ($status.Code -eq 0) { exit 0 }
    if ($status.Code -eq 5) { exit 5 }
    if ($status.Code -eq 6) { exit 6 }
    exit 4
}

if ($Mode -eq 'reap') {
    # 回收：只处理「本部署 + 本端口」的进程，机器上别的 python 一律不碰。
    Write-Raw ('  扫描本部署（端口 {0}）的 python 进程…' -f $Port)
    $check = Show-Uniqueness
    $removedDirs = Prune-GenerationDirs -Keep 10
    if ($removedDirs.Count -gt 0) {
        Write-Raw ('  回收旧代控制目录 {0} 个（保留最近 10 代）' -f $removedDirs.Count)
    }
    Write-Raw ''
    if ($check.Stray.Count -eq 0) {
        Write-Raw '  干净：本部署只有一个所有者树（supervisor + 当前 worker）'
        exit 0
    }
    Write-Raw ('  发现 {0} 个多余进程' -f $check.Stray.Count)
    if (-not $Force) {
        Write-Raw '  本次只报告，不结束任何进程。确认要收掉它们再加 -Force：'
        Write-Raw '    restart-service.bat prune -Force'
        exit 4
    }
    $failed = 0
    foreach ($row in $check.Stray) {
        try {
            Stop-Process -Id $row.Pid -Force -ErrorAction Stop
            Write-Raw ('  已结束 pid={0}（{1}）' -f $row.Pid, $row.Role)
        } catch {
            $failed++
            Write-Raw ('  结束 pid={0} 失败：{1}' -f $row.Pid, $_.Exception.Message)
        }
    }
    if ($failed -gt 0) { exit 1 }
    Write-Raw '  回收完成'
    exit 0
}

if ($Mode -eq 'full') {
    # 整栈重载：main.py / scripts 的改动要这样才进得去。
    # 先正常排空停止（不强杀），确认所有者真的没了，再按最新代码后台拉起。
    Write-Log '第 1/2 步：正常停止整个所有者（排空在途请求，不强杀）'
    $stop = Invoke-Main -Arguments @('--stop', '--port', "$Port",
                                     '--wait-timeout', "$Timeout")
    if ($stop.Code -ne 0 -and $stop.Code -ne 5) {
        Write-Log ('停止没有完成（退出码 {0}）：保留现场，不做后续启动' -f $stop.Code)
        Write-Log '  → 还在排空就是 4；状态问不到是 6。稍后重试或看 logs\admin.log'
        exit $stop.Code
    }
    $settleDeadline = (Get-Date).AddSeconds([Math]::Min(60, $Timeout))
    while ((Get-Date) -lt $settleDeadline) {
        if (-not (Get-FastOwner)) { break }
        Start-Sleep -Seconds 1
    }
    Write-Log '第 2/2 步：按最新代码与 .env 重新拉起（后台，不占用当前窗口）'
    $start = Invoke-Main -Arguments @('--reload', '--port', "$Port",
                                      '--wait-timeout', "$Timeout")
    if ($start.Code -eq 0) {
        Write-Log '整栈重载完成：main.py 与 worker 都是最新版本'
        $check = Show-Uniqueness -Quiet
        $removedDirs = Prune-GenerationDirs -Keep 10
        if ($check.Stray.Count -gt 0) {
            Write-Log ('注意：本部署还有 {0} 个多余进程，回收：restart-service.bat prune -Force' -f $check.Stray.Count)
        } else {
            Write-Log '唯一性自检通过：supervisor + worker 各一个'
        }
        if ($removedDirs.Count -gt 0) {
            Write-Log ('回收旧代控制目录 {0} 个' -f $removedDirs.Count)
        }
        exit 0
    }
    Write-Log ('整栈重载未完成（退出码 {0}）：看 logs\service.err.log 与 logs\admin.log' -f $start.Code)
    exit $start.Code
}

# ---- reload：只换代 worker --------------------------------------------------
# 预检只读 owner.json（毫秒级）：能确定状态就不付 python 冷启动那 11 秒。
$fast = Get-FastOwner
if ($fast) {
    Write-Log ('当前状态：' + (Format-Fast $fast))
    if ($fast.Phase -ne 'ready') {
        $settle = [Diagnostics.Stopwatch]::StartNew()
        $budget = [Math]::Min(90, $Timeout)
        while ($settle.Elapsed.TotalSeconds -lt $budget) {
            Start-Sleep -Seconds 2
            $now = Get-FastOwner
            if (-not $now) { $fast = $null; break }
            $fast = $now
            if ($fast.Phase -eq 'ready') { break }
            Write-Log ('  服务处于 {0}：等它自己走完再重载（最多 {1} 秒）' -f $fast.Phase, $budget)
        }
    }
    if ($fast -and $fast.Phase -ne 'ready') {
        Write-Log ('服务仍在 {0}：本次不重载，避免打断在途请求' -f $fast.Phase)
        Write-Log '  → 稍后再跑一次，或看 restart-service.bat status'
        exit 4
    }
    if ($fast) {
        Write-Log ('请求换代 worker（原 instance_id={0}）' -f $fast.InstanceId)
    } else {
        Write-Log '所有者已退出：按最新配置后台拉起并等待就绪'
    }
} else {
    # 没有活实例：--reload 会后台拉起并等到就绪，命令不再挂在前台。
    Write-Log '没有运行中的所有者：按最新配置后台拉起并等待就绪'
}

$restart = Invoke-Main -Arguments @('--reload', '--port', "$Port",
                                    '--wait-timeout', "$Timeout")

if ($restart.Code -eq 0) {
    Write-Log '重载完成：新代 worker 已就绪，.env 与 admin/*.py 的改动已生效'
    # 换代之后立刻做一次唯一性自检：多出来的进程当场指出来，别等堆成一片。
    $check = Show-Uniqueness -Quiet
    $removedDirs = Prune-GenerationDirs -Keep 10
    if ($check.Stray.Count -gt 0) {
        Write-Log ('注意：本部署还有 {0} 个多余进程，查看并回收：restart-service.bat prune' -f $check.Stray.Count)
        foreach ($row in $check.Stray) {
            Write-Log ('  STRAY pid={0}（{1}）' -f $row.Pid, $row.Role)
        }
    } elseif ($check.Rows.Count -gt 0) {
        Write-Log ('唯一性自检通过：supervisor + worker 各一个（worker pid={0}）' -f $check.ChildPid)
    }
    if ($removedDirs.Count -gt 0) {
        Write-Log ('回收旧代控制目录 {0} 个' -f $removedDirs.Count)
    }
    exit 0
}

# 4 = 主命令等待超时；再确认一次，避免「其实成功了」被报成失败。
if ($restart.Code -eq 4) {
    $after = Get-Status
    Write-Log ('复查状态：' + (Format-Status $after))
    if ($after.Code -eq 0 -and $after.Phase -eq 'ready') {
        Write-Log '主命令等待超时，但新一代确实已就绪：按成功处理'
        exit 0
    }
    Write-Log '换代没有在限定时间内完成（没有强退）：稍后用 -Mode status 复查'
    exit 4
}

Write-Log ('重载失败（退出码 {0}）：看 logs\admin.log、logs\service.err.log' -f $restart.Code)
exit $restart.Code
