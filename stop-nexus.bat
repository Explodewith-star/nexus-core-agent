@echo off
chcp 65001 >nul
setlocal EnableExtensions

rem ===========================================================================
rem  停止 NexusCoreAgent 的平台与微信通道。
rem
rem  **不用 Stop-Process -Name python**：这台机器上可能还有别的重要 Python
rem  进程在跑，按名字杀会把它们一起带走。这里只杀两种明确的：
rem    1. 占着 8000 端口的那个进程（平台）
rem    2. 命令行里含 nexus_channel_wechat 的 python（通道）
rem ===========================================================================

echo.
echo 正在停止 NexusCoreAgent...
echo.

powershell -NoProfile -Command ^
  "$killed=@();" ^
  "$conn=Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue;" ^
  "foreach($c in $conn){ $p=Get-Process -Id $c.OwningProcess -ErrorAction SilentlyContinue; if($p){ Stop-Process -Id $p.Id -Force; $killed+='平台 (pid ' + $p.Id + ')' } };" ^
  "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" -ErrorAction SilentlyContinue | Where-Object { $_.CommandLine -like '*nexus_channel_wechat*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue; $killed+='通道 (pid ' + $_.ProcessId + ')' };" ^
  "if($killed.Count -eq 0){ Write-Host '[i] 没有正在运行的平台或通道' } else { $killed | ForEach-Object { Write-Host ('[OK] 已停止 ' + $_) } }"

echo.
echo 注意：Docker 容器（postgres / redis）**没有**被停。
echo       要连库一起关: docker compose down
echo.
pause
endlocal
