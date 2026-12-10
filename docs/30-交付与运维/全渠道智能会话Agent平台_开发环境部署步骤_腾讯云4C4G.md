# Nexus 开发环境接入手册（腾讯云 Ubuntu 4C4G）

腾讯云 Ubuntu 24.04 上的 `/opt/nexus-data` 运行 PostgreSQL 17（独立库 `nexus_dev`，含 pgvector）和 Redis 7.4（DB 0，启用 AOF）。下文的 Windows 平台启动命令属于本地开发流程。截至 2026-12-01，生产 API 运行在 Ubuntu，生产微信通道走 Windows。Linux 微信已完成部分只读试验，接管仍待验收。[生产切换记录](../40-验证记录/2026-11-28-Nexus持续交付验收.md) · [迁移方案](微信客户端与Nexus服务迁移至Linux实施方案.md)

| 服务 | Windows 连接地址 | 服务器 Docker 网络 |
| --- | --- | --- |
| PostgreSQL | `127.0.0.1:15433` | `172.30.77.2:5432` |
| Redis | `127.0.0.1:16380` | `172.30.77.3:6379` |
| Nexus 平台 | `http://127.0.0.1:8000` | 在开发电脑运行 |

云端的数据库和 Redis 端口只在服务器 Docker 网络内使用。开发机通过 SSH 接入。

## 1. 在公司电脑取得代码和连接配置

在 PowerShell 进入 Nexus 仓库，更新代码并确认已准备本机的 `.env`。模型密钥、微信身份和发送开关沿用开发机配置。

```powershell
git pull --ff-only
$NexusSsh = 'ubuntu@<腾讯云实例公网 IPv4>'
scp ($NexusSsh + ':nexus-cloud.env') .env.cloud
if ($LASTEXITCODE -ne 0) { throw 'Could not download .env.cloud' }
Add-Content -LiteralPath .env.cloud -Encoding ascii -Value ('NEXUS_CLOUD_SSH_TARGET=' + $NexusSsh)
```

公网 IPv4 可在腾讯云轻量应用服务器的实例详情中查看。`.env.cloud` 提供数据库和 Redis 连接，启动时用它覆盖本机 `.env` 中的连接。这个文件含凭据，已被 Git 忽略。

如果开发机正在运行旧的本地 Nexus，先停止它和本地依赖容器。

```powershell
.\stop-nexus.bat
docker compose stop postgres redis
docker compose ps --all
```

两项本地容器的状态应为 `Exited`，数据卷保留。只使用云端依赖的开发机可跳过这一段。

## 2. 启动 Nexus

双击仓库里的 `start-nexus.bat` 即可。脚本会读取 `.env.cloud`。需要连接时，脚本会另开 SSH 窗口，完成登录后保持该窗口打开。一起启动平台及通道时，PostgreSQL 与 Redis 均需通过认证。

云端平台已运行时，双击 `start-nexus-channel.bat` 单独启动微信通道。通道检查自己的 Redis 和平台健康接口，PostgreSQL 由平台访问。可在仓库目录运行 `.\start-nexus-channel.bat check` 只验证这两个依赖。使用 `.env.cloud` 时，连接地址以该文件为准，通道可能提示这些值覆盖了 `.env` 中的配置。

单独启动通道时，启动窗口会等待通道进程退出。可在该窗口按 `Ctrl+C` 停止，Windows 询问是否终止批处理时输入 `Y`。同时启动平台和通道时，通道在单独的 `Nexus-WeChat` 窗口运行。通道异常退出时，所在窗口会显示退出码和日志路径。

Windows 启动脚本把微信通道的标准输出和错误输出追加到仓库的 `logs/wechat-channel.log`。可在另一个 PowerShell 窗口运行 `Get-Content -Encoding UTF8 .\logs\wechat-channel.log -Tail 80 -Wait`，查看自检、首轮轮询和后续日志。12 月 9 日的通道全停发生在控制台快速编辑选中文本后，发送线程写日志时阻塞，入站线程等待同一日志锁。把两路输出改到文件后，控制台文本选择不会阻塞通过该脚本启动的通道。

启用微信语音时，正常启动会校准 Windows 默认录音设备到 `CABLE Output`。启动窗口会报告校准结果，设备准备失败时通道仍继续启动。[录音设备与验证记录](../20-会话能力/微信语音出站.md#微信通道启动时校准-cable)

平台设为回环地址时，Windows 启动检查和通道直接访问本机端口或 SSH 转发端口。全天语音从启动配置读取，双击批处理后可在通道日志核对运行模式。[全天语音配置](../20-会话能力/微信语音出站.md#12-月-8-日白名单语音全天运行)

也可从 PowerShell 启动单个进程：

```powershell
.\start-nexus.bat platform
.\start-nexus.bat channel
```

如果未在 `.env.cloud` 里填写 `NEXUS_CLOUD_SSH_TARGET`，可手动打开隧道：

```powershell
ssh -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -L 127.0.0.1:15433:172.30.77.2:5432 -L 127.0.0.1:16380:172.30.77.3:6379 $NexusSsh
```

登录成功后，`ssh -N` 会保持运行。Windows 休眠或换网后如果掉线，重新建立隧道。若提示本地端口已被占用，先确认是否已有一条 Nexus 隧道。

## 3. 验证连接和运行状态

另开一个 PowerShell，进入项目目录，直接检查数据库版本和 Redis 认证。

```powershell
uv run --env-file .env.cloud -- alembic current
uv run --env-file .env.cloud -- python -c "from nexus.shared.infra.config import get_settings; from redis import Redis; print(Redis.from_url(get_settings().redis_url).ping())"
```

当前基线应显示 Alembic `d4e5f6a7b8c9 (head)`，Redis 应返回 `True`。平台启动后检查健康接口。

```powershell
Invoke-RestMethod 'http://127.0.0.1:8000/health' | Select-Object status,llm_ready
```

`/health` 应返回 `status=ok`。其中 `llm_ready` 表示平台已配置模型连接。要启用微信通道，先登录本机的桌面微信。

日常可省略 `platform` 或 `channel` 参数，一次启动两者。SSH 隧道已打开时，可运行 `.\start-nexus.bat check` 检查启动条件。从家里切到公司时，先停止家里的平台和通道，确保共享环境只有一套自动回复和出站消费者在运行。

## 4. 测试与切回本地

日常联调用云端 `nexus_dev`。集成测试会清表，执行 `pytest -m integration` 前根据[仓库测试指南](../../README.md#质量闸门)设置独立的 `NEXUS_TEST_DATABASE_URL` 与测试 Redis。代码新增迁移时，先约好共享环境的维护时间，再从目标版本运行 `uv run --env-file .env.cloud -- alembic upgrade head`。

切回本地时，先停止正在使用云端服务的平台和通道，再启动本地依赖和项目。切换连接不会合并两边新增的数据。

```powershell
.\stop-nexus.bat
docker compose start postgres redis
.\start-nexus.bat local
```

## 5. 云主机例行检查

在服务器通过 SSH 执行：

```bash
sudo docker compose -f /opt/nexus-data/compose.yaml ps
sudo docker compose -f /opt/nexus-data/compose.yaml logs --tail 50 postgres redis
df -h /
```

Nexus 的两个容器应显示 `healthy`。服务器上的 MuseSpace 使用独立的 PostgreSQL 16。2026-11-26 已移除故障的 fishTest Linux 微信服务和崩溃转储，系统盘恢复至约 27 GB 可用。

### 2026-11-26 切换验收

停掉本机写入后，按最后一次快照补迁。PostgreSQL 的 45 张表、127,416 行与快照逐表一致，其中有 15,400 条消息。Redis 的 4,551 条事件及消费组进度也校验通过。本机依赖容器停止后，通过 SSH 隧道启动了平台，`/health`、`/internal/stats` 和 `/internal/tasks/backlog` 均返回 HTTP 200。Windows 微信通道通过了 Redis 认证与 9 项启动自检。

<details>
<summary>历史部署记录（Windows Server 2025）</summary>

## 全渠道智能会话 Agent 平台：开发环境部署步骤（腾讯云 4C4G / Windows Server 2025 中文版）

> 文档性质：可执行部署手册（断点可续）  
> 目标机器：腾讯云轻量应用服务器，4 核 / 4 GB / 40 GB SSD / 3 Mbps / 无 GPU  
> 定位（见 DR-003）：**不承载平台核心**；承担「干净环境验证 + 公网入口 + 异地备份」  
> 使用方式：按 S0 → S1 → S2 顺序执行；每步有验收；中断后从「进度回填表」继续

---

## 0. 这台机器能做什么、不能做什么

| 能力 | 结论 | 依据 |
|---|---|---|
| 跑 lint / mypy / pytest（单元+契约） | ✅ 可以，内存 < 1 GB | 无外部依赖 |
| 跑 PostgreSQL + Redis + 平台 API + Worker | ❌ 不可以 | 系统空闲 2.8 GB + 业务约 2.5 GB > 4 GB |
| 跑 Docker / RAGFlow / Langfuse | ❌ 不可以 | Linux 容器需 WSL2，轻量不提供嵌套虚拟化 |
| 跑微信桌面通道 | ❌ 不可以 | 需交互式桌面会话 + 进程内存读写 |
| 作为公网入口（隧道 / TLS / 回调） | ✅ 可以 | 3 Mbps 足够 |
| 作为备份落点 | ✅ 可以 | — |

**内存预算（部署后应长期保持）**

```text
系统 + Defender + RDP 会话     ≈ 2.6 - 2.9 GB
uv / Python / pytest 峰值       ≈ 0.4 - 0.6 GB
页面文件（放在系统盘）          4 - 8 GB
--------------------------------------------------
剩余安全余量                   约 0.5 - 1.0 GB  ← 不要用来跑数据库
```

---

## S0 系统基线（约 40 分钟，含一次重启）

### S0-1 时区与时间同步

```powershell
Set-TimeZone -Id "China Standard Time"
w32tm /resync
```

**验收**：`Get-TimeZone` 输出 `China Standard Time`；`w32tm /query /status` 显示最近同步成功。

> 时间必须准确：幂等窗口、缓存命中、token 记账都依赖时间戳。轻量实例默认可能是 UTC。

### S0-2 关闭休眠（省 3~4 GB 系统盘）

```powershell
powercfg /h off
```

**验收**：`Test-Path C:\hiberfil.sys` 返回 `False`。

### S0-3 处理 Windows Update（先跑完一次再锁）

```powershell
# 第一步：先把积压更新装完（可能耗时 20-40 分钟，会重启）
Install-Module PSWindowsUpdate -Force -Confirm:$false -Scope AllUsers -ErrorAction SilentlyContinue
Get-WindowsUpdate -Install -AcceptAll -AutoReboot:$false
```

装完**手动重启一次**，然后执行：

```powershell
# 第二步：把自动更新改为手动，避免白天突然重启
Set-Service wuauserv -StartupType Manual
sconfig
# 在 sconfig 菜单 5 中选择：手动下载并安装更新 / 禁用自动更新
```

**验收**：`Get-Service wuauserv | Select-Object Status, StartType` 显示 `Manual`。

> 40 GB 系统盘并不宽裕，**先跑完更新**能避免后面反复被磁盘不足打断。若更新后可用空间 < 12 GB，见 S4-2 清理。

### S0-4 设置页面文件（4 GB 内存必须做）

```powershell
$sys = Get-CimInstance Win32_ComputerSystem
if ($sys.AutomaticManagedPagefile) {
    Set-CimInstance -InputObject $sys -Property @{AutomaticManagedPagefile = $false}
}
$pf = Get-CimInstance Win32_PageFileSetting -Filter "Name='C:\\pagefile.sys'" -ErrorAction SilentlyContinue
if ($null -eq $pf) {
    New-CimInstance -ClassName Win32_PageFileSetting -Property @{Name='C:\pagefile.sys'; InitialSize=4096; MaximumSize=8192}
} else {
    Set-CimInstance -InputObject $pf -Property @{InitialSize=4096; MaximumSize=8192}
}
Get-CimInstance Win32_PageFileSetting | Select-Object Name, InitialSize, MaximumSize
```

**验收**：输出 `C:\pagefile.sys  4096  8192`（重启后 `Get-CimInstance Win32_PageFileUsage` 显示已分配）。

### S0-5 UTF-8 与长路径（**重要：承接本地已踩过的 GBK 坑**）

```powershell
[Environment]::SetEnvironmentVariable("PYTHONUTF8", "1", "Machine")
[Environment]::SetEnvironmentVariable("PYTHONIOENCODING", "utf-8", "Machine")
git config --system core.longpaths true
chcp 65001
```

**验收**：新开一个 PowerShell 窗口执行 `$env:PYTHONUTF8`，输出 `1`。

> 本地已经踩过两个坑，服务器上必须提前规避：
> - `import-linter` 用系统编码读配置 → 中文 Windows 会崩（所以我们把 `.importlinter` 写成纯 ASCII）
> - 项目路径 + 中文文档名会超过 260 字符 → `core.longpaths`

### S0-6 RDP 改端口 + 只放必要端口

```powershell
# 改 RDP 端口（示例 53389，可自定）
Set-ItemProperty -Path "HKLM:\System\CurrentControlSet\Control\Terminal Server\WinStations\RDP-Tcp" -Name PortNumber -Value 53389
New-NetFirewallRule -DisplayName "RDP-53389" -Direction Inbound -Protocol TCP -LocalPort 53389 -Action Allow
Restart-Service TermService -Force
```

然后在**腾讯云控制台 → 轻量应用服务器 → 防火墙**：
- 放通 TCP `53389`（源 IP 建议限制为你家/公司固定 IP）
- **删除**默认的 3389 规则

**验收**：用新端口重新连一次（原会话会断，属正常）。

> 密钥登录替代方案：Windows 上可启用 SSH（Server 2025 内置 OpenSSH Server），后续要用 `git`/`uv` 远程操作会更顺手：
> ```powershell
> Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
> Set-Service sshd -StartupType Automatic; Start-Service sshd
> ```

### S0-7 降低 RDP 显示开销（3 Mbps 带宽优化）

远程桌面客户端 → 显示 → 选择 `640x480`~`1280x800`，体验 → 勾选「局域网/低带宽」，关闭字体平滑与桌面背景。

**验收**：操作延迟明显下降。

**S0 完成标志**：重启一次后，`Get-TimeZone`、`Get-Service wuauserv`、`Get-CimInstance Win32_PageFileSetting` 三项均符合预期。

---

## S1 开发工具链（约 20 分钟）

> 全部为「用户级安装」，不污染系统 Python。

### S1-1 安装 Git for Windows

下载安装包（或用你本地已有的安装器上传）：<https://git-scm.com/download/win>  
安装时保持默认，**勾选 "Use Git from the Windows Command Prompt"**。

```powershell
git --version
git config --global core.autocrlf false
git config --global core.longpaths true
git config --global i18n.commitEncoding utf-8
git config --global user.name  "你的名字"
git config --global user.email "你的 Gitee 邮箱"
```

**验收**：`git config --global --list` 能看到上述 5 项。

> `core.autocrlf false` 是刻意的：仓库已用 `.gitattributes` 统一为 LF，Windows 上不要再做二次转换。

### S1-2 安装 uv（唯一需要的 Python 工具）

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

**新开一个 PowerShell 窗口**后：

```powershell
uv --version
```

**验收**：输出版本号（≥ 0.5）。

### S1-3 安装 Python 3.12（项目锁定版本）

```powershell
uv python install 3.12
uv python list
```

**验收**：列表中出现 `cpython-3.12.x-windows-x86_64-none`。

> **不要用系统自带的 Python 安装包另装一套**，统一由 uv 管理，避免 PATH 冲突。

### S1-4（可选）安装 7-Zip 与常用工具

```powershell
# 仅在你需要解压/查看压缩包时安装
```
非必需，可跳过。

### S1-5（可选）VS Code Remote-SSH

若你希望在服务器上直接改代码：

```powershell
Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
Set-Service sshd -StartupType Automatic
Start-Service sshd
New-NetFirewallRule -DisplayName "SSH-22" -Direction Inbound -Protocol TCP -LocalPort 22 -Action Allow
```

然后本机 VS Code 安装 **Remote - SSH**，连接 `用户@152.136.11.140`。

**取舍**：VS Code Server 常驻约 200~300 MB。若你的定位只是"干净环境验证"，建议**不装**，用 RDP + 命令行即可。

**S1 完成标志**：`git --version`、`uv --version`、`uv python list` 三条命令全部正常。

---

## S2 项目落地并跑通质量闸门（约 15 分钟，**核心目标**）

### S2-1 取得代码

若 Gitee 仓库已建好：

```powershell
cd C:\
mkdir work; cd C:\work
git clone <你的 Gitee 仓库地址> nexus
cd nexus
```

若仓库还没建（当前状态）：

```powershell
# 把你的本地仓库打成一个 zip 上传，或用 WinSCP / RDP 拖拽
# 解压到 C:\work\nexus 即可
```

### S2-2 安装依赖

```powershell
cd C:\work\nexus
uv sync
```

**验收**：显示 `Installed N packages`，且 `.venv` 目录出现。

### S2-3 生成契约类型

```powershell
uv run python scripts/gen_contracts.py
uv run python scripts/gen_contracts.py --check
```

**验收**：第二次 `--check` 输出 `OK` 且退出码 0。

### S2-4 跑完整质量闸门（**这一步就是"干净环境验证"的价值**）

```powershell
uv run ruff format --check
uv run ruff check
uv run lint-imports
uv run mypy
uv run pytest tests/unit tests/contract -q
```

**验收（必须全部满足）**：

```text
[ ] ruff format --check   退出码 0
[ ] ruff check            退出码 0
[ ] lint-imports          输出 "Contracts: 8 kept, 0 broken."
[ ] mypy                  "Success: no issues found"
[ ] pytest                全部通过（当前 14 个）
```

> 若出现本地没有的报错，**优先怀疑编码与时区**（S0-1 / S0-5），其次怀疑 CRLF（`.gitattributes` 已处理，检查 clone 时是否被中间工具改过）。

### S2-5 记录一次基线

```powershell
Get-CimInstance Win32_OperatingSystem |
  Select-Object @{n='FreeMB';e={[math]::Round($_.FreePhysicalMemory/1024,0)}},
                @{n='TotalMB';e={[math]::Round($_.TotalVisibleMemorySize/1024,0)}}
```

**验收**：空闲内存 ≥ 800 MB。把它记到「进度回填表」里，作为后续判断"是否还能装东西"的依据。

**S2 完成标志**：五条闸门全绿，且空闲内存 ≥ 800 MB。

---

## S3 公网入口（**暂缓**，需要域名时再执行）

> 当前无域名，本节只登记方案，不执行。

```text
方案 A（推荐，无需公网入站）  cloudflared tunnel
方案 B（自控，需要域名）      frp server + Caddy 自动证书
```

预期用途：
1. 未来官方渠道（企业微信 / 微信客服 / 公众号）回调地址；
2. 远程访问本地 Web Console；
3. 本地 PG 逻辑备份的异地落点。

**注意**：3 Mbps 带宽下，仅适合接口回调与单人 Console，不要用于传输图片/语音大文件。

---

## S4 备份与磁盘看护

### S4-1 快照策略

腾讯云控制台 → 轻量应用服务器 → 快照 → 设置自动快照：**每周 1 次，保留 2 份**。

**验收**：控制台能看到一条已创建的自动快照策略。

### S4-2 系统盘清理（当可用空间 < 12 GB 时执行）

```powershell
# 1) 清理组件存储（释放 2~5 GB，执行后不可回滚旧更新）
DISM /Online /Cleanup-Image /StartComponentCleanup /ResetBase

# 2) 清理临时文件
Remove-Item "$env:TEMP\*" -Recurse -Force -ErrorAction SilentlyContinue
Remove-Item "C:\Windows\Temp\*" -Recurse -Force -ErrorAction SilentlyContinue

# 3) 查看可用空间
Get-PSDrive C | Select-Object @{n='FreeGB';e={[math]::Round($_.Free/1GB,1)}}
```

### S4-3 代码备份（异步）

```powershell
# 最简单的异地备份：打包当前可用状态
Compress-Archive -Path C:\work\nexus\src, C:\work\nexus\contracts, C:\work\nexus\docs `
                 -DestinationPath "C:\backup\nexus-$(Get-Date -Format yyyyMMdd).zip" -Force
```

**验收**：`Get-ChildItem C:\backup` 能看到压缩包。

---

## S5 日常运维速查

| 场景 | 命令 |
|---|---|
| 内存/进程占用 | `Get-Process | Sort-Object WS -Desc | Select-Object -First 10 Name, @{n='MB';e={[math]::Round($_.WS/1MB)}}` |
| 磁盘 | `Get-PSDrive C \| Select-Object @{n='FreeGB';e={[math]::Round($_.Free/1GB,1)}}` |
| 跑一次全闸门 | `uv run ruff check; uv run mypy; uv run lint-imports; uv run pytest tests/unit tests/contract -q` |
| 更新代码 | `git pull; uv sync` |
| 时间 | `w32tm /query /status` |

---

## 6. 已知坑位（本地已验证过，服务器上提前规避）

| 坑 | 现象 | 规避 |
|---|---|---|
| GBK 编码 | `'gbk' codec can't decode byte 0xa1` | S0-5 设置 `PYTHONUTF8=1`；`.importlinter` 保持纯 ASCII |
| 长路径 | `filename too long` | `git config --system core.longpaths true` |
| CRLF | CI 里 bash 报 `syntax error near unexpected token '$'\r'` | 仓库内 `.gitattributes` 已统一 LF；clone 后不要再让编辑器转换 |
| 时区 | 日志时间对不上、缓存/幂等窗口异常 | S0-1 设为 `China Standard Time` |
| 内存 OOM | 装完 PG 后系统卡死 | 本机不装数据库（见第 0 节） |
| RDP 断连 | 会话断开会话后程序行为异常 | 本机不跑桌面依赖程序，无影响 |

---

## 7. 进度回填表（做到哪填到哪，把这张表发我即可）

| 步骤 | 状态 | 备注 / 报错 |
|---|---|---|
| S0-1 时区 | ☐ | |
| S0-2 关休眠 | ☐ | |
| S0-3 Windows Update | ☐ | 更新时间约 ___ 分钟 |
| S0-4 页面文件 | ☐ | |
| S0-5 UTF-8 / 长路径 | ☐ | |
| S0-6 RDP 改端口 | ☐ | 新端口 = ______ |
| S0-7 RDP 显示优化 | ☐ | |
| S1-1 Git | ☐ | |
| S1-2 uv | ☐ | 版本 = ______ |
| S1-3 Python 3.12 | ☐ | |
| S1-5 VS Code Remote（可选） | ☐ | 装 / 不装 |
| S2-1 取得代码 | ☐ | clone / 上传解压 |
| S2-2 uv sync | ☐ | |
| S2-3 契约生成 | ☐ | |
| S2-4 五条闸门 | ☐ | 全绿 / 第几条报错：______ |
| S2-5 内存基线 | ☐ | 空闲 ______ MB |
| S4-1 自动快照 | ☐ | |

---

## 8. 我需要你回传的三条信息

1. **S2-4 的闸门结果**（哪一条红了、完整报错）；
2. **S2-5 的空闲内存**（决定后续还能不能加组件）；
3. **系统盘剩余空间**（`Get-PSDrive C` 的 FreeGB）。

有这三条，我就能判断这台机器还能承担什么角色，以及是否需要调整 DR-003 的部署划分。

</details>
