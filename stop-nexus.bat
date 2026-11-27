@echo off
chcp 65001 >nul
setlocal EnableExtensions

rem ===========================================================================
rem
rem ===========================================================================

echo.
echo Stopping NexusCoreAgent...
echo.

powershell -NoProfile -Command ^
  "$killed=@();" ^
  "$conn=Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue;" ^
  "foreach($c in $conn){ $p=Get-Process -Id $c.OwningProcess -ErrorAction SilentlyContinue; if($p){ Stop-Process -Id $p.Id -Force; $killed+='platform (pid ' + $p.Id + ')' } };" ^
  "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" -ErrorAction SilentlyContinue | Where-Object { $_.CommandLine -like '*nexus_channel_wechat*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue; $killed+='channel (pid ' + $_.ProcessId + ')' };" ^
  "if($killed.Count -eq 0){ Write-Host '[i] No platform or channel processes are running' } else { $killed | ForEach-Object { Write-Host ('[OK] Stopped ' + $_) } }"

echo.
echo Data services are still available.
echo       To stop the local containers: docker compose stop postgres redis
echo.
pause
endlocal
