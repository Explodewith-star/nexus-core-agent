# nexus-channel-wechat

微信桌面通道适配器（独立进程）。

> 定位见 `docs/全渠道智能会话Agent平台_技术栈决策记录.md` 的 **DR-006**：
> 这是一个**高风险边缘适配器**，只做协议转换，不承载任何业务逻辑；
> 它崩溃、微信升级、账号被封，都不应影响平台核心。

## 当前能力

| 能力 | 状态 |
|---|---|
| 只读微信本地库（增量游标） | ✅ |
| RawMessage → CanonicalEvent 映射 | ✅ |
| dry 发送（只记录不操作界面） | ✅ |
| HTTP 投递到平台 `/internal/events` | ✅ |
| UIA 真实发送 | ⬜ P3-2 |
| 媒体下载（图片/语音） | ⬜ P3-3 |
| **启动自检（`preflight`）** | ✅ 只读检查版本 / 密钥 / 采集通路 / 窗口 / UIA |

### 启动自检

```powershell
python -m nexus_channel_wechat.preflight
```

只读，不发送。检查项：vendor 导入、数据目录、数据库连接（密钥提取）、
自身账号、**会话与消息能否真读出来**、微信主窗口、UIA 引擎。

- 有阻断项时退出码为 1；
- `SEND_BACKEND=uia` 时启动会自动跑一次，**有阻断项直接拒启**（DR-006 第 4 条）；
- `NEXUS_CHANNEL_PREFLIGHT=1` 可让 dry 模式也跑（只告警不阻断）。

`wxid` 不需要手填——自检的「读取自身账号」会打印出来，填进
`NEXUS_CHANNEL_SELF_WXID` 即可（或用 `db.get_self_info()` 自动获取）。

## 为什么 `wechatauto` 不在本仓库

`wechatauto` 是对微信客户端的逆向实现（Apache-2.0），体量大且与微信版本强绑定。
放进主仓库会污染平台代码、拉长构建、放大供应链风险。

因此通过 `NEXUS_CHANNEL_WECHATAUTO_PATH` 指向本地副本；缺失时**直接报错**，
不做静默降级。

```powershell
# 指向包含 wechatauto 包的目录（其下应有 wechatauto\__init__.py）
$env:NEXUS_CHANNEL_WECHATAUTO_PATH = "C:\App\Development\AiAgent\fishDev\fishbot\vendor"
```

## 试运行（不需要微信）

```powershell
cd channels\wechat_desktop
uv sync

# fixture 模式 + 标准输出，完全不碰微信
$env:NEXUS_CHANNEL_SOURCE = "fixture"
$env:NEXUS_CHANNEL_FIXTURE_PATH = "tests\fixtures\messages.sample.json"
$env:NEXUS_CHANNEL_SINK = "stdout"
uv run python -m nexus_channel_wechat
```

## 对接平台

```powershell
$env:NEXUS_CHANNEL_SOURCE   = "wechat"
$env:NEXUS_CHANNEL_SINK     = "http"
$env:NEXUS_CHANNEL_PLATFORM_URL = "http://127.0.0.1:8000"
$env:NEXUS_CHANNEL_SEND_BACKEND = "dry"      # 保持 dry，直到 P3-2
$env:NEXUS_CHANNEL_SELF_WXID = "wxid_你的机器人"
uv run python -m nexus_channel_wechat
```

## 环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `NEXUS_CHANNEL_PLATFORM_URL` | `http://127.0.0.1:8000` | 平台地址 |
| `NEXUS_CHANNEL_TENANT_ID` | `t1` | 租户 |
| `NEXUS_CHANNEL_WORKSPACE_ID` | `w1` | 工作区，留空则不下发 |
| `NEXUS_CHANNEL_INSTANCE_ID` | `wx-1` | 渠道实例，参与幂等键 |
| `NEXUS_CHANNEL_SEND_BACKEND` | `dry` | `dry` / `uia`（未实现） |
| `NEXUS_CHANNEL_SOURCE` | `wechat` | `wechat` / `fixture` |
| `NEXUS_CHANNEL_SINK` | `http` | `http` / `stdout` |
| `NEXUS_CHANNEL_WECHATAUTO_PATH` | 空 | wechatauto 所在目录 |
| `NEXUS_CHANNEL_SELF_WXID` | 空 | 机器人自身 wxid，用于识别 @ |
| `NEXUS_CHANNEL_WHITELIST` | 空 | 逗号分隔的会话 ID，留空表示全部 |
| `NEXUS_CHANNEL_POLL_INTERVAL_SECONDS` | `2.0` | 轮询间隔 |
| `NEXUS_CHANNEL_STARTUP_BACKLOG_SECONDS` | `120` | 启动时回看多久，避免补回历史消息 |
| `NEXUS_CHANNEL_TIMEZONE` | `Asia/Shanghai` | 事件时间戳所用时区 |

## 幂等约定

`event_id` 与 `idempotency_key` 同为：

```
{channel_instance_id}:{chat_id}:{local_id}
```

因此同一条微信消息无论上报多少次，平台侧都只入库一次——**通道不需要自己做去重**。

## 已知限制

- 只读依赖微信客户端已登录；密钥从进程内存提取，微信升级后可能失效；
- 未处理 `appmsg`（引用/拍一拍）的精细解析，暂以文本占位；
- 单实例仅支持一个微信账号（多开需多个实例，`channel_instance_id` 必须不同）。
