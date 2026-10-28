<#
.SYNOPSIS
    gmtrade_bridge 启动脚本（PowerShell 7 兼容版本）

.DESCRIPTION
    本脚本是原 start_gm_api_bridge.bat 的 PowerShell 7 (Cross-Platform Edition)
    重写版本，保留全部原有启动逻辑与参数功能：

      (无参数)              启动 Goldminer3、StockDB 服务、gm_api_agent、uvicorn 桥接
      --stockdb-update      仅热更新 StockDB 数据（不杀进程、不重启）
      --stockdb-service     以服务进程方式前台运行 stockdb.exe（供计划任务调用）
      --repair-tasks        仅校正计划任务注册（不启动/不打断任何进程，需管理员）
      --install-startup     注册登录自启计划任务（替代 Startup 文件夹的 .bat）
      --uninstall-startup   移除登录自启计划任务

    相对 .bat 的主要改进：
      * 路径一律用 Join-Path / [System.IO.Path] 组合，避免硬编码反斜杠，
        以适配跨平台路径分隔符；
      * 计划任务优先使用 PowerShell 原生的 ScheduledTasks 模块 cmdlet，
        不可用时回退到 schtasks.exe；
      * 等待端口改用 [System.Net.Sockets.TcpClient]::new()（替代 New-Object）；
      * 业务校验改用 Invoke-RestMethod（替代已废弃的 Invoke-WebRequest -UseBasicParsing）；
      * 启动子进程改用 Start-Process（替代 start /min cmd /c）。
#>
#Requires -Version 7.0

# ---------------------------------------------------------------------------
# 编码统一（避免中文日志乱码）
# ---------------------------------------------------------------------------
# 现象：Goldminer3（Electron）/ stockdb.exe 等原生 Windows 程序按系统默认代码页
#       GBK(936) 输出中文；而 PowerShell 7 控制台与日志默认按 UTF-8 解读，字节被
#       错误解码即出现「閰嶇疆…」类乱码。
# 处理：
#   [Console]::OutputEncoding = UTF8 -> 控制台输出改用 UTF-8（脚本自身回显正常）
#   $OutputEncoding = GBK(936)      -> PowerShell 解码原生程序管道回传文本改用 GBK，
#                                      使 `>>` 重定向写入的 stockdb.log 等不再乱码
#   子进程（gm_api_agent / uvicorn / stockdb）另设 PYTHONUTF8=1 + PYTHONIOENCODING=utf-8
# ---------------------------------------------------------------------------
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding           = try { [System.Text.Encoding]::GetEncoding(936) } catch { [System.Text.Encoding]::Default }

# ---------------------------------------------------------------------------
# 环境与路径（使用 Join-Path 组合，跨平台路径分隔符安全）
# ---------------------------------------------------------------------------
$ErrorActionPreference = 'Continue'

# 用户主目录下的 Downloads（Windows: $env:USERPROFILE；Unix: $env:HOME）
$HomeDir    = if ($env:USERPROFILE) { $env:USERPROFILE } else { $env:HOME }
$Root       = Join-Path $HomeDir 'Downloads'
# gmtrade_bridge 目录由脚本自身位置推导（scripts 的上一级），
# 以与 GitHub 仓库布局保持一致：...\q-hunter\gmtrade_bridge。
# 不再指向 C:\Users\Xuefe\Downloads\gmtrade_bridge（该目录将被删除）。
$BridgeDir  = Split-Path $PSScriptRoot -Parent
# 项目根目录 = gmtrade_bridge 包的父目录（即 ...\q-hunter）。
# gmtrade_bridge 包就在 $BridgeDir 下（含 __init__.py），python -m gmtrade_bridge.*
# 需要父目录在 sys.path 上才能找到包，因此 uv 子进程的工作目录必须设为 $ProjectRoot。
$ProjectRoot = Split-Path $BridgeDir -Parent
$LogDir     = Join-Path $BridgeDir 'logs'
$StockDbDir = Join-Path $Root 'stockdb'

# 漫游 AppData 下的 Goldminer3
$Goldminer  = Join-Path $env:APPDATA 'Hongshu Goldminer3' 'goldminer3.exe'
$StockDbExe = Join-Path $StockDbDir 'stockdb.exe'

# 当前脚本自身路径（用于注册计划任务，替代原 TASK_SCRIPT 写死的 .bat）
$TaskScript = $PSCommandPath
$PwshExe    = Join-Path $PSHOME 'pwsh.exe'

# 计划任务名称（不得包含 : * ? " < > | \ 等字符）
$StockDbUpdateTaskLegacy = 'QHunter StockDB Daily Update'
# 每日只保留早间一次数据更新（07:00），下午 16:00 的那次已于 2026-10-28 取消。
$StockDbUpdateTask0700   = 'QHunter StockDB Update 0700'
# 已废弃：下午 16:00 的第二次更新。常量保留，仅用于在启动流程里清除历史遗留注册，
# 不再参与 Register-DailyUpdateTask（见 Ensure-StockDbUpdateTasks）。
$StockDbUpdateTaskLegacy1600 = 'QHunter StockDB Update 1600'
$StockDbServiceTask      = 'QHunter StockDB Service'
# 「完整启动」登录自启计划任务：替代 Startup 文件夹里的 .bat 包装。
# 优点：不依赖 .bat 文件关联、可设置登录后延迟、可配置失败重试、可在任务计划程序里直接查看历史。
$FullStartupTask         = 'QHunter Full Startup'

# 脚本作用域变量
$script:StockDbUpdater = $null

# Python UTF-8 环境（子进程 uv/python 继承）
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'

# StockDB 主机/端口（允许环境变量覆盖）
if (-not $env:STOCKDB_HOST) { $env:STOCKDB_HOST = '127.0.0.1' }
if (-not $env:STOCKDB_PORT) { $env:STOCKDB_PORT = '7899' }
$StockDbHost = $env:STOCKDB_HOST
$StockDbPort = [int]$env:STOCKDB_PORT

# ---------------------------------------------------------------------------
# 计划任务模块：优先使用 PowerShell 原生的 ScheduledTasks cmdlet；
# 若不可用（如模块无法加载）则回退到 schtasks.exe。
# ---------------------------------------------------------------------------
$script:UseST = $false
try {
    Import-Module ScheduledTasks -ErrorAction Stop
    $script:UseST = $true
} catch {
    try {
        Import-Module ScheduledTasks -UseWindowsPowerShell -ErrorAction Stop
        $script:UseST = $true
    } catch {
        Write-Warning 'ScheduledTasks 模块不可用，已回退到 schtasks.exe。'
    }
}

# ---------------------------------------------------------------------------
# 日志
# ---------------------------------------------------------------------------
function Write-Log {
    param([Parameter(ValueFromRemainingArguments = $true)] [string[]]$Message)
    $ts   = Get-Date -Format 'yyyy-MM-ddTHH:mm:ss'
    $line = '[' + $ts + '] ' + ($Message -join ' ')
    try {
        $line | Out-File -FilePath (Join-Path $LogDir 'startup.log') -Append -Encoding utf8
    } catch {}
    Write-Output $line
}

# ---------------------------------------------------------------------------
# 等待 TCP 端口就绪（使用 [System.Net.Sockets.TcpClient]::new()，替代 New-Object）
# ---------------------------------------------------------------------------
function Wait-Port {
    param([string]$HostName, [int]$Port, [int]$WaitSeconds)
    $deadline = (Get-Date).AddSeconds($WaitSeconds)
    while ((Get-Date) -lt $deadline) {
        try {
            $tcp = [System.Net.Sockets.TcpClient]::new()
            $iar = $tcp.BeginConnect($HostName, $Port, $null, $null)
            if ($iar.AsyncWaitHandle.WaitOne(1000)) {
                $tcp.EndConnect($iar)
                $tcp.Close()
                return $true
            }
            $tcp.Close()
        } catch {}
        Start-Sleep -Seconds 1
    }
    return $false
}

# ---------------------------------------------------------------------------
# 等待 StockDB 业务查询校验通过（使用 Invoke-RestMethod，替代已废弃的
# Invoke-WebRequest -UseBasicParsing）
#
# 必须显式带 json=1：StockDB HTTP 接口默认输出 MessagePack
# （Content-Type: application/x-msgpack，见 docs/datasource/free-stockdb-datasource-api.md §1.7）。
# 不带 json=1 时 Invoke-RestMethod 会把二进制体当字符串返回且不抛异常，
# 只判断「没报错」的旧写法会空转通过，对编码回退毫无甄别力。
# 因此这里额外断言：返回必须是「非空数组且首行含 code 字段」，
# 编码回退 / 空结果 / 结构变更都会判失败并记录原因。
# 注意：本函数只影响一行 WARN 日志，不阻断 bridge 启动进程。
# ---------------------------------------------------------------------------
function Wait-StockDbQuery {
    param([string]$HostName, [int]$Port, [int]$WaitSeconds)
    $deadline  = (Get-Date).AddSeconds($WaitSeconds)
    $endDate   = Get-Date -Format 'yyyyMMdd'
    $startDate = (Get-Date).AddDays(-14).ToString('yyyyMMdd')
    $table = [System.Uri]::EscapeDataString([string][char]0x65E5 + 'k')
    $key1  = [System.Uri]::EscapeDataString('key:600633')
    $key2  = [System.Uri]::EscapeDataString("fwd:$startDate,$endDate")
    $url   = "http://$HostName`:$Port/?cmd=vals&t=$table&k1=$key1&k2=$key2&json=1"
    $lastReason = 'no attempt'
    while ((Get-Date) -lt $deadline) {
        try {
            $rows = Invoke-RestMethod -Uri $url -TimeoutSec 5 -ErrorAction Stop
            $list = @($rows)
            if ($list.Count -eq 0) {
                $lastReason = 'empty result set'
            } elseif ($null -eq $list[0]) {
                $lastReason = 'first row is null'
            } elseif ($list[0].PSObject.Properties.Name -notcontains 'code') {
                $lastReason = 'payload is not a row array (got ' + $list[0].GetType().Name + ')'
            } else {
                return $true
            }
        } catch {
            $lastReason = $_.Exception.Message
        }
        Start-Sleep -Seconds 2
    }
    Write-Log "StockDB daily query probe failed: $lastReason"
    return $false
}

# ---------------------------------------------------------------------------
# 解析 StockDB 更新程序（排除 stockdb.exe / stock_sdk.exe / unins*）
# ---------------------------------------------------------------------------
function Resolve-StockDbUpdater {
    if (-not (Test-Path $StockDbDir)) {
        Write-Log "WARN StockDB dir not found: $StockDbDir"
        return
    }
    $found = $null
    Get-ChildItem -Path $StockDbDir -Filter *.exe -File | ForEach-Object {
        $name = $_.Name
        if ($name -ne 'stockdb.exe' -and $name -ne 'stock_sdk.exe' -and $name -notmatch '^unins') {
            if (-not $found) { $found = $_.FullName }
        }
    }
    if ($found) {
        $script:StockDbUpdater = $found
        Write-Log "resolved StockDB updater: $found"
    } else {
        Write-Log "WARN could not resolve StockDB updater under $StockDbDir"
    }
}

# ---------------------------------------------------------------------------
# 判断计划任务是否存在
# ---------------------------------------------------------------------------
function Test-TaskExists {
    param([string]$Name)
    if ($script:UseST) {
        return [bool](Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue)
    }
    $null = & schtasks /query /tn $Name 2>&1
    return ($LASTEXITCODE -eq 0)
}

# ---------------------------------------------------------------------------
# 判断计划任务的动作（可执行文件 + 参数）是否与期望一致
# ---------------------------------------------------------------------------
# 为什么需要它：任务「名字存在」不等于「内容正确」。2026-10-28 就遇到过一次——
# `QHunter StockDB Service` 任务名在，但动作还指向已被删除的旧
# `Downloads\gmtrade_bridge\scripts\start_gm_api_bridge.bat`，LastResult=1，
# 登录时静默失败。原实现在「已存在即 return」的分支里从不校验动作，于是永远修不好。
# 现在凡是「已存在就复用」的分支，都先用本函数比对，不一致则重建。
#
# 比较规则（放宽但足以发现路径/入口变更）：
#   * 可执行文件：统一斜杠方向、去引号与空白、忽略大小写；
#   * 参数：去掉所有双引号、把连续空白压成一个、忽略大小写
#     （避免因 `-File "x.ps1"` 与 `-File x.ps1` 这类写法差异被误判为过期）。
# schtasks.exe 回退模式下无法可靠读取动作，此时返回 $true 退化为原有行为。
# ---------------------------------------------------------------------------
function Test-TaskActionMatches {
    param([string]$Name, [string]$Execute, [string]$Argument)

    if (-not $script:UseST) { return $true }

    $task = Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue
    if (-not $task) { return $false }

    $actions = @($task.Actions)
    if ($actions.Count -ne 1) { return $false }

    $normExe = { param($s) if ([string]::IsNullOrWhiteSpace($s)) { '' } else { (($s -replace '/', '\').Trim().Trim('"')).ToLowerInvariant() } }
    $normArg = { param($s) if ([string]::IsNullOrWhiteSpace($s)) { '' } else { $x = $s -replace '"', ''; $x = $x -replace '\s+', ' '; $x.Trim().ToLowerInvariant() } }

    $exeOk = (& $normExe $actions[0].Execute)  -eq (& $normExe $Execute)
    $argOk = (& $normArg $actions[0].Arguments) -eq (& $normArg $Argument)
    return ($exeOk -and $argOk)
}

# ---------------------------------------------------------------------------
# 清理旧版/可重建的更新类计划任务（保留 service 任务）
# 含已废弃的 16:00 一次更新：确保存量机器上的旧注册被清掉，不会在后台继续触发。
# ---------------------------------------------------------------------------
function Remove-StockDbUpdateTasks {
    $tasks = @($StockDbUpdateTaskLegacy, $StockDbUpdateTask0700, $StockDbUpdateTaskLegacy1600)
    foreach ($t in $tasks) {
        if (Test-TaskExists -Name $t) {
            if ($script:UseST) {
                try {
                    Unregister-ScheduledTask -TaskName $t -Confirm:$false -ErrorAction Stop
                    Write-Log "deleted scheduled task $t"
                } catch {
                    Write-Log "WARN unable to delete scheduled task $t"
                }
            } else {
                & schtasks /delete /tn $t /f 2>&1 | Out-Null
                if ($LASTEXITCODE -eq 0) { Write-Log "deleted scheduled task $t" }
                else { Write-Log "WARN unable to delete scheduled task $t" }
            }
        }
    }
}

# ---------------------------------------------------------------------------
# 注册每日更新计划任务（次高层级优先，失败降级为 Limited）
# 动作改用 pwsh 直接运行本脚本（替代原 cmd /c 调用 .bat）
# ---------------------------------------------------------------------------
function Register-DailyUpdateTask {
    param([string]$TaskName, [string]$Time)
    Write-Log "registering daily update task name=$TaskName time=$Time"
    if (-not (Test-Path $TaskScript)) {
        Write-Log "WARN canonical startup script not found: $TaskScript"
        return $false
    }
    if (-not $script:StockDbUpdater) { Resolve-StockDbUpdater }
    if (-not $script:StockDbUpdater) {
        Write-Log "WARN skip update task registration: updater missing"
        return $false
    }

    $arg = '-NoProfile -ExecutionPolicy Bypass -File "{0}" --stockdb-update' -f $TaskScript

    if ($script:UseST) {
        try {
            $action   = New-ScheduledTaskAction -Execute $PwshExe -Argument $arg
            $trigger  = New-ScheduledTaskTrigger -Daily -At $Time
            $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 3)
            try {
                Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -RunLevel Highest -Force -ErrorAction Stop | Out-Null
            } catch {
                Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -RunLevel Limited -Force -ErrorAction Stop | Out-Null
            }
            Write-Log "StockDB update task registered $TaskName at $Time"
            return $true
        } catch {
            Write-Log "WARN unable to register update task $TaskName : $_"
            return $false
        }
    } else {
        # schtasks 回退
        $tr = '"{0}" {1}' -f $PwshExe, $arg
        $null = & schtasks /create /tn $TaskName /tr $tr /sc daily /st $Time /rl highest /f 2>&1
        if ($LASTEXITCODE -eq 0) {
            Write-Log "StockDB update task registered $TaskName at $Time"
            return $true
        }
        Write-Log "WARN unable to register update task $TaskName exit_code=$LASTEXITCODE"
        return $false
    }
}

# ---------------------------------------------------------------------------
# 确保每日更新任务（仅 07:00 一次；下午 16:00 已于 2026-10-28 取消）
# ---------------------------------------------------------------------------
function Ensure-StockDbUpdateTasks {
    if (-not (Test-Path $TaskScript)) {
        Write-Log "WARN canonical startup script not found: $TaskScript"
        return 1
    }
    if (-not $script:StockDbUpdater) { Resolve-StockDbUpdater }
    if (-not $script:StockDbUpdater) {
        Write-Log "WARN skip update task registration: updater missing"
        return 1
    }
    $ec = 0
    if (-not (Register-DailyUpdateTask $StockDbUpdateTask0700 '07:00')) { $ec = 1 }
    return $ec
}

# ---------------------------------------------------------------------------
# 确保 StockDB 服务计划任务（登录时启动，不限运行时长）
# ---------------------------------------------------------------------------
function Ensure-StockDbServiceTask {
    if (-not (Test-Path $TaskScript)) {
        Write-Log "WARN canonical startup script not found: $TaskScript"
        return $false
    }

    $arg = '-NoProfile -ExecutionPolicy Bypass -File "{0}" --stockdb-service' -f $TaskScript

    if (Test-TaskExists -Name $StockDbServiceTask) {
        if (Test-TaskActionMatches -Name $StockDbServiceTask -Execute $PwshExe -Argument $arg) {
            Write-Log "StockDB service task already registered and up to date"
            return $true
        }
        # 任务名在但动作过期（典型：指向已删除的旧 .bat）→ 先删再重建，避免沿用旧定义
        Write-Log "WARN StockDB service task action is stale, rebuilding: $StockDbServiceTask"
        if ($script:UseST) {
            try { Unregister-ScheduledTask -TaskName $StockDbServiceTask -Confirm:$false -ErrorAction Stop }
            catch { Write-Log "WARN unable to remove stale service task (elevation required?): $_" }
        } else {
            & schtasks /delete /tn $StockDbServiceTask /f 2>&1 | Out-Null
        }
    }

    Write-Log "service task command: $PwshExe $arg"

    if ($script:UseST) {
        try {
            $action   = New-ScheduledTaskAction -Execute $PwshExe -Argument $arg
            $trigger  = New-ScheduledTaskTrigger -AtLogOn
            Register-ScheduledTask -TaskName $StockDbServiceTask -Action $action -Trigger $trigger -RunLevel Highest -Force -ErrorAction Stop | Out-Null
            $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
            Set-ScheduledTask -TaskName $StockDbServiceTask -Settings $settings -ErrorAction Stop | Out-Null
            Write-Log "StockDB service task registered at logon with unlimited lifetime"
            return $true
        } catch {
            Write-Log "WARN unable to register StockDB service task: $_"
            try { Unregister-ScheduledTask -TaskName $StockDbServiceTask -Confirm:$false -ErrorAction SilentlyContinue } catch {}
            return $false
        }
    } else {
        $tr = '"{0}" {1}' -f $PwshExe, $arg
        $null = & schtasks /create /tn $StockDbServiceTask /tr $tr /sc onlogon /rl highest /f 2>&1
        if ($LASTEXITCODE -eq 0) {
            Write-Log "StockDB service task registered at logon"
            return $true
        }
        Write-Log "WARN unable to register StockDB service task exit_code=$LASTEXITCODE"
        return $false
    }
}

# ---------------------------------------------------------------------------
# 注册「完整启动」登录自启计划任务
# ---------------------------------------------------------------------------
# 为什么不用 Startup 文件夹的 .bat：
#   1. 依赖 .bat 文件关联，一旦被「打开方式」误改就可能失效（虽然 Windows 通常会拦下）；
#   2. 登录瞬间就执行，此时网络/显卡/掘金终端依赖的服务未必就绪；
#   3. 失败后不会重试，也没有执行历史可查。
# 计划任务方案：登录后延迟 30 秒执行，失败自动重试 3 次（每次间隔 1 分钟）。
# 说明：这里刻意不加 -RunLevel Highest —— 保持普通用户权限运行，
#       这样 Goldminer3 的 GUI 才会正常出现在用户桌面会话里。
# ---------------------------------------------------------------------------
function Ensure-StartupTask {
    if (-not (Test-Path $TaskScript)) {
        Write-Log "WARN startup task not registered, script path missing: $TaskScript"
        return $false
    }
    $arg = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{0}"' -f $TaskScript
    if ($script:UseST) {
        try {
            $action  = New-ScheduledTaskAction -Execute $PwshExe -Argument $arg -WorkingDirectory $ProjectRoot
            $trigger = New-ScheduledTaskTrigger -AtLogOn
            # 登录后延迟 30 秒再执行，给桌面会话与网络留出就绪时间
            try { $trigger.Delay = 'PT30S' } catch {}
            Register-ScheduledTask -TaskName $FullStartupTask -Action $action -Trigger $trigger -Force -ErrorAction Stop | Out-Null
            $settings = New-ScheduledTaskSettingsSet `
                -ExecutionTimeLimit ([TimeSpan]::Zero) `
                -MultipleInstances IgnoreNew `
                -AllowStartIfOnBatteries `
                -DontStopIfGoingOnBatteries `
                -StartWhenAvailable `
                -RestartCount 3 `
                -RestartInterval (New-TimeSpan -Minutes 1)
            Set-ScheduledTask -TaskName $FullStartupTask -Settings $settings -ErrorAction Stop | Out-Null
            Write-Log "full startup task registered at logon (delay 30s): $FullStartupTask"
            return $true
        } catch {
            Write-Log "WARN unable to register full startup task: $_"
            return $false
        }
    } else {
        $tr = '"{0}" {1}' -f $PwshExe, $arg
        $null = & schtasks /create /tn $FullStartupTask /tr $tr /sc onlogon /f 2>&1
        if ($LASTEXITCODE -eq 0) {
            Write-Log "full startup task registered at logon: $FullStartupTask"
            return $true
        }
        Write-Log "WARN unable to register full startup task exit_code=$LASTEXITCODE"
        return $false
    }
}

# ---------------------------------------------------------------------------
# 移除「完整启动」登录自启计划任务
# ---------------------------------------------------------------------------
function Remove-StartupTask {
    if ($script:UseST) {
        try {
            Unregister-ScheduledTask -TaskName $FullStartupTask -Confirm:$false -ErrorAction Stop
            Write-Log "full startup task removed: $FullStartupTask"
            return $true
        } catch {
            Write-Log "full startup task not present or unable to remove: $FullStartupTask"
            return $false
        }
    } else {
        $null = & schtasks /delete /tn $FullStartupTask /f 2>&1
        if ($LASTEXITCODE -eq 0) { Write-Log "full startup task removed: $FullStartupTask"; return $true }
        Write-Log "full startup task not present: $FullStartupTask"
        return $false
    }
}

# ---------------------------------------------------------------------------
# 直接启动 StockDB 服务进程（最小化窗口，输出重定向到日志），并等待端口与业务校验。
# 采用与 Goldminer3 相同的方式直接拉起 stockdb.exe，不再依赖独立的「服务计划任务」，
# 以免在普通权限会话里因 RunLevel=Highest 而提交失败 / 无法自启。
# ---------------------------------------------------------------------------
function Start-StockDbService {
    Write-Log "start StockDB service process"
    if (-not (Test-Path $StockDbExe)) {
        Write-Log "ERROR stockdb.exe not found in $StockDbDir"
        return $false
    }
    if (-not (Test-Path (Join-Path $StockDbDir 'stockdb.conf'))) {
        Write-Log "WARN stockdb.conf not found in $StockDbDir"
    }
    # 若端口已就绪（例如独立的服务计划任务已抢先拉起），直接复用，避免双开
    if (Wait-Port $StockDbHost $StockDbPort 3) {
        Write-Log "StockDB already listening on ${StockDbHost}:${StockDbPort}, reuse"
        return $true
    }
    $sdLog = Join-Path $LogDir 'stockdb.log'
    $sdErr = Join-Path $LogDir 'stockdb.err'
    $sdArgs = @{
        FilePath               = $StockDbExe
        WorkingDirectory       = $StockDbDir
        WindowStyle            = 'Minimized'
        RedirectStandardOutput = $sdLog
        RedirectStandardError  = $sdErr
    }
    Start-Process @sdArgs
    if (-not (Wait-Port $StockDbHost $StockDbPort 120)) {
        Write-Log "WARN StockDB port not open after 120s"
        return $false
    }
    if (-not (Wait-StockDbQuery $StockDbHost $StockDbPort 120)) {
        Write-Log "WARN StockDB port open but daily query validation failed"
        return $false
    }
    Write-Log "StockDB service ready"
    return $true
}

# ---------------------------------------------------------------------------
# 启动项目 Python 进程（最小化窗口，输出重定向到日志）
# 优先调用项目 venv 内的 python 直启，避免 `uv run` 在开机网络未就绪时
# 尝试联网同步 / 解析依赖而长时间挂起（表现为 uv.exe 占着进程却无任何输出）。
# 仅在 venv 缺失时回退到 `uv run --no-sync`（仍尽量不联网）。
# ---------------------------------------------------------------------------
function Start-PythonProcess {
    param(
        [string]$ModuleArgs,   # 形如 "python -m ..."
        [string]$LogName
    )
    $logOut = Join-Path $LogDir $LogName
    $logErr = Join-Path $LogDir ($LogName -replace '\.log$', '.err')

    $venvPy = Join-Path $BridgeDir '.venv' 'Scripts' 'python.exe'
    if (Test-Path $venvPy) {
        # venv 已就绪：直接调用其 python，完全跳过 uv / 网络
        $tokens = $ModuleArgs -split ' '
        # 去掉开头的 "python"，因为可执行体本身已经是 python
        if ($tokens.Count -gt 1 -and $tokens[0] -eq 'python') {
            $tokens = $tokens[1..($tokens.Length - 1)]
        }
        $exe      = $venvPy
        $progArgs = $tokens
        Write-Log "launch via venv python: $venvPy"
    } else {
        # venv 缺失：回退 uv，并加 --no-sync 尽量不联网
        $uvExe = (Get-Command uv -ErrorAction SilentlyContinue)?.Source
        if (-not $uvExe) { $uvExe = 'uv' }
        $progArgs = @('--project', $BridgeDir, 'run', '--no-sync') + ($ModuleArgs -split ' ')
        $exe      = $uvExe
        Write-Log "venv missing, fallback to uv (--no-sync): $uvExe"
    }

    $psi = @{
        FilePath               = $exe
        ArgumentList           = $progArgs
        WorkingDirectory       = $ProjectRoot
        WindowStyle            = 'Minimized'
        RedirectStandardOutput = $logOut
        RedirectStandardError  = $logErr
    }
    Start-Process @psi
}

# ---------------------------------------------------------------------------
# 仅校正计划任务注册（不启动、不打断任何进程）
# ---------------------------------------------------------------------------
# 使用场景：
#   * 仓库/脚本路径迁移后，历史任务的动作仍指向旧路径（任务名在、跑起来无效）；
#   * 手工删过任务，需要在不重启桥接的前提下补回注册；
#   * 巡检后确认「每日 07:00 更新 + 登录启动服务」两类任务内容是否与脚本一致。
# 与完整启动的区别：只做任务注册这一段，不碰 Goldminer3 / stockdb.exe / uvicorn。
# 需要管理员权限：这些任务以最高权限注册，非提权会话删除/覆盖会被拒绝访问。
# ---------------------------------------------------------------------------
function Invoke-RepairTasks {
    if (-not (Test-Path $LogDir)) { New-Item -ItemType Directory -Path $LogDir -Force | Out-Null }
    Write-Log "task repair begin"
    Resolve-StockDbUpdater
    Remove-StockDbUpdateTasks
    $ec = Ensure-StockDbUpdateTasks
    if (-not (Ensure-StockDbServiceTask)) { $ec = 1 }
    if ($ec -eq 0) { Write-Log "task repair done" } else { Write-Log "task repair finished with errors" }
    return $ec
}

# ---------------------------------------------------------------------------
# 主启动流程
# ---------------------------------------------------------------------------
function Invoke-Startup {
    if (-not (Test-Path $LogDir)) { New-Item -ItemType Directory -Path $LogDir -Force | Out-Null }
    Push-Location $Root
    try {
        Write-Log "startup begin"
        Resolve-StockDbUpdater
        Remove-StockDbUpdateTasks
        Ensure-StockDbUpdateTasks | Out-Null
        Ensure-StockDbServiceTask | Out-Null

        Write-Log "start Goldminer3"
        if (Test-Path $Goldminer) {
            # 重定向到日志文件：Goldminer3/Electron 对「非 TTY」的 stdout 直接写出 UTF-8，
            # 可避免控制台以 GBK 代码页解读产生的乱码；同时让启动控制台保持整洁。
            $gmLog = Join-Path $LogDir 'goldminer3.log'
            $gmErr = Join-Path $LogDir 'goldminer3.err'
            $gmArgs = @{
                FilePath                = $Goldminer
                WindowStyle             = 'Normal'
                RedirectStandardOutput  = $gmLog
                RedirectStandardError   = $gmErr
            }
            Start-Process @gmArgs
        } else {
            Write-Log "WARN goldminer3.exe not found: $Goldminer"
        }

        Write-Log "wait gm terminal service 127.0.0.1:7001"
        if (-not (Wait-Port '127.0.0.1' 7001 90)) {
            Write-Log "WARN gm terminal service 7001 not ready after 90s"
        }

        if (-not (Start-StockDbService)) {
            Write-Log "WARN StockDB service not ready after startup"
        }

        Start-Sleep -Seconds 5

        Write-Log "start gm_api_agent"
        Start-PythonProcess -ModuleArgs 'python -m gmtrade_bridge.gm_api_agent' -LogName 'gm_api_agent.log'

        Start-Sleep -Seconds 12

        Write-Log "start gmtrade_bridge uvicorn"
        Start-PythonProcess -ModuleArgs 'python -m uvicorn gmtrade_bridge.main:app --host 0.0.0.0 --port 4400' -LogName 'gmtrade_bridge.log'

        Write-Log "startup commands submitted"
    } finally {
        Pop-Location
    }
}

# ---------------------------------------------------------------------------
# 仅热更新 StockDB 数据
# ---------------------------------------------------------------------------
function Invoke-StockDbUpdate {
    if (-not (Test-Path $LogDir)) { New-Item -ItemType Directory -Path $LogDir -Force | Out-Null }
    Push-Location $StockDbDir
    try {
        Write-Log "StockDB hot update begin"
        Resolve-StockDbUpdater
        if (-not $script:StockDbUpdater) { Write-Log "ERROR StockDB updater exe not found under $StockDbDir"; return 2 }
        if (-not (Test-Path $script:StockDbUpdater)) { Write-Log "ERROR StockDB updater not found: $script:StockDbUpdater"; return 2 }
        Write-Log "launching StockDB updater: $script:StockDbUpdater"
        & $script:StockDbUpdater
        $ec = $LASTEXITCODE
        Write-Log "StockDB hot update exit_code=$ec"
        return $ec
    } finally {
        Pop-Location
    }
}

# ---------------------------------------------------------------------------
# 以服务进程方式前台运行 stockdb.exe（供计划任务调用）
# ---------------------------------------------------------------------------
function Invoke-StockDbService {
    if (-not (Test-Path $LogDir)) { New-Item -ItemType Directory -Path $LogDir -Force | Out-Null }
    Push-Location $StockDbDir
    try {
        Write-Log "StockDB service task process begin"
        if (-not (Test-Path $StockDbExe)) {
            Write-Log "ERROR stockdb.exe not found in $StockDbDir"
            return 1
        }
        & $StockDbExe >> (Join-Path $LogDir 'stockdb.log') 2>&1
        $ec = $LASTEXITCODE
        Write-Log "StockDB service task process exit_code=$ec"
        return $ec
    } finally {
        Pop-Location
    }
}

# ---------------------------------------------------------------------------
# 参数路由
# ---------------------------------------------------------------------------
# 注意：--install-startup / --uninstall-startup 是「显式」操作，
# 完整启动流程（default 分支）不会自动注册自启任务，
# 避免用户手动卸载后又被下一次手动启动悄悄装回去。
# ---------------------------------------------------------------------------
$Mode = if ($args.Count -gt 0) { $args[0] } else { '' }
switch ($Mode) {
    '--stockdb-update'    { $code = Invoke-StockDbUpdate;  exit $code }
    '--stockdb-service'   { $code = Invoke-StockDbService; exit $code }
    '--repair-tasks'      { $code = Invoke-RepairTasks;    exit $code }
    '--install-startup'   { if (Ensure-StartupTask) { exit 0 } else { exit 1 } }
    '--uninstall-startup' { if (Remove-StartupTask) { exit 0 } else { exit 1 } }
    default               { Invoke-Startup; exit 0 }
}
