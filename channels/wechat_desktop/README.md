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
| 原始群@名单（含zstd元数据）→ 全部目标映射 | ✅；不再只上报@自己，同名昵称以原始名单为准 |
| dry 发送（只记录不操作界面） | ✅ |
| HTTP 投递到平台 `/internal/events` | ✅ |
| 出站消费（Redis → sender） | ✅ |
| 启动自检 `preflight` | ✅ |
| **UIA 真实发送** | ✅ **已实测**（2026-10-31，文件传输助手，2.6s，落库确认通过） |
| 静态图片只读获取＋视觉理解＋文字接话 | ✅ P3-R2 图片子项，默认关闭，未微信实机验收 |
| 动图／微信原生表情／语音／真实发图 | ⬜ P3-R2 后续范围 |

### 发送失败语义

确定未尝试发送（例如发送前水位不可用）不 ACK，按 15 秒起退避，最多等待五分钟；
已尝试发送但数据库未确认、回车异常等不确定结果 ERROR 并 ACK，不能自动补发。
熔断及实际发送速率上限仍优先丢弃。已送达的分条靠逐段幂等键避免重发；
到期放弃必须 WARNING 并记录实际失败原因。

解密读取采用每读取器独立的不可变版本快照，不覆盖 Windows 活跃 SQLite 读句柄；
最后一个读者关闭后回收旧版本，密钥缓存位置不变。
设计和事故记录见[W1–W4 发送约束](../../docs/20-会话能力/全渠道智能会话Agent平台_微信聊天功能开发清单_W1-W4.md)。
本轮通道208项离线测试通过，不代表已做补丁后的真微信发送验收。

媒体阶段0新增独立诊断模块 `nexus_channel_wechat.media_probe`，不接入启动、不自动取钥。
它只为另行授权的指定PID只读验证准备；配置账号核对之前不读取seed，不读取数据库主密钥，
不支持全内存回退或密钥落盘。累计36项合成／模拟API回归后，全通道249项离线通过。
另行授权实机验证已打通2普通图片＋2表情缓存的解密与像素读取；
普通图片也可能解出wxgf，不能直接交Pillow。这是此前的探针验证记录；
后续A1/A2离线接线见下节，原生收藏发送仍未实现。此前实测没有保存密钥或明文图片，
完整边界见[图片方案§11.7](../../docs/20-会话能力/全渠道智能会话Agent平台_图片理解与文字接话_P3-R2.md#117-单独授权实机验证媒体像素读取首次打通)。

11-02群聊控制修复后通道基线为213项离线通过；本轮只修改原始@元数据读取与映射，
不修改发送驱动或节奏，未操作微信。元数据解压／解析上限64KiB，
损坏或超限记录不含原文的WARNING；没有可用名单时保留既有自身昵称检测。

### 静态图片理解（P3-R2）

平台与通道共用 `NEXUS_VISION_ENABLED`，默认false。开启后只读取新消息对应的本机图片，
必须保留精确shard。按该消息的媒体标识、会话和北京时间月份定位非缩略图副本，
只读取当前用户DPAPI文件中的派生密钥；不再调用vendor下载器、密钥缓存回退或首帧转换。
解密及PNG规范化经内存管道，不落明文图片；缺失文件先做3次/0.5秒快速检查，仍未落盘时由
ChannelAgent按私聊进入非阻塞延期队列，最多等待15秒、每轮重试，并保持同一会话消息顺序；
其它会话仍可处理。超时或队列溢出会显式投递`image_not_available_locally`回退，不静默丢消息。
队列只在进程内；重启恢复依赖`STARTUP_BACKLOG_SECONDS`回看窗，临时验收可设0但不要在待处理时重启。
不会操作UI下载原图、遍历历史或自动扫描图片密钥。图片经Bearer鉴权和准入校验上传平台，
规范化后临时存Redis；事件只带结构化ImagePart，不包含本机路径或图片字节。
读取／上传失败保留消息并映射明确的系统提示；微信原生表情明确反馈暂不支持。
开关启用意味着授权范围图片可能传给模型服务，开发阶段没有修改真实配置或启动服务。
完整设计与验收见[图片理解 P3-R2](../../docs/20-会话能力/全渠道智能会话Agent平台_图片理解与文字接话_P3-R2.md)。

#### A1/A2密钥与解码器

- `NEXUS_CHANNEL_MEDIA_KEY_FILE` 指向本机加密文件的绝对路径，不是密钥内容。
  DPAPI绑定当前Windows用户，并额外绑定微信账号、通道实例、实际客户端版本与进程会话。
  文件以仅当前用户ACL原子替换；每次加载确认权限，不保存seed或数据库主密钥。
  DPAPI不防同用户恶意程序。
- 平台／通道重启可以复用同一微信进程的文件；**微信客户端重启即拒绝旧文件**，
  默认需在新微信进程登录后重新初始化。
- 自动刷新默认关闭。仅在维护者明确授权后设置`NEXUS_CHANNEL_MEDIA_KEY_AUTO_REFRESH=true`，
  并将`NEXUS_CHANNEL_MEDIA_KEY_SAMPLE_FILE`指向一个固定、获准的本地V2 `.dat` 样本。
  此后每次**微信通道**启动会以当前WeChat主进程重新派生密钥、用该样本本地解密校验并DPAPI原子替换；
  平台进程不读取微信内存。不会扫描消息、访问CDN、上传样本或交给模型。微信不存在、版本不支持、
  样本缺失／失效或探针歧义时初始化失败并拒绝启动通道；不会沿用旧会话密钥伪装就绪。
- 通道启动只检查已授权文件与解码器。缺失、损坏、错账号／实例／版本／会话均WARNING，
  手动模式下普通文字仍可处理，图片收到明确失败说明。自动刷新模式下初始化失败则拒绝启动，
  成功后再创建媒体读取器。
- 开启视觉时，图片外发还必须同时通过 `NEXUS_CHANNEL_WHITELIST` 会话门禁；
  一次性验收可设置 `NEXUS_CHANNEL_TEST_CHAT_ID` 让消息源只采一个私聊。
  测试chat必须也在图片外发白名单内，否则启动不读图，Mapper fail-closed。
  测试变量默认空，完成后应移除；不要依赖动态访问策略扩大图片外发范围。
- `NEXUS_VISION_ENABLED=false` 时通道启动明确告警 `media.readiness status=disabled`；
  收到普通图片会写入 `media.image_unavailable` 状态，明确标记“只有图片标记、没有图像内容”，
  不再让模型只看到 `[图片]` 却像是能理解。微信原生表情无论该开关状态都明确标记不支持。
- 上传HTTP拒绝会记录不含图片／响应正文的HTTP状态码；`/health` 的 `vision` 子对象显示
  平台侧开关、模型／媒体存储就绪和是否允许图像传给模型。它不代表本机通道密钥已经就绪；
  通道侧以启动日志 `media.readiness` 为准。
- `imageio-ffmpeg==0.6.0` 已锁定；本机Windows包内FFmpeg实测为7.1 essentials。
  解码通过独立进程、仅pipe协议，8MiB输入／输出、2000万像素、4096长边；
  HEVC转换限8秒，外层解码限12秒；FFmpeg线程与单次分配受限。
  完整读取单帧才接入，多帧明确拒绝，不取首帧冒充静态；PNG输出去元数据。
  超限／超时杀掉本次解码进程及其子进程。并非完整OS安全沙箱。
- 包装器BSD-2-Clause不等于二进制也是BSD；本机FFmpeg是GPL构建，
  分发注意事项见[第三方说明](vendor/wechatauto/THIRD_PARTY.md)。

**手动初始化命令每次执行都需另行授权。** 自动刷新也必须先明确启用并配置固定样本；
默认不会在启动时读取微信进程内存。本轮受控初始化实测见本节末。
平台与通道保持停止，操作者手动登录微信、确认主进程PID与一张获准本地V2样本后，
从本通道目录执行（占位符必须替换；命令不会请求CDN或发送微信消息）：

```powershell
uv run python -m nexus_channel_wechat.media_setup --pid <主进程PID> --account <当前wxid> --instance <通道实例> --sample <获准样本绝对路径> --output <加密文件绝对路径> --authorize-runtime-read-and-save
```

受控初始化仅准入4.1.15.56与4.2.0.13。4.2.0.13已通过有界账号/布局探针、1个真实V2样本校验，
并在当前进程会话完成DPAPI写入及`LocalImageReader`本地规范化；这不等于平台/视觉模型E2E已验收。
版本读取来自进程可执行文件，不接受手填版本冒充验证。
外层30秒超时；最多接受两条显式V2样本，账号核验、关闭读取句柄，并在样本完整规范化
或被解码器明确识别为动画后才写DPAPI文件；不取首帧冒充静态。
失败保留旧文件且只输出机器码。随后单独授权的一次真实DPAPI初始化及2/2本地静态图复验已通过，
包含元数据伪起始码的VPS定位修复；全通道290项通过。
真实环境仅配置DPAPI加密文件路径、视觉开关仍关闭；服务未启动；
本次新会话2/2本地图像规范化通过，视觉模型外发仍需另行授权；
原生type47输入／多帧语义／收藏发送不在A1/A2交付范围。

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

**2026-11-01 搜索框误输入修复**：会话名正确不代表键盘焦点正确。真实通道固定使用
`send_msg(..., uia_only=True)`，禁用坐标/OCR 输入兜底及内部发送重试。聊天输入框必须有
已知 `chat_input_field` 锚点、可见且尺寸有效；粘贴前及回车前都必须拥有真实键盘焦点，
内容必须通过 Value / Legacy / TextPattern 回读并严格匹配。读不到内容不再当作校验成功。
发送前数据库水位不可用时拒绝开始 UI 输入，不拿旧消息充当本次成功；焦点/内容安全中止
返回不可重试结果，日志明确提示人工确认，不自动补发。打字等待之后再次校验目标会话。
这次只做 fake 控件回归，未真实微信发送验证；不改变节奏、打字速度或窗口几何。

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
| `NEXUS_CHANNEL_SEND_BACKEND` | `dry` | `dry` / `uia`（UIA 真实发送） |
| `NEXUS_CHANNEL_SOURCE` | `wechat` | `wechat` / `fixture` |
| `NEXUS_CHANNEL_SINK` | `http` | `http` / `stdout` |
| `NEXUS_CHANNEL_WECHATAUTO_PATH` | 空 | wechatauto 所在目录 |
| `NEXUS_CHANNEL_SELF_WXID` | 空 | 机器人自身 wxid，用于识别 @ |
| `NEXUS_CHANNEL_WHITELIST` | 空 | 逗号分隔的会话 ID，留空表示全部 |
| `NEXUS_INTERNAL_API_TOKEN` | 空 | 与平台共享；设置创造者后必填，用于认证内部事件与策略请求 |
| `NEXUS_OWNER_CHANNEL_USER_ID` | 空 | 创造者 wxid；初始化策略和策略缓存过期时允许其私聊 |
| `NEXUS_CHANNEL_ACCESS_POLICY_REFRESH_SECONDS` | `30` | 动态准入策略刷新间隔 |
| `NEXUS_CHANNEL_ACCESS_POLICY_MAX_STALE_SECONDS` | `300` | 最大沿用旧策略时间，过期后除创造者私聊外 fail-closed |
| `NEXUS_CHANNEL_POLL_INTERVAL_SECONDS` | `2.0` | 轮询间隔 |
| `NEXUS_CHANNEL_STARTUP_BACKLOG_SECONDS` | `120` | 启动时回看多久，避免补回历史消息 |
| `NEXUS_CHANNEL_TIMEZONE` | `Asia/Shanghai` | 事件时间戳所用时区 |

配置了创造者与共享 token 后，通道会在 `127.0.0.1:8001` 启动联系人精确查询端点，
仅按管理命令提供的昵称/微信号做等值查询；不做模糊搜索或全量通讯录同步。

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
