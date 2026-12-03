@echo off
setlocal
set "MODE=channel"
if /I "%~1"=="check" set "MODE=channel-check"
call "%~dp0start-nexus.bat" "%MODE%"
exit /b %errorlevel%
