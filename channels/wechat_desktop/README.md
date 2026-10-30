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
| 出站消费（Redis → sender） | ✅ |
| 启动自检 `preflight` | ✅ |
| **UIA 真实发送** | ✅ **已实测**（2026-10-31，文件传输助手，2.6s，落库确认通过） |
| 媒体下载（图片/语音） | ⬜ P3-R2 |

### 真实微信测试前的检查清单

> 前提认知：微信风控看的是**动作的时间分布**，不是"点了哪里"。
> `vendor/wechatauto/rhythm.py` 记录了 2026-09-21 一次真实风控（被要求重新登录），
> 此后所有驱动真实界面的操作都必须按真人节奏走。

**第一次发送只能发给「文件传输助手」**（自己发给自己）。确认整条链路无误后，
再考虑白名单里的群。理由：出错时伤害最小且可自查。

#### 开跑前

```powershell
# 1. 自检必须全 OK（含微信主窗口与 UIA）
uv run python -m nexus_channel_wechat.preflight

# 2. 确认节奏档位是 calm（写动作间隔 6~14s，5 分钟内最多 3 次）
#    环境变量 NEXUS_CHANNEL_RHYTHM，默认已是 calm
```

> ⚠️ **不要再靠"最大化窗口"去救 UIA。** 这是曾经踩过的一个错误归因：
> 微信 4.x 是 Qt 5.15 应用，`QAccessible` 在响应 `WM_GETOBJECT` 前先看
> `Weixin.dll` 里一个运行时 active byte。**冷启动时它是 0，整棵 mmui 子树
> 根本不物化**，UIA 只能看到 `Qt51514QWindowIcon` + `MMUIRenderSubWindowHW` 空壳。
>
> 实测对照（同一进程，只改窗口大小）：
>
> | 窗口 | 逻辑尺寸 | UIA 树节点 | EditControl |
> |---|---|---|---|
> | 非最大化 | 894×647 | 2 | 0 |
> | 最大化 | 2574×1414 | 2 | 0 |
>
> **完全一样。** 决定树是否物化的是 vendor 的 `accessibility.py` 热写那个 byte
> （写完回读校验，树里出现 `mmui::` 节点才算成功），与窗口尺寸无关。
> 激活后 `current_chat()` / `search_box_rect()` 都能正常读到。
>
> `UiaSender.start()` 会在启动时完成这次预热（首次扫 198 MB 的 `Weixin.dll`
> 约 8 秒，之后按「版本+大小+mtime」缓存，命中即零扫描）。**不要在发送路径里
> 等它**，否则第一条消息会撞上「字节刚写、树还没物化」而被目标会话校验拒绝。

#### 必须开启的护栏

| 护栏 | 配置 | 作用 |
|---|---|---|
| 拟人节奏 | `NEXUS_CHANNEL_RHYTHM=calm` | 动作间隔抖动 + 突发上限 + 跨进程节流 |
| 数据库回读确认 | `NEXUS_CHANNEL_SEND_VERIFY=true` | 发了没落地能发现 |
| 目标会话硬校验 | `NEXUS_CHANNEL_VERIFY_TARGET_CHAT=true` | 会话切错就放弃发送 |
| 前台体检 | `NEXUS_CHANNEL_SKIP_WHEN_FULLSCREEN=true` | 全屏时不抢焦点 |
| 白名单 | `NEXUS_CHANNEL_WHITELIST=<chat_id>` | 只对指定会话说话 |

> **白名单填的是会话 `chat_id`，不是发送者 wxid。** 私聊的 `chat_id` 就是对方 wxid
> （`wxid_xxx`），群聊是 `xxx@chatroom`。填错不会报错，只是什么都采集不到——
> 这是排查「通道启动了却没动静」的第一个检查点。

#### 有封号风险的操作前，先让微信关掉

用户的主力微信可能是常开的。下列操作执行前必须**先确认微信已关闭**，而不是边开着边试：

- 批量发送 / 连发多条
- 遍历大量会话、批量读取历史消息
- 修改窗口状态（最大化 / 最小化 / 置顶）——`vendor` 的 `ensure_visible()` 会最小化其他所有窗口
- 反复重试发送（UIA 是往当前窗口打字，重试可能让用户收到两条同样消息）
- 把 `rhythm` 调到 `fast` / `off`

#### 平台侧配套

- `AutonomyBudget.cooldown_seconds` 默认 20s（原 8s 已被评为过激）；
- 群聊主动发言受 `group_interest_threshold` 限制，测试期建议保持 0.6 以上；
- 不重试语义：`SendResult.retryable=False` 时 consumer 会 ACK 掉而非重试，
  避免"已发出但未确认"演变成重复消息。

#### 观察指标（出现任一项立即停）

1. 手机端出现"登录环境异常"或要求重新扫码登录；
2. 消息发送后 5 秒内对方未收到（真人可确认）；
3. 连续两条消息发送间隔 < 6 秒；
4. `chat_actions` 里同一会话 5 分钟内出现 3 次以上 `reply`；
5. 电脑端微信出现"操作过于频繁"提示。

#### 出问题时的止损

1. 立即 `Ctrl+C` 停通道进程；
2. 确认是否已发出（看手机端），再决定是否补发；
3. 把 `NEXUS_CHANNEL_RHYTHM` 调到更保守（calm 已是最保守的可用档，
   `off` 只是关闭节流，**不是更安全**）；
4. 停用 uia 后端，回到 `dry` 继续开发平台侧。

## 启动自检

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

## `wechatauto` 怎么管

`wechatauto` 是对微信客户端的逆向实现（Apache-2.0），与微信版本强绑定。

**本仓库自带一份副本**：`vendor/wechatauto/`（约 878 KB 纯 Python 源码）。
默认就用它，**不需要配置任何路径**，与 fishDev 等外部项目没有运行时依赖。

| 能力 | 说明 |
|---|---|
| 默认路径 | `<包目录>/vendor`（由 `source.resolve_vendor_path` 决定） |
| 覆盖方式 | `NEXUS_CHANNEL_WECHATAUTO_PATH` 仅在临时对比别的副本时才需要 |
| 版本 | `1.2.7.0+fishbot`，来源与裁剪说明见 `vendor/wechatauto/THIRD_PARTY.md` |
| 许可 | Apache-2.0，许可证副本已随目录提供 |
| 维护方式 | **由本仓库维护**，升级时手工对比上游并记录差异 |

> 此前通过 `NEXUS_CHANNEL_WECHATAUTO_PATH` 指向 fishDev 的工作目录，属于活耦合：
> 对方改一行我们静默受影响，对方移目录我们直接启动失败。现已解耦。
>
> `vendor/` 已从 ruff 与 mypy 中排除——那是第三方代码，不按本仓库规范检查，
> 也不得顺手"修"它。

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
