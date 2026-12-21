# 爆款视频复刻工作台（8767）独立常驻守护脚本
# 由 Windows 计划任务 DramaStudioWorkbench8767 拉起，不依赖 Orca 或终端生命周期，崩溃 3 秒自动重启

$ErrorActionPreference = "Continue"
$RootDir = Split-Path -Parent $PSScriptRoot
Set-Location $RootDir

$LogDir = Join-Path $RootDir "logs"
if (-not (Test-Path $LogDir)) {
    New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
}
$LogFile = Join-Path $LogDir "workbench.log"
$PrevLog = Join-Path $LogDir "workbench.prev.log"
$ExePath = Join-Path $RootDir ".venv\Scripts\drama-studio.exe"

$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8 = "1"
$env:ORCA_CLI_COMMAND = "C:\Users\Administrator\AppData\Local\Programs\orca\resources\bin\orca.exe"
$extraPaths = @(
    "D:\VideoResearch\_internal\ffmpeg",
    "C:\Users\Administrator\ffmpeg\ffmpeg-9.0.2-essentials_build\bin",
    "C:\Users\Administrator\.local\bin",
    "C:\Users\Administrator\AppData\Local\Programs\orca\resources\bin"
)
foreach ($p in $extraPaths) {
    if ((Test-Path $p) -and ($env:PATH -notlike "*$p*")) {
        $env:PATH = "$env:PATH;$p"
    }
}

function Write-WatchdogLog([string]$Msg) {
    $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content -Path $LogFile -Value "[$ts] [watchdog] $Msg" -Encoding UTF8
}

function Rotate-LogIfNeeded {
    if ((Test-Path $LogFile) -and ((Get-Item $LogFile).Length -gt 20MB)) {
        Move-Item -Path $LogFile -Destination $PrevLog -Force -ErrorAction SilentlyContinue
    }
}

Write-WatchdogLog "Watchdog started (PID=$PID, Root=$RootDir)"

while ($true) {
    Rotate-LogIfNeeded

    if (-not (Test-Path $ExePath)) {
        Write-WatchdogLog "ERROR: $ExePath not found, retry in 10s..."
        Start-Sleep -Seconds 10
        continue
    }

    # 若 8767 端口已有监听进程，等待其释放，绝不飘移到 8788 导致双实例
    $busy = Get-NetTCPConnection -LocalPort 8767 -State Listen -ErrorAction SilentlyContinue
    if ($busy) {
        Start-Sleep -Seconds 5
        continue
    }

    Write-WatchdogLog "Launching drama-studio serve --lan --port 8767 ..."
    try {
        & $ExePath serve --lan --port 8767 *>> $LogFile
        $code = $LASTEXITCODE
        Write-WatchdogLog "drama-studio exited with code $code; restarting in 3s..."
    } catch {
        Write-WatchdogLog "Exception launching drama-studio: $_ ; restarting in 3s..."
    }
    Start-Sleep -Seconds 3
}
