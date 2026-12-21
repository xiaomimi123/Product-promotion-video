# 注册 8767 爆款复刻工作台常驻计划任务 + 防火墙放行 + 每日缓存自动清理计划任务
$ErrorActionPreference = "Stop"

$RootDir = Split-Path -Parent $PSScriptRoot
$WatchdogScript = Join-Path $PSScriptRoot "workbench_watchdog.ps1"
$CleanupScript = Join-Path $PSScriptRoot "cleanup_comfy_cache.py"
$VenvPython = Join-Path $RootDir ".venv\Scripts\python.exe"
$PwshBin = (Get-Command pwsh -ErrorAction SilentlyContinue)?.Source
if (-not $PwshBin) { $PwshBin = (Get-Command powershell).Source }

# 1. Windows 防火墙放行局域网访问 TCP 8767
$fwName = "Drama Studio Workbench 8767"
if (-not (Get-NetFirewallRule -DisplayName $fwName -ErrorAction SilentlyContinue)) {
    New-NetFirewallRule -DisplayName $fwName -Direction Inbound -Protocol TCP -LocalPort 8767 -Action Allow | Out-Null
    Write-Output "Created firewall rule: $fwName"
} else {
    Write-Output "Firewall rule already exists: $fwName"
}

# 2. 注册 8767 常驻计划任务（登录自启、不限运行时间、崩溃自动拉起、与 Orca 完全解耦）
$taskName = "DramaStudioWorkbench8767"
$action = New-ScheduledTaskAction `
    -Execute $PwshBin `
    -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$WatchdogScript`"" `
    -WorkingDirectory $RootDir
$trigger = New-ScheduledTaskTrigger -AtLogOn
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1)
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Highest

Register-ScheduledTask `
    -TaskName $taskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Principal $principal `
    -Description "爆款视频复刻工作台 (端口 8767) 独立常驻守护进程，崩溃自动重启" `
    -Force | Out-Null
Write-Output "Registered scheduled task: $taskName"

# 3. 注册每日 04:00 ComfyUI 过期缓存清理计划任务（保留 7 天）
$cleanTaskName = "MiniMaxH3CacheCleanup"
$cleanAction = New-ScheduledTaskAction `
    -Execute $VenvPython `
    -Argument "`"$CleanupScript`" --days 7" `
    -WorkingDirectory $RootDir
$cleanTrigger = New-ScheduledTaskTrigger -Daily -At 4:00AM
$cleanSettings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 15)

Register-ScheduledTask `
    -TaskName $cleanTaskName `
    -Action $cleanAction `
    -Trigger $cleanTrigger `
    -Settings $cleanSettings `
    -Principal $principal `
    -Description "每日自动清理 ComfyUI 7 天前历史输入输出缓存，防止 D 盘爆满" `
    -Force | Out-Null
Write-Output "Registered scheduled task: $cleanTaskName"
