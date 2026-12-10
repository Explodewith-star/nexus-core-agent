@echo off
setlocal EnableExtensions DisableDelayedExpansion

rem Usage: start-nexus.bat [local] [both^|platform^|channel^|channel-dry^|check^|channel-check]
rem Keep this file ASCII so cmd.exe can parse it in any console code page.

set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
rem uv selects each project's environment from its working directory.
set "VIRTUAL_ENV="
if /I "%~1"=="--run-wechat-channel" goto run_channel
set "MODE=%~1"
set "LOCAL_ONLY="
if /I "%MODE%"=="local" (
    set "LOCAL_ONLY=1"
    set "MODE=%~2"
)
if not defined MODE set "MODE=both"
set "VALID_MODE="
for %%i in (both platform channel channel-dry check channel-check) do if /I "%MODE%"=="%%i" set "VALID_MODE=1"
if not defined VALID_MODE (
    echo [X] Usage: start-nexus.bat [local] [both^|platform^|channel^|channel-dry^|check^|channel-check]
    exit /b 2
)
set "CHANNEL_ONLY="
set "CHECK_ONLY="
set "CHANNEL_PROBED="
for %%i in (channel channel-dry channel-check) do if /I "%MODE%"=="%%i" set "CHANNEL_ONLY=1"
for %%i in (check channel-check) do if /I "%MODE%"=="%%i" set "CHECK_ONLY=--check-only"

if not exist "%ROOT%\.env" (
    echo [X] Missing .env. Copy .env.example to .env and fill in your local settings.
    goto failed
)
where uv >nul 2>&1
if errorlevel 1 (
    echo [X] uv is unavailable on PATH.
    goto failed
)

if defined LOCAL_ONLY (
    set "NEXUS_DATABASE_URL="
    set "NEXUS_REDIS_URL="
    set "NEXUS_CHANNEL_REDIS_URL="
    goto local_data
)
if defined NEXUS_LAUNCH_CLOUD goto external_data
if defined CHANNEL_ONLY if defined NEXUS_CHANNEL_REDIS_URL goto external_data
if defined CHANNEL_ONLY if defined NEXUS_REDIS_URL goto external_data
if defined NEXUS_DATABASE_URL if defined NEXUS_REDIS_URL goto external_data
if not exist "%ROOT%\.env.cloud" goto local_data

rem Load the complete cloud connection as a pair, then pass it to both children.
set "NEXUS_DATABASE_URL="
set "NEXUS_REDIS_URL="
set "NEXUS_CHANNEL_REDIS_URL="
set "NEXUS_LAUNCH_CLOUD=1"
pushd "%ROOT%" || goto failed
uv run --env-file .env.cloud -- cmd.exe /d /c call "%~nx0" "%MODE%"
set "RESULT=%ERRORLEVEL%"
popd
exit /b %RESULT%

:external_data
if defined CHANNEL_ONLY goto external_channel
if not defined NEXUS_DATABASE_URL goto invalid_cloud_profile
if not defined NEXUS_REDIS_URL goto invalid_cloud_profile
pushd "%ROOT%" || goto failed
uv run -- python scripts/check_data_services.py %CHECK_ONLY%
set "RESULT=%ERRORLEVEL%"
popd
if not "%RESULT%"=="0" goto failed
echo [OK] Using external PostgreSQL and Redis.
goto check_processes

:external_channel
if not defined NEXUS_CHANNEL_REDIS_URL if not defined NEXUS_REDIS_URL (
    echo [X] Set NEXUS_CHANNEL_REDIS_URL or NEXUS_REDIS_URL in the external profile.
    goto failed
)
goto channel_probe

:channel_probe
pushd "%ROOT%" || goto failed
uv run -- python scripts/check_data_services.py --channel-only %CHECK_ONLY%
set "RESULT=%ERRORLEVEL%"
popd
if not "%RESULT%"=="0" goto failed
if defined CHECK_ONLY exit /b 0
set "CHANNEL_PROBED=1"
goto check_processes

:invalid_cloud_profile
echo [X] .env.cloud must contain both NEXUS_DATABASE_URL and NEXUS_REDIS_URL.
goto failed

:local_data
if /I "%MODE%"=="channel-check" goto channel_probe
docker info >nul 2>&1
if errorlevel 1 (
    echo [X] Local Docker is unavailable. Start Docker Desktop for local mode.
    echo     For cloud mode, place .env.cloud in the project and reopen this script.
    goto failed
)
pushd "%ROOT%" || goto failed
if /I "%MODE%"=="check" (
    docker compose ps postgres redis
) else (
    if defined CHANNEL_ONLY (
        docker compose up -d --no-recreate redis
    ) else (
        docker compose up -d --no-recreate postgres redis
    )
)
set "RESULT=%ERRORLEVEL%"
popd
if not "%RESULT%"=="0" goto failed

:check_processes
set "PORT_BUSY="
netstat -ano | findstr /R /C:"127.0.0.1:8000 .*LISTENING" >nul
if not errorlevel 1 set "PORT_BUSY=1"

set "CHANNEL_BUSY="
powershell -NoProfile -Command "$p=Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'python.exe' -and $_.CommandLine -like '*nexus_channel_wechat*' }; if($p){exit 0}else{exit 1}" >nul 2>&1
if not errorlevel 1 set "CHANNEL_BUSY=1"

if /I not "%MODE%"=="platform" (
    tasklist /FI "IMAGENAME eq Weixin.exe" 2>nul | findstr /I "Weixin.exe" >nul
    if errorlevel 1 (
        tasklist /FI "IMAGENAME eq WeChat.exe" 2>nul | findstr /I "WeChat.exe" >nul
    )
    if errorlevel 1 (
        echo [X] Open and sign in to desktop WeChat before running the channel.
        goto failed
    )
)
if not exist "%ROOT%\config\preferences\ds_whale.json" echo [!] Seed preferences file is missing.
if /I "%MODE%"=="check" (
    echo [OK] Startup checks completed.
    exit /b 0
)

if /I not "%MODE%"=="channel" if /I not "%MODE%"=="channel-dry" (
    if defined PORT_BUSY (
        echo [i] Port 8000 is already in use. Skipping platform launch.
    ) else (
        echo [i] Starting the platform on http://127.0.0.1:8000
        start "Nexus-Platform" /D "%ROOT%" cmd /d /k "uv run uvicorn nexus.bootstrap.api:create_app --factory --host 127.0.0.1 --port 8000 --log-level info"
    )
)

if /I not "%MODE%"=="platform" (
    if /I "%MODE%"=="channel-dry" set "NEXUS_CHANNEL_SEND_BACKEND=dry"
    if defined CHANNEL_BUSY (
        echo [i] WeChat channel is already running. Stop it before changing modes.
    ) else (
        if defined CHANNEL_ONLY if not defined CHANNEL_PROBED if not defined PORT_BUSY echo [!] The platform is not listening on port 8000.
        if /I not "%MODE%"=="channel-dry" (
            call :prepare_voice_capture
            if errorlevel 1 echo [!] Could not prepare CABLE Output. Continuing channel startup.
        )
        if defined CHANNEL_ONLY goto run_channel
        start "Nexus-WeChat" /D "%ROOT%" "%ComSpec%" /d /c call "%~nx0" --run-wechat-channel
        if errorlevel 1 (
            echo [X] Could not open the WeChat channel window.
            goto failed
        )
    )
)
if defined CHANNEL_ONLY goto success

echo [i] Waiting for the platform health check.
powershell -NoProfile -Command "for($i=0;$i -lt 40;$i++){try{$h=Invoke-RestMethod 'http://127.0.0.1:8000/health' -TimeoutSec 2; if($h.status -eq 'ok'){exit 0}}catch{}; Start-Sleep -Seconds 1}; exit 1"
if errorlevel 1 (
    echo [X] Platform did not become ready. See the Nexus-Platform window.
    goto failed
)
echo [OK] Platform health check passed.

:success
pause
exit /b 0

:failed
if not defined CHECK_ONLY pause
exit /b 1

:run_channel
pushd "%ROOT%\channels\wechat_desktop" || goto failed
if not exist "%ROOT%\logs\" mkdir "%ROOT%\logs"
set "CHANNEL_LOG=%ROOT%\logs\wechat-channel.log"
set "PYTHONIOENCODING=utf-8"
echo [i] Starting the WeChat channel in this window. Press Ctrl+C to stop it.
echo [i] WeChat channel log: "%CHANNEL_LOG%"
rem Redirect inside a child cmd so QuickEdit cannot block app or vendor output.
"%ComSpec%" /d /c uv run --locked python -u -m nexus_channel_wechat ^>^> "%CHANNEL_LOG%" 2^>^&1
set "RESULT=%ERRORLEVEL%"
popd
if "%RESULT%"=="0" (
    echo [i] WeChat channel stopped.
) else (
    echo [X] WeChat channel exited with code %RESULT%. See the log above.
    pause
)
exit /b %RESULT%

:prepare_voice_capture
pushd "%ROOT%\channels\wechat_desktop" || exit /b 1
uv run --locked python scripts/probe_voice_out.py prepare-cable
set "RESULT=%ERRORLEVEL%"
popd
exit /b %RESULT%
