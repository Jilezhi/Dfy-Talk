param([switch]$NoStart)
# 大肥鱼 Talk · 安装 NapCat 开机任务
#
# 为什么需要这个：
#   NapCat 要拉起 QQ 并注入，如果不用管理员权限，QQ 会崩在 QQNT.dll，
#   报 "error code v2:-8"，3000 端口永远起不来，桥接一直重连。
#   但每次手动提权都要点 UAC，开机自启时没人点就卡住了。
#
# 做法：注册一个「登录时触发、以最高权限运行」的计划任务。
#   - RunLevel Highest：不用再点 UAC
#   - AtLogOn：开机登录后自动跑
#   - 只跑在用户会话里（InteractiveToken），NapCat 必须在桌面会话才能拉起 QQ
#
# 只在安装/更换 QQ 号时需要执行一次，之后开机自动生效。
# 必须以管理员身份运行（右键这个 bat ->「以管理员身份运行」）。

$ErrorActionPreference = 'Stop'

# 本脚本在 脚本\ 子目录里：exe、agent 在上一级；静默启动脚本在 ..\系统\。
$rootDir = Split-Path -Parent $PSScriptRoot
$agentDir = Join-Path $rootDir 'agent'
$nap  = Join-Path $agentDir 'qq-bridge\napcat\_installer\NapCat.52230.Shell'
$boot = Join-Path $nap 'NapCatWinBootMain.exe'
$task = '大肥鱼TalkNapCat'

if (-not (Test-Path -LiteralPath $boot)) {
    Write-Host "找不到 NapCat 启动器：$boot" -ForegroundColor Red
    Write-Host '请先安装 NapCat。'
    exit 1
}

# 从 .env 里读机器人 QQ 号（和老脚本一致）
$botQQ = ''
$envFile = Join-Path $agentDir 'qq-bridge\.env'
if (Test-Path -LiteralPath $envFile) {
    $hit = Select-String -LiteralPath $envFile -Pattern '^\s*BOT_QQ\s*=\s*(\d+)' | Select-Object -First 1
    if ($hit) { $botQQ = $hit.Matches[0].Groups[1].Value }
}
if (-not $botQQ) {
    Write-Host '没从 agent\qq-bridge\.env 读到 BOT_QQ，请先确认配置。' -ForegroundColor Yellow
    exit 1
}

# 静默启动：直接跑 NapCatWinBootMain.exe 会留一个黑窗口，关掉它就等于杀掉 QQ。
# 用 wscript 跑 VBS，让启动器以 SW_HIDE 起来，界面上什么都看不到。
$vbs = Join-Path (Join-Path $rootDir '系统') '隐藏启动NapCat.vbs'
if (-not (Test-Path -LiteralPath $vbs)) {
    Write-Host "找不到静默启动脚本：$vbs" -ForegroundColor Red
    exit 1
}

Write-Host "启动器：$boot"
Write-Host "静默脚本：$vbs"
Write-Host "QQ 号 ：$botQQ"
Write-Host "任务名：$task"

$action = New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\wscript.exe" `
    -Argument ('//nologo //B "{0}" {1}' -f $vbs, $botQQ) -WorkingDirectory $nap
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName $task -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings -Force | Out-Null

Write-Host ''
Write-Host "已创建计划任务「$task」（登录时自动、最高权限）。" -ForegroundColor Green

if ($NoStart) {
    Write-Host '（-NoStart：只注册任务，不立即启动 NapCat）' -ForegroundColor DarkGray
    exit 0
}

Write-Host '现在先手动跑一次，看看能不能起来…'

Start-ScheduledTask -TaskName $task
Start-Sleep -Seconds 18

$port = Get-NetTCPConnection -LocalPort 3000 -State Listen -ErrorAction SilentlyContinue
if ($port) {
    Write-Host '成功：NapCat 已在监听 3000，桥接可以连上了。' -ForegroundColor Green
} else {
    Write-Host '注意：3000 端口还没起来，看一眼 NapCat 窗口/日志。' -ForegroundColor Yellow
}

Write-Host ''
Write-Host '以后要停掉它：' -ForegroundColor Cyan
Write-Host "  Stop-ScheduledTask -TaskName '$task'" -ForegroundColor Gray
Write-Host '要彻底取消这个任务：' -ForegroundColor Cyan
Write-Host "  Unregister-ScheduledTask -TaskName '$task' -Confirm:`$false" -ForegroundColor Gray
