# =============================================================================
# MiraiHub 守护脚本
# -----------------------------------------------------------------------------
# 解决的问题：把服务挂在某个终端 / Agent 后台会话里跑，会话结束时子进程会被
# 连带回收 —— 日志最后一行还是 "200 OK"，但端口没了。
#
# 本脚本用 Start-Process -WindowStyle Hidden 让服务脱离当前会话，并循环探活。
#
# 探活口径（2026-11 起）：
#   * 不看端口。谁在监听一个端口不能证明进程归属（转发、容器映射、
#     SO_REUSEADDR 都会骗人），旧实现据此结束监听者，曾把正在跑长请求的实例
#     连人带连接一起砍掉。
#   * 一律先问 main.py 自己的所有者状态（python main.py --status --json）：
#     ready / starting / draining / stopping / unreachable / none。
#   * 只有"确认没有所有者"才拉起；starting 继续等（慢启动），
#     draining/stopping 属于主动切换（不干预），unreachable 只记录不处置。
#   * 停止时先停这一部署的守护循环（校验身份与工作目录），再请求监督器正常
#     排空并等它真的退出，然后把 main.py 的真实退出码原样向上返回。
#     不再枚举、也不再强杀任何 python 进程。
#
# 2026-11-30 修订（Mirai）—— 修"任务管理器里一排 python 不回收"：
#   1. 同端口加命名互斥（Global\miraihub-daemon-<port>）。
#      旧版 daemon.json 只记最后一次启动的 pid，重复 -Detach 时 -Stop 只能收掉
#      最后那一个，其余守护留在后台各自探活、各自拉起服务。现场抓到 7 个。
#   2. 探活分两层：先读 owner.json + 查 pid（毫秒级，不启动 python）；
#      只有"确认所有者没了"才跑一次带超时的 `python main.py --status`。
#      旧版每 10 秒冷启动一次整个 app（本机一次 36s / 90MB），7 个守护叠加后
#      探活本身就把机器压垮；探活超时拿不到 JSON 又被当成"没有所有者"→ 再拉起，
#      于是内存里排出一列 70~90MB 的 python，看起来像"无限重启、不回收"。
#   3. 探活超时 / 问不到 / 退出码不是"没有所有者"，一律保留现场、不拉起；
#      拉起后 60s 内不再重复拉起（等它把 owner.json 写出来）。
#
# 用法：
#   powershell -File scripts\daemon.ps1            启动守护（本进程探活）
#   powershell -File scripts\daemon.ps1 -Once      只启动一次，不做守护
#   powershell -File scripts\daemon.ps1 -Stop      停止本部署的服务 + 全部守护
#   powershell -File scripts\daemon.ps1 -Status    查看状态
#   powershell -File scripts\daemon.ps1 -Port 8790 -RunDir D:\tmp\wb-run
#
# 退出码（与 main.py 对齐）：
#   0 已就绪/已完成    4 正在启动或排空（本次不重复启动）
#   5 没有运行中的所有者    6 状态暂不可用（保留现场，不做破坏性处置）
# =============================================================================
param(
    [switch]$Once,
    [switch]$Stop,
    [switch]$Status,
    [switch]$Detach,
    [int]$Port = 8790,
    [int]$IntervalSec = 10,
    [string]$RunDir = "",
    [int]$WaitTimeout = 0,
    [int]$StartTimeoutSec = 120
)

$ErrorActionPreference = "Continue"
$Root = Split-Path -Parent $PSScriptRoot
$MainPy = Join-Path $Root "main.py"
if (-not $RunDir) { $RunDir = $env:WB_RUN_DIR }
$StateDir = if ($RunDir) { Join-Path $RunDir "daemon-state" } else { Join-Path $Root "logs" }
$PidFile = Join-Path $StateDir "daemon.json"
$WatchLog = Join-Path $StateDir "daemon.log"
$SvcLogDir = if ($RunDir) { $StateDir } else { Join-Path $Root "logs" }
$OutLog = Join-Path $SvcLogDir "service.out.log"
$ErrLog = Join-Path $SvcLogDir "service.err.log"

# Python emits UTF-8 diagnostics. Set the child and PowerShell encodings before
# status/stop commands too; otherwise Windows PowerShell decodes Chinese output
# with the active code page and the startup script prints mojibake.
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8 = "1"
try {
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    [Console]::OutputEncoding = $utf8
    $OutputEncoding = $utf8
} catch { }

# 解释器解析：不能硬编码 .venv。
# 这条仓库既支持 venv 部署、也支持直接用系统 Python；venv 不存在时
# Start-Process -FilePath <不存在的 exe> 不报错，只是 PID 为空，日志里留下
# 「已启动服务 PID=」这么一行空号，看起来像起过了，实际端口一直没监听 ——
# 表现就是「重启服务没反应」。
function Resolve-Python {
    $candidates = @(
        (Join-Path $Root ".venv\Scripts\python.exe"),
        (Join-Path $Root "venv\Scripts\python.exe"),
        $env:PYTHON
    )
    foreach ($c in $candidates) {
        if ($c -and (Test-Path $c)) { return (Resolve-Path $c).Path }
    }
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source) { return $cmd.Source }
    $py = Get-Command py -ErrorAction SilentlyContinue
    if ($py -and $py.Source) { return $py.Source }
    return $null
}

$Python = Resolve-Python

function Write-WatchLog([string]$msg) {
    $line = "{0} {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $msg
    Write-Host $line
    try {
        if (-not (Test-Path $StateDir)) { New-Item -ItemType Directory -Path $StateDir -Force | Out-Null }
        Add-Content -Path $WatchLog -Value $line -Encoding UTF8
    } catch { }
}

# 调 main.py：参数原样传入，环境里带上本部署的运行目录。
# 返回值同时带"真实退出码"和输出行：调用方据此决定下一步，而不是靠端口通不通去猜。
function Invoke-Main {
    param([string[]]$Arguments, [switch]$Quiet)
    if (-not $Python) {
        Write-WatchLog "找不到 Python 解释器（已试 venv / PYTHON / PATH），无法调用 main.py"
        return [pscustomobject]@{ Code = 1; Lines = @() }
    }
    $saved = $env:WB_RUN_DIR
    if ($RunDir) { $env:WB_RUN_DIR = $RunDir }
    $lines = @()
    $code = 1
    try {
        $lines = @(& $Python $MainPy @Arguments 2>&1)
        $code = [int]$LASTEXITCODE
    } finally {
        if ($null -eq $saved) { Remove-Item Env:\WB_RUN_DIR -ErrorAction SilentlyContinue }
        else { $env:WB_RUN_DIR = $saved }
    }
    if (-not $Quiet) {
        foreach ($line in $lines) { Write-Host "$line" }
    }
    return [pscustomobject]@{ Code = $code; Lines = $lines }
}

# 带硬超时的 main.py 调用：探活慢不能把守护循环本身卡死（旧版的坑之一）。
function Invoke-MainTimed {
    param([string[]]$Arguments, [int]$TimeoutSec = 25)
    if (-not $Python) {
        return [pscustomobject]@{ Code = $null; Lines = @(); TimedOut = $false; NoInterpreter = $true }
    }
    $tag = [guid]::NewGuid().ToString('N')
    $out = Join-Path $env:TEMP "wb-probe-$tag.out"
    $err = Join-Path $env:TEMP "wb-probe-$tag.err"
    $saved = $env:WB_RUN_DIR
    if ($RunDir) { $env:WB_RUN_DIR = $RunDir }
    try {
        $argumentList = @(('"{0}"' -f $MainPy)) + $Arguments
        $proc = Start-Process -FilePath $Python -ArgumentList $argumentList `
                              -WorkingDirectory $Root -WindowStyle Hidden -PassThru `
                              -RedirectStandardOutput $out -RedirectStandardError $err
        if (-not $proc.WaitForExit($TimeoutSec * 1000)) {
            try { $proc.Kill() } catch { }
            return [pscustomobject]@{ Code = $null; Lines = @(); TimedOut = $true; NoInterpreter = $false }
        }
        $lines = @()
        if (Test-Path $out) { $lines += @(Get-Content $out -Encoding UTF8 -ErrorAction SilentlyContinue) }
        if (Test-Path $err) { $lines += @(Get-Content $err -Encoding UTF8 -ErrorAction SilentlyContinue) }
        return [pscustomobject]@{ Code = [int]$proc.ExitCode; Lines = $lines; TimedOut = $false; NoInterpreter = $false }
    } catch {
        return [pscustomobject]@{ Code = $null; Lines = @(); TimedOut = $false; NoInterpreter = $false }
    } finally {
        if ($null -eq $saved) { Remove-Item Env:\WB_RUN_DIR -ErrorAction SilentlyContinue }
        else { $env:WB_RUN_DIR = $saved }
        Remove-Item $out, $err -Force -ErrorAction SilentlyContinue
    }
}

function Get-OwnerStatus {
    $result = Invoke-Main -Arguments @("--status", "--port", "$Port", "--json") -Quiet
    $status = $null
    foreach ($line in $result.Lines) {
        $text = "$line".Trim()
        if ($text.StartsWith("{")) {
            try { $status = $text | ConvertFrom-Json } catch { $status = $null }
            if ($status) { break }
        }
    }
    return [pscustomobject]@{ Code = $result.Code; Status = $status; TimedOut = $false }
}

function Get-OwnerStatusTimed {
    param([int]$TimeoutSec = 25)
    $result = Invoke-MainTimed -Arguments @("--status", "--port", "$Port", "--json") -TimeoutSec $TimeoutSec
    $status = $null
    foreach ($line in $result.Lines) {
        $text = "$line".Trim()
        if ($text.StartsWith("{")) {
            try { $status = $text | ConvertFrom-Json } catch { $status = $null }
            if ($status) { break }
        }
    }
    return [pscustomobject]@{ Code = $result.Code; Status = $status; TimedOut = [bool]$result.TimedOut }
}

# ---- 轻量探活：只读 owner.json + 查 pid -----------------------------------
# main.py 把登记写在 %LOCALAPPDATA%\MiraiHub\run\deploy-<rootHash>-<port>\owner.json；
# 这里不重算 hash（那是 python 的事），直接按端口扫目录、用 root 字段核对归属。
function Get-RunBase {
    $local = $env:LOCALAPPDATA
    if (-not $local) { $local = Join-Path $env:USERPROFILE "AppData\Local" }
    return (Join-Path $local "MiraiHub\run")
}

function Get-FastOwner {
    $base = Get-RunBase
    if (-not (Test-Path $base)) { return $null }
    $mine = $Root.TrimEnd('\')
    $dirs = @(Get-ChildItem -Path $base -Directory -Filter ("deploy-*-{0}" -f $Port) -ErrorAction SilentlyContinue)
    foreach ($dir in $dirs) {
        $file = Join-Path $dir.FullName 'owner.json'
        if (-not (Test-Path $file)) { continue }
        try { $record = Get-Content $file -Raw -Encoding UTF8 -ErrorAction Stop | ConvertFrom-Json } catch { continue }
        if (-not $record -or -not $record.owner_pid) { continue }
        if ($record.root) {
            if (([string]$record.root).TrimEnd('\') -ne $mine) { continue }
        }
        try { $recordedPort = [int]$record.port } catch { $recordedPort = 0 }
        if ($recordedPort -ne $Port) { continue }
        $proc = Get-CimInstance Win32_Process -Filter ("ProcessId={0}" -f [int]$record.owner_pid) -ErrorAction SilentlyContinue
        if (-not $proc) { continue }
        $cmd = [string]$proc.CommandLine
        if ($cmd -and ($cmd -notmatch 'main\.py')) { continue }
        $phase = "starting"
        if ($record.phase_hint) { $phase = [string]$record.phase_hint }
        return [pscustomobject]@{
            Record = $record
            Pid    = [int]$record.owner_pid
            Phase  = $phase
            Port   = $recordedPort
        }
    }
    return $null
}

function Get-Phase($Snapshot) {
    if ($Snapshot -and $Snapshot.phase) { return "$($Snapshot.phase)" }
    return ""
}

# ---- 守护循环身份：pid + 项目根 + 端口 + 命令行确实还是本脚本 ------------
function Get-WatchdogRecord {
    if (-not (Test-Path $PidFile)) { return $null }
    try { return (Get-Content $PidFile -Raw -ErrorAction Stop | ConvertFrom-Json) } catch { return $null }
}

function Test-WatchdogRecord {
    param($Record)
    if (-not $Record -or -not $Record.pid) { return $false }
    $wpid = [int]$Record.pid
    if (-not (Get-Process -Id $wpid -ErrorAction SilentlyContinue)) { return $false }
    if ($Record.root -and ($Record.root.TrimEnd('\') -ne $Root.TrimEnd('\'))) { return $false }
    if ($Record.port -and ([int]$Record.port -ne $Port)) { return $false }
    $cim = Get-CimInstance Win32_Process -Filter "ProcessId=$wpid" -ErrorAction SilentlyContinue
    if ($cim -and $cim.CommandLine -and ($cim.CommandLine -notmatch 'daemon\.ps1')) { return $false }
    return $true
}

# 停止**全部**本部署的守护循环，不只 daemon.json 记的那一个。
# 判据：命令行里有 daemon.ps1、有本端口、且路径落在本仓库；-Stop/-Status/-Once/-Detach
# 这类一次性调用不参与（否则会杀掉正在执行停止请求的自己）。
function Stop-Watchdog {
    $record = Get-WatchdogRecord
    $killed = @()
    $portPattern = '-Port\s+' + [int]$Port + '(\s|$)'
    $all = @(Get-CimInstance Win32_Process -Filter "Name='powershell.exe' OR Name='pwsh.exe'" -ErrorAction SilentlyContinue)
    foreach ($proc in $all) {
        $cmd = [string]$proc.CommandLine
        if (-not $cmd) { continue }
        if ($cmd -notmatch 'daemon\.ps1') { continue }
        if ($cmd -match '-Stop\b' -or $cmd -match '-Status\b' -or $cmd -match '-Once\b' -or $cmd -match '-Detach\b') { continue }
        if ($cmd -notmatch $portPattern) { continue }
        if ($cmd -notlike ("*" + $Root + "*")) { continue }
        if ([int]$proc.ProcessId -eq $PID) { continue }
        try {
            Stop-Process -Id ([int]$proc.ProcessId) -Force -ErrorAction Stop
            $killed += [int]$proc.ProcessId
        } catch { }
    }
    if ($record) { Remove-Item $PidFile -Force -ErrorAction SilentlyContinue }
    if ($killed.Count -gt 0) {
        Write-WatchLog ("已停止本部署的守护循环：{0}" -f ($killed -join ','))
    } elseif ($record) {
        Write-WatchLog ("守护记录 pid={0} 已不存在：只清理记录" -f $record.pid)
    }
    return $true
}

function Start-ServiceProcess {
    $env:PYTHONIOENCODING = "utf-8"
    $env:PYTHONUTF8 = "1"
    if (-not $Python) {
        Write-WatchLog "找不到 Python 解释器（已试 venv / PYTHON / PATH），无法启动服务"
        return $null
    }
    $existing = Get-FastOwner
    if ($existing) {
        Write-WatchLog ("所有者已存在（pid {0}）：不重复拉起" -f $existing.Pid)
        return $null
    }
    try {
        if (-not (Test-Path $SvcLogDir)) { New-Item -ItemType Directory -Path $SvcLogDir -Force | Out-Null }
    } catch { }
    $saved = $env:WB_RUN_DIR
    if ($RunDir) { $env:WB_RUN_DIR = $RunDir }
    try {
        # -WindowStyle Hidden + Start-Process：完全脱离当前会话/控制台。
        $startArgs = @{
            FilePath               = $Python
            # --serve：守护进程要的是「前台常驻的启动器语义」，不能被默认的
            # 「重启到最新」路径接管，否则守护每探活一次就换代一次。
            ArgumentList           = @("main.py", "--serve", "--port", "$Port")
            WorkingDirectory       = $Root
            WindowStyle            = "Hidden"
            RedirectStandardOutput = $OutLog
            RedirectStandardError  = $ErrLog
            PassThru               = $true
        }
        $p = Start-Process @startArgs
    } finally {
        if ($null -eq $saved) { Remove-Item Env:\WB_RUN_DIR -ErrorAction SilentlyContinue }
        else { $env:WB_RUN_DIR = $saved }
    }
    Write-WatchLog "已启动服务 PID=$($p.Id)（端口 $Port，$Python）"
    return $p
}

function Wait-UntilReady {
    $deadline = (Get-Date).AddSeconds($StartTimeoutSec)
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Seconds 1
        $fast = Get-FastOwner
        if ($fast -and $fast.Phase -eq "ready") { return $true }
        if ($fast -and ($fast.Phase -eq "draining" -or $fast.Phase -eq "stopping")) {
            Write-WatchLog "启动过程中进入 $($fast.Phase)（这是主动切换，不是失败）"
        }
        if (-not $fast) {
            # 只有确认登记都没了才值得花 20s 去问一次 python
            $snap = Get-OwnerStatusTimed -TimeoutSec 20
            $phase = Get-Phase $snap.Status
            if ($phase -eq "ready") { return $true }
            if ($snap.TimedOut) { Write-WatchLog "探活超时（20s）：继续等，不重复拉起" }
        }
    }
    Write-WatchLog "启动超时（$StartTimeoutSec 秒）：请查看 logs\admin.log / service.err.log"
    return $false
}

# ---- -Detach：把自己以隐藏窗口重新拉起，当前进程即可退出 ----------------
# 启动 bat 用这个开关即可避开「路径含空格 + PowerShell 引号」的坑。
if ($Detach) {
    $scriptQuoted = '"' + $PSCommandPath + '"'
    $argList = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $scriptQuoted,
                 '-Port', "$Port", '-IntervalSec', "$IntervalSec",
                 '-WaitTimeout', "$WaitTimeout", '-StartTimeoutSec', "$StartTimeoutSec")
    if ($RunDir) { $argList += @('-RunDir', ('"' + $RunDir + '"')) }
    if ($Once) { $argList += '-Once' }
    Start-Process -FilePath 'powershell.exe' -ArgumentList $argList -WindowStyle Hidden
    exit 0
}

# ---- -Stop：先停本部署守护拉起，再请求监督器停止并等完成 ---------------
if ($Stop) {
    Stop-Watchdog | Out-Null
    $arguments = @("--stop", "--port", "$Port")
    if ($WaitTimeout -gt 0) { $arguments += @("--wait-timeout", "$WaitTimeout") }
    $result = Invoke-Main -Arguments $arguments
    Write-WatchLog "停止请求完成：main.py --stop 退出码 $($result.Code)"
    exit ([int]$result.Code)
}

# ---- -Status ------------------------------------------------------------
if ($Status) {
    # 注意：不能把快照存进 $status —— 它会和本脚本的 [switch]$Status 撞名
    # （PowerShell 变量名大小写不敏感，赋值会抛类型转换错误）。
    $fast = Get-FastOwner
    if ($fast) {
        Write-Host ("阶段={0}  所有者pid={1}  端口={2}（登记直读，未启动 python）" -f $fast.Phase, $fast.Pid, $fast.Port)
        if ($fast.Phase -eq "ready") { exit 0 }
        exit 4
    }
    $snapshot = Get-OwnerStatusTimed -TimeoutSec 30
    $state = $snapshot.Status
    if ($state) {
        Write-Host ("阶段={0}  所有者pid={1}  孩子pid={2}  第{3}代  端口={4}" -f (Get-Phase $state), $state.owner_pid, $state.child_pid, $state.generation, $state.port)
        if ($state.operation_id) {
            Write-Host ("进行中的操作 operation_id={0}  剩余 {1} 个请求、{2} 个后台任务" -f $state.operation_id, $state.active_requests, $state.active_jobs)
        }
    } else {
        if ($snapshot.TimedOut) { Write-Host "状态暂不可用（探活超时）" } else { Write-Host "没有运行中的所有者（或状态暂不可用）" }
    }
    if ($snapshot.Code -eq $null) { exit 6 }
    exit ([int]$snapshot.Code)
}

# ---- -Once：只启动一次，且按所有者状态区分三种情形 ----------------------
if ($Once) {
    $fast = Get-FastOwner
    if ($fast) {
        if ($fast.Phase -eq "ready") {
            Write-WatchLog ("已在运行（pid {0}）：不重复启动" -f $fast.Pid)
            exit 0
        }
        Write-WatchLog "服务正在启动（慢启动可以继续等），等待就绪…"
        if (Wait-UntilReady) { exit 0 } else { exit 1 }
    }
    $snapshot = Get-OwnerStatusTimed -TimeoutSec 30
    $state = $snapshot.Status
    $phase = Get-Phase $state
    if ($phase -eq "ready") {
        Write-WatchLog ("已在运行（pid {0}，第 {1} 代）：不重复启动" -f $state.owner_pid, $state.generation)
        exit 0
    }
    if ($phase -eq "starting") {
        Write-WatchLog "服务正在启动（慢启动可以继续等），等待就绪…"
        if (Wait-UntilReady) { exit 0 } else { exit 1 }
    }
    if ($phase -in @("draining", "stopping")) {
        Write-WatchLog "服务正在 $phase（主动切换）：不重复启动，等它完成"
        exit 4
    }
    if ($phase -eq "failed") {
        Write-WatchLog "上一代启动失败：请查看 logs\admin.log；本次不重复启动"
        exit 6
    }
    if ($snapshot.TimedOut -or $snapshot.Code -eq 6) {
        Write-WatchLog "所有者状态暂不可用：不启动新实例，也不结束任何进程"
        exit 6
    }
    Start-ServiceProcess | Out-Null
    if (Wait-UntilReady) { exit 0 } else { exit 1 }
}

# ---- 守护模式 -----------------------------------------------------------
# 同端口只允许一个守护循环：重复 -Detach 不再叠出一排守护，各自拉起服务。
$daemonMutex = $null
try {
    $daemonMutex = New-Object System.Threading.Mutex($false, ("Global\miraihub-daemon-{0}" -f $Port))
    if (-not $daemonMutex.WaitOne(0)) {
        Write-WatchLog ("端口 {0} 已有守护在跑：本进程直接退出（不重复探活、不重复拉起）" -f $Port)
        exit 0
    }
} catch {
    $daemonMutex = $null
}

New-Item -ItemType Directory -Path $StateDir -Force | Out-Null
$record = @{
    pid        = $PID
    root       = $Root
    workdir    = (Get-Location).Path
    script     = $PSCommandPath
    port       = $Port
    run_dir    = $RunDir
    started_at = (Get-Date).ToString("o")
} | ConvertTo-Json
Set-Content -Path $PidFile -Value $record -Encoding UTF8
Write-WatchLog "守护启动（每 $IntervalSec 秒看一次登记，端口 $Port，pid $PID）"

$lastSpawn = [datetime]::MinValue
$lastPid = 0
#: 连续「状态不明」的次数。**2026-11-30 修「服务挂了守护不拉起」**：
#: 以前只有 `Code -eq 5 -and phase none` 才会拉起。但 main.py 在本机没有任何
#: 所有者时 `--status` 回的是 **0**（不是 5），于是守护每 10 秒只打一行
#: 「状态不确定（退出码 0，阶段 'none'）：保留现场，本次不拉起」，
#: 服务死了永远不恢复，只能人工点 start。
#: 现在：`none` + code 0/5 都按「没有所有者」处理；万一遇到第三种未知组合，
#: 连续 6 次（约 1 分钟）也强制拉起一次，避免又变成「静默不恢复」。
$unknownTicks = 0
while ($true) {
    $fast = Get-FastOwner
    if ($fast) {
        $unknownTicks = 0
        if ($fast.Pid -ne $lastPid) {
            Write-WatchLog ("所有者存活：pid {0}，阶段 {1}（端口 {2}）：健康，不做任何拉起" -f $fast.Pid, $fast.Phase, $Port)
            $lastPid = $fast.Pid
        }
    } else {
        $lastPid = 0
        # 登记缺失/进程已死：才值得花一次 python 冷启动去确认，且必须带超时
        $snapshot = Get-OwnerStatusTimed -TimeoutSec 25
        $phase = Get-Phase $snapshot.Status
        if ($phase -eq "ready") {
            $unknownTicks = 0
            Write-WatchLog "python 报 ready，但登记里查不到活着的 pid：保留现场，本次不拉起"
        } elseif ($phase -eq "starting") {
            $unknownTicks = 0
            Write-WatchLog "服务正在启动（慢启动）：继续等，不重复拉起"
        } elseif ($phase -in @("draining", "stopping")) {
            $unknownTicks = 0
            Write-WatchLog "服务正在 $phase（主动切换）：不干预"
        } elseif ($snapshot.TimedOut) {
            Write-WatchLog "探活超时（25s）：状态未知，保留现场，本次不拉起"
        } elseif ($phase -eq "none" -and ($snapshot.Code -eq 0 -or $snapshot.Code -eq 5)) {
            $unknownTicks = 0
            $cool = ((Get-Date) - $lastSpawn).TotalSeconds
            if ($cool -lt 60) {
                Write-WatchLog ("确认没有所有者，但 {0:N0}s 前刚拉起过：等它把登记写出来，本次不重复拉起" -f $cool)
            } else {
                Write-WatchLog "没有运行中的所有者：拉起服务"
                Start-ServiceProcess | Out-Null
                $lastSpawn = Get-Date
            }
        } else {
            $unknownTicks++
            if ($unknownTicks -ge 6) {
                $unknownTicks = 0
                Write-WatchLog ("连续 {0} 次状态不确定（退出码 {1}，阶段 '{2}'）：兜底拉起一次" -f 6, $snapshot.Code, $phase)
                Start-ServiceProcess | Out-Null
                $lastSpawn = Get-Date
            } else {
                Write-WatchLog ("状态不确定（退出码 {0}，阶段 '{1}'）：保留现场，本次不拉起（连续 {2}/6）" -f $snapshot.Code, $phase, $unknownTicks)
            }
        }
    }
    Start-Sleep -Seconds $IntervalSec
}
