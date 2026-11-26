@echo off
chcp 65001 >nul
setlocal EnableExtensions

rem ===========================================================================
rem  NexusCoreAgent 启动脚本
rem
rem  用法：
rem    start-nexus.bat            启动平台 + 微信通道（最常用）
rem    start-nexus.bat platform   只启平台（调试 /health、跑调试入口时用）
rem    start-nexus.bat channel    只启微信通道（平台已经在跑时用）
rem    start-nexus.bat channel-dry 只启微信通道，进程级强制 dry，不改 .env
rem    start-nexus.bat check      只做环境体检，不启动任何东西
rem
rem  为什么是两个进程：
rem    平台负责"想"（决策 / 生成 / 门禁 / outbox relay / 自动回复 worker），
rem    通道负责"看和说"（读微信 UIA、发消息）。
rem    只有平台 = 消息进不来；只有通道 = 采到了没人决策，你发消息不会有人回。
rem ===========================================================================

set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
set "MODE=%~1"
if "%MODE%"=="" set "MODE=both"
set "CHANNEL_DRY=0"
if /I "%MODE%"=="channel-dry" set "CHANNEL_DRY=1"

set "FAILED=0"

echo.
echo ============================================================
echo   NexusCoreAgent  ^|  模式: %MODE%
echo   仓库: %ROOT%
echo ============================================================
echo.

rem --------------------------------------------------------------- 1. .env
if not exist "%ROOT%\.env" (
    echo [X] 缺少 .env
    echo     没有它就没有 DEEPSEEK_API_KEY，模型调不通，回复永远是空的。
    echo     做法: copy .env.example .env  然后填 NEXUS_DEEPSEEK_API_KEY
    set "FAILED=1"
) else (
    echo [OK] .env 存在
)

rem ------------------------------------------------------------------ 2. uv
where uv >nul 2>&1
if errorlevel 1 (
    echo [X] 找不到 uv
    echo     本项目一律用 uv run，系统默认 Python 是 3.14 而项目锁 3.12，
    echo     直接 python 会用到错的解释器。
    set "FAILED=1"
) else (
    for /f "tokens=2" %%v in ('uv --version 2^>nul') do echo [OK] uv %%v
)

rem -------------------------------------------------------------- 3. 数据服务
set "EXTERNAL_DATA=0"
if defined NEXUS_DATABASE_URL if defined NEXUS_REDIS_URL set "EXTERNAL_DATA=1"
if "%EXTERNAL_DATA%"=="1" (
    echo [OK] 使用进程环境指定的 PostgreSQL 和 Redis，跳过本地 Docker
) else (
    docker info >nul 2>&1
    if errorlevel 1 (
        echo [!] Docker 未运行 —— 数据库和 Redis 起不来
        echo     平台会在连库时崩。先打开 Docker Desktop 再重跑本脚本。
        set "FAILED=1"
    ) else (
        docker ps --format "{{.Names}}" 2>nul | findstr /C:"nexus-postgres" >nul
        if errorlevel 1 (
            echo [!] nexus-postgres 没在跑，正在启动容器...
            pushd "%ROOT%"
            docker compose up -d
            popd
            timeout /t 8 /nobreak >nul
        ) else (
            echo [OK] postgres / redis 容器在跑
        )
    )
)

rem --------------------------------------------------------- 4. 端口 8000
netstat -ano | findstr /R /C:"127.0.0.1:8000 .*LISTENING" >nul 2>&1
if not errorlevel 1 (
    set "PORT_BUSY=1"
    echo [!] 8000 端口已被占用 —— 平台可能已经在跑了
    echo     若那是上次没关干净的进程，先执行 stop-nexus.bat
) else (
    set "PORT_BUSY=0"
    echo [OK] 8000 端口空闲
)

rem ------------------------------------------------------- 4b. 通道是否已在运行
powershell -NoProfile -Command "$p=Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'python.exe' -and $_.CommandLine -like '*nexus_channel_wechat*' }; if($p){exit 0}else{exit 1}" >nul 2>&1
if not errorlevel 1 (
    set "CHANNEL_BUSY=1"
    echo [!] 微信通道进程已在运行
    if "%CHANNEL_DRY%"=="1" echo     当前进程不会被切换到 dry；请先运行 stop-nexus.bat 再启动 channel-dry。
) else (
    set "CHANNEL_BUSY=0"
    echo [OK] 微信通道未运行
)

rem ------------------------------------------------------- 5. 微信（通道要用）
if /I not "%MODE%"=="platform" (
    tasklist /FI "IMAGENAME eq Weixin.exe" 2>nul | findstr /I "Weixin.exe" >nul
    if errorlevel 1 (
        tasklist /FI "IMAGENAME eq WeChat.exe" 2>nul | findstr /I "WeChat.exe" >nul
    )
    if errorlevel 1 (
        echo [!] 微信没在运行 —— 通道要靠 UIA 读写微信窗口，会直接启动失败
        echo     请先登录微信再重跑。
        set "FAILED=1"
    ) else (
        echo [OK] 微信在运行
    )
)

rem ---------------------------------------------- 6. 种子偏好（她会"没有口味"）
if exist "%ROOT%\config\preferences\ds_whale.json" (
    echo [OK] 种子偏好文件存在
) else (
    echo [!] 缺 config\preferences\ds_whale.json
    echo     不会崩，但她会变得没有主见（回复"都行""随便"）。
)

echo.

if "%MODE%"=="check" (
    echo 体检结束（未启动任何进程）。
    goto :end
)
if "%FAILED%"=="1" (
    echo [中止] 上面有 [X] 级问题，先修掉再启动。
    goto :end
)

rem =============================================================== 启动
if /I not "%MODE%"=="channel" if /I not "%MODE%"=="channel-dry" (
    if "%PORT_BUSY%"=="1" (
        echo [跳] 平台已在运行，不重复启动
    ) else (
        echo [起] 平台   --^>  http://127.0.0.1:8000
        start "Nexus-Platform" /D "%ROOT%" cmd /k "uv run uvicorn nexus.bootstrap.api:create_app --factory --host 127.0.0.1 --port 8000 --log-level info"
    )
)

if /I not "%MODE%"=="platform" (
    rem 只启通道时平台可能没跑：通道采到消息后会推给后端，后端不在就白采了。
    rem 这个症状特别难查——通道日志一切正常，只是没人回复。
    if "%PORT_BUSY%"=="0" (
        if /I "%MODE%"=="channel" echo [!] 平台没在跑，通道采到消息也没有决策。
        if /I "%MODE%"=="channel-dry" echo [!] 平台没在跑，通道采到消息也没有决策。
        if /I "%MODE%"=="channel" echo     先把 start-nexus.bat platform 起起来，或者直接用 start-nexus.bat。
        if /I "%MODE%"=="channel-dry" echo     先把 start-nexus.bat platform 起起来。
    )
    if "%CHANNEL_BUSY%"=="1" (
        echo [跳] 不重复启动微信通道
    ) else (
        if "%CHANNEL_DRY%"=="1" (
            set "NEXUS_CHANNEL_SEND_BACKEND=dry"
            echo [安全模式] 本次通道进程强制 dry；不会修改 .env
        )
        echo [起] 微信通道 --^>  channels\wechat_desktop
        start "Nexus-WeChat" /D "%ROOT%\channels\wechat_desktop" cmd /k "uv run python -m nexus_channel_wechat"
    )
)

rem =========================================================== 健康检查
if /I "%MODE%"=="channel" goto :end
if /I "%MODE%"=="channel-dry" goto :end

echo.
echo 等待平台就绪（最多 40 秒）...
powershell -NoProfile -Command ^
  "$ok=$false; for($i=0;$i -lt 20;$i++){ Start-Sleep -Seconds 2; try { $h=Invoke-RestMethod 'http://127.0.0.1:8000/health' -TimeoutSec 3; $ok=$true; break } catch {} }; if($ok){ Write-Host '[OK] 平台已就绪'; $h | ConvertTo-Json -Depth 5 } else { Write-Host '[X] 40 秒内没起来，去看 Nexus-Platform 窗口里的报错' }"

:end
echo.
echo 常用命令：
echo   stop-nexus.bat          停止平台与通道
echo   start-nexus.bat check   只做环境体检
echo.
if /I not "%MODE%"=="check" pause
endlocal
