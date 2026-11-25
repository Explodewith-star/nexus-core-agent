# 全渠道智能会话 Agent 平台：开发进度追踪

> 文档性质：唯一进度事实来源（Single Source of Truth for progress）  
> 更新规则：每完成一项或新增欠账，必须更新本文件；不依赖对话记忆追溯  
> 文档地图：[docs/README.md](README.md)——找其它文档先看那一页  
> 最后更新：2026-11-23
> **语音出站（2026-11-23，代码就绪、真机未发）**：决策在平台（`domain/voice_policy.py` → `ext.voice`），合成/回环/长按/回采在通道（`wav.py`/`audio_win.py`/`tts.py`/`voice_out.py`）。本机已验：真实 TTS 3.36s；回环两次对比确认「线缆通、系统默认麦克风不是 CABLE Output」。**未按过按钮、未发出任何语音**，验收需人把默认录音设备设为 `CABLE Output` 并值守 `probe_voice_out.py send --yes`；文件传输助手没有语音按钮，真实验收选普通私聊。详见 [P3-R2 §49](20-会话能力/全渠道智能会话Agent平台_图片识别与原生收藏表情实施方案_P3-R2.md#49-语音出站实现记录2026-11-23代码就绪真机未发)。
> **语音出站预研（2026-11-19）**：公开实现与本机能力核查确认了“语音入站”与“语音出站”是两条链路；现有 Hook 只支持把 SILK 当文件转发，不能生成原生语音气泡。可行原型是 TTS/WAV → VB-CABLE → 微信原生录音 UI → 原生语音消息：本机已验证 SILK 解码样本、`CABLE Input`→`CABLE Output` 约 1.5 秒完整回环，以及微信 UIA 当前会话“文件传输助手”/“发语音”控件。**未播放测试音、未发送微信消息、未改生产代码或配置**；真实验证在发送前被窗口可见性预检中止。该路线会改变系统默认麦克风、占用前台并依赖右 Alt，暂不适合自动回复主链路；试验驱动已卸载，仍需重启 Windows 清除驻留驱动模块。下一轮只做人工值守的单条原型，先补“窗口可见、目标会话、音频时长、录音态、发送后回采”五道闸。
> **W6-R2 基线（2026-11-05）**：A逻辑调用账本保留，DeepSeek／SiliconFlow逐次attempt span与nullable `llm_calls.attempt_count`接通；Embedding cache-miss记录供应商token，Rerank记录候选与attempt数；未核实价目／usage保持unknown。B修复锁等待后的重复领取及水位竞态；C来源失效事务取消未发布回复及开放承诺，msg/fact/episode/commitment/偏好/反思与已确认助手回采有持久来源关联，失效回采从历史／向量／证据过滤，模糊回采不猜源；无关联遗留回采在保护模式下排除。D已实现回采确认后的限时Agent问句义务，代码默认关闭。本人纠正仍限唯一精确引用；UI发送竞态、群聊转述、遗忘恢复／物理删除、拍自然度及E–F仍未闭环。按用户要求**切片增量验收**：unit+contract **1427 passed**、15条分层契约、mypy **256文件**；四组隔离PostgreSQL **83 passed**，另既有遗忘／召回 **17 passed**；WeChat consumer/preflight既有验证 **34 passed**。总进度约**62%**。三条有效新增迁移在临时PostgreSQL升级／回退／再升级及漂移检查通过，末尾有一条自动生成的无schema操作revision。标准gate仍会被并行P3-R2的`agent.py:76`格式差异阻断，本轮未改该文件。详情见[W6-R2续作计划与进度](20-会话能力/全渠道智能会话Agent平台_W6-R2_续作计划与进度.md)。
> **W6-R2 当前状态（2026-11-06）**：A逻辑调用账本保留，DeepSeek／SiliconFlow逐次attempt span与nullable `llm_calls.attempt_count`接通；Embedding cache-miss记录供应商token，Rerank记录候选与attempt数；未核实价目／usage保持unknown。B修复锁等待后的重复领取及水位竞态；C来源失效事务取消未发布回复及开放承诺，msg/fact/episode/commitment/偏好/反思与已确认助手回采有持久来源关联，失效回采从历史／向量／证据过滤，模糊回采不猜源；无关联遗留回采在保护模式下排除。D已实现回采确认后的限时Agent问句义务，代码默认关闭；本机测试配置已开启。本人纠正仍限唯一精确引用；UI发送竞态、群聊转述、遗忘恢复／物理删除、拍自然度及E–F仍未闭环。按用户要求**切片增量验收**：unit+contract **1427 passed**、15条分层契约、mypy **256文件**；四组隔离PostgreSQL **83 passed**，另既有遗忘／召回 **17 passed**；WeChat consumer/preflight既有验证 **34 passed**。总进度约**62%**。迁移head=`5e21a18b5ab8`；测试配置数据库已加法升级至该head，未清理数据。2026-11-07 08:00–19:00测试配置已准备：本机已实现开关开启、未设置`TEST_CHAT_ID`额外限制，测试沿用现有通道准入／白名单策略；startup backlog恢复正常值120秒、UIA打字速度4.0 cps；静态白名单当前5个会话。00:44只读检查发现平台与通道进程正在运行，`.env`变更需下次启动加载；仓库无Windows开机自启动，用户重启后需手动运行`start-nexus.bat`，真实行为仍未验收，quiet hours未改且须人工停止。标准gate仍会被并行P3-R2的`agent.py:76`格式差异阻断，本轮未改该文件。详情见[W6-R2续作计划与进度](20-会话能力/全渠道智能会话Agent平台_W6-R2_续作计划与进度.md)。
> **本轮暂停（2026-11-05）**：按用户要求将剩余W6-R2工作留待明日继续；未启动平台／微信或进行真人验收。最终`gate.py`在ruff format阶段因新增自动生成的迁移脚本格式及并行P3-R2的`agent.py:76`未格式化而停止；不手改Alembic生成文件或并行文件。该项及文档链接166条均已单独核对。
> **W6-R2 A首批历史基线**：精确`reply_to.message_id`／合并批尾追踪、歧义显式返回、未记录金额保留null；本地结构化span接入接收／聊天阶段及七类LLM用途，分开生成与核验时间／费用、未知价格不报伪零；纯传输占位符不进情节分类／事实抽取／向量索引。该批当时标准gate六步全过：**1219 passed、15契约、mypy232文件**，新增47回归，151文档链接无失效；这是前置代码状态，不代表本轮新增代码通过。实施证据见[方案§19](20-会话能力/全渠道智能会话Agent平台_聊天可靠性与主动社交实施方案_W6-R2.md#19-a首批实施记录2026-11-03)。
> **P3-R2 最新增量（2026-11-05 23:32）**：fishTest `:797`为原生@提示，`:798`–`:800`三张相册普通图片（`local_type=3`）均成功读取并上传成ImagePart。`:798`、`:799`分别触发视觉回复，成本530／536 micro-USD，response.ready由dry sender处理，未真实发送；`:800`读取成功但命中`continuation_limit`，未生成回复、成本0。图间隔20秒／19秒，超过6秒静默窗，因此验证的是有界连续接话，不是W5同批聚合。`:794`–`:796`失败仍见下段历史记录。通道限fishTest、startup backlog=0、视觉就绪、dry出站。A3动图解码仍未实际验收；B1收藏目录、B2 UIA稳定身份准入、B3 typed sticker出站仍未完成。
> **P3-R2 临时真实群图测试准备（2026-11-05 23:58）**：用户选择已批准私聊+fishTest，UIA真实回复，群聊最多3个有回复决策的轮次；确认微信已退出后，本机`.env`已设视觉开启、白名单两会话、移除单聊`TEST_CHAT_ID`、发送backend=`uia`。用户要求暂时关闭静默，设置`quiet_hours_start=end=0`；领域函数验证全天不命中。fishTest当前已有5个近1小时／24小时`kind='reply'`决策（dry决策也计入），临时群配额设8/小时、8/日，故该滚动日最多再通过3个群回复决策；多段响应物理消息仍由原通道速率护栏限制。配置实读确认通过；`tests/unit/test_send_quota.py` 27 passed、文档链接166项0失效。端口8000/8001未监听、微信仍退出，未启动或真实发送。测试后须用户通知，恢复quiet 23–8、群配额150/500，并决定是否保留fishTest。W5 synthetic评估仍为覆盖17/19、`0.8947 / 0.2857 / 1.1429`；b02新漏`memory_metrics`、b05漏`verify_space`。
> **P3-R2 2026-11-06即时故障与范围收敛**：真实启动后健康接口的自动回复worker与视觉均ready、quiet `[0,0]`，预算未超；私聊`:477`图片（无ImagePart，`media.image_unavailable`）和`:478`文字进入消息表，但两条都没有决策／outbox，现已超过300秒lookback，不自动重放。发现移除`TEST_CHAT_ID`会让正式动态访问allow超出静态channel whitelist范围：近期1个非本次批准会话有2条消息被记`no_reply`，无真实回复或发送。已停止通道并恢复私聊`TEST_CHAT_ID`硬过滤；静态白名单保持fallback语义，不改动态ACL权威。用户确认微信退出后，平台单独重启，日志确认`app.auto_reply_started`，health显示worker/vision ready；通道仍停，微信仍退出。复验待用户重新登录后启动单聊通道并发送新消息，捕获`auto_reply.tick_failed`／`auto_reply.produce_failed`日志；fishTest需独立单会话测试。
> **P3-R2 媒体密钥会话不匹配（2026-11-06 00:16）**：用户重新打开微信后通道UIA预检将Weixin.dll accessibility gate从0写为1，无发送；视觉媒体ready失败，日志`media_key_unprotect_failed`，与重启后的客户端会话绑定不匹配一致。通道已停止；没有重取密钥seed、重初始化或重放。平台继续运行作worker日志诊断，微信当前打开；重新初始化前需再次关闭微信并获得单独授权。
> **P3-R2 媒体密钥恢复完成（2026-11-06）**：用户单独授权一次初始化，平台／通道保持停止，微信登录。仅核验此前已批准私聊`:476`一条静态V2样本；账号、4.2.0.13、主进程及样本唯一性通过，初始化返回`media_keys_saved verified_samples=1`。随后DPAPI解封和正式`LocalImageReader`复读通过，得到530×512、164,440字节PNG；没有传模型或真实发送。当前平台／通道仍未运行，启动服务等待用户授权；`:477`／`:478`旧消息不重放，需用新图片/文字定位worker无决策原因。
> **P3-R2 00:45 全白名单真实验证启动**：用户明确批准全部动态allow会话、同步扩展图片白名单、不留TEST_CHAT过滤、群配额恢复150/500；quiet暂时仍关闭。平台与UIA通道已启动，task scheduler started、health auto-reply/vision ready，通道媒体`ready static_images=true scope_chats=5`。启动时无待处理消息且未发送；`:477`／`:478`已过lookback，不重放。等待用户发送新图，检查实时worker日志与真实回复。
> **P3-R2 00:53 用户要求停止服务及次日密钥边界**：平台与通道已停止，8000/8001未监听。当前`.env`仍为视觉开启、UIA真实回复、5个动态白名单、无测试过滤、群配额150/500、静默`0/0`。但保存的DPAPI媒体密钥现在对当前WeChat会话报`media_key_unprotect_failed`；因此不能保证电脑关机、微信重启后直接识图。明日需按用户要求手动启动前，先在平台／通道停止时对新的WeChat进程会话单独授权媒体密钥初始化；否则文字可用，图片视觉会降级失败。没有自动重放`:477`／`:478`。
> **P3-R2 00:55重启后私聊／fishTest图片复测**：用户手动重启平台和通道后，私聊`:488`、`:491`及fishTest`:805`都只有`media.image_unavailable`，未形成ImagePart；`:492`、`:805`为`media_unavailable`，`:488`为`generation_failed`。当前key load code仍是`media_key_unprotect_failed`。媒体密钥初始化时Weixin主PID=48136，当前=67316，版本同为4.2.0.13，确认client session变化。KeyScope按账号、实例、版本、进程会话绑定：只重启Nexus服务不需更新；微信客户端／整机重启后需另行授权重初始化。当前8000/8001服务运行，用户正进行测试；未重放旧事件。
> **P3-R2 01:10当前会话密钥重新初始化**：用户授权一次，先停止平台和通道，再对当前WeChat主PID 69376使用获准私聊`:476`本地V2静态样本执行`media_setup`，结果`media_keys_saved verified_samples=1`；DPAPI重新解封和正式`LocalImageReader`本地解码复验通过（530×512 PNG，164,440字节）。8000/8001保持停止、WeChat进程仍运行；未模型外发、未重放`:488`／`:491`／`:805`，等待用户自行启动服务。
> **P3-R2 通道启动自动刷新密钥实现（2026-11-06）**：按用户授权增加opt-in自动刷新；本机`.env`设`NEXUS_CHANNEL_MEDIA_KEY_AUTO_REFRESH=true`，固定使用私聊`:476`本地V2样本。仅WeChat通道启动时进行30秒监督、有界账号／版本／主进程探针及本地解码，验证后DPAPI原子替换并重载验证；不扫描消息、无CDN／模型外发，失败则拒绝启动通道。`.env.example`默认关闭。定向配置／媒体摄取测试通过，Ruff lint/format、mypy通过。当前微信及8000/8001服务均停，因此尚未在新WeChat进程真实启动验证；后续用户启动通道时才会运行自动刷新。
> **P3-R2 fishTest type47解析修复（2026-11-05）**：fishTest已限定为唯一采集会话，startup backlog=0、视觉就绪、`backend=dry`。群聊`:789`提示文本及`:790`–`:792`三条`local_type=47`媒体已入库；`:789`–`:791`合并，`:792`因超过6秒静默窗单独成批。三条媒体均因Zstandard压缩元数据和群发送者前缀导致MD5解析失败，未生成ImagePart／视觉调用，成本0；最后一条动图没有到动画解码检查。已新增共享有界Zstandard元数据解码和精确发送者前缀剥离；针对通道media/source测试、Ruff、mypy通过。仅对旧行做了本地元数据解析确认（均得到唯一MD5），未读图、未重放。通道已修复后重启，仍限fishTest、dry出站；新一轮`:794`–`:796`结果见上文。B1收藏目录、B2 UIA稳定身份准入、B3 typed sticker出站仍未完成。
> **P3-R2 验收基线（2026-11-05，群聊type47测试前）**：A1/A2离线代码已接通；微信为 **4.2.0.13**。`:470`暴露的临时快照shard问题已修为按当前快照、`local_id + image_type + create_time`重查，歧义fail-closed；通道全离线测试、Ruff/mypy通过。`:471`手动另存后完整原图通过本地解码，但其失败决策不回放；`:472`是Agent自发图片，被防自答规则忽略。来自「+」账号的新图`:473`已完成一次静态图dry E2E：1个ImagePart、缓存作用域／摘要通过、1280×1706 PNG；模型识别桌椅、折叠椅及桌下橘白猫，1次调用、623 micro-USD；无真实发送。A3静态type47本地读取代码已接入并通过通道全离线测试/Ruff/mypy，但当时无真实type47样本；动画解码未实现。新图`:474`、`:475`是普通入站图片，均在15秒延期后以`image_not_available_locally`回退，无ImagePart/视觉调用。B1收藏目录、B2 UIA稳定身份准入、B3 typed sticker出站均未实现。此前误跑集成测试造成的共享库TRUNCATE和数据损失未恢复/迁移；live测试在401前未到模型。此前平台/通道仅限获批私聊、startup backlog=0、视觉进程启用、dry出站；不操作UI或真实发送。详见[方案§27](20-会话能力/全渠道智能会话Agent平台_图片识别与原生收藏表情实施方案_P3-R2.md#27-a3静态type47本地读取首批接线2026-11-05)。
> **P3-R2 本机初始化验收**：离线开发后用户再次明确批准、手动登录微信且保持平台／通道停止。在微信4.1.15.56主进程25188执行**一次**受控只读取钥，静态样本验证后以CurrentUser DPAPI在LocalAppData保存派生密钥，重新解封成功；不保存seed或数据库主密钥。仅2个白名单会话目录的41个文件名条目、2个不同普通图片样本。第二张曾失败，确认是wxgf元数据含伪起始码，不是密钥失效；按真实HEVC VPS头定位，原创合成先复现再修复，未忽略stderr或取首帧。最终**同2/2本地样本均从已保存密钥成功解密／静态PNG规范化，FFmpeg无错误**，未再次取钥。全通道 **290 passed**、本批11文件Ruff／mypy通过；平台标准gate **1171 passed**、15契约、mypy227文件。**真实环境配置未改、平台／通道未启动、图片未外发、未操作UI或发送、未清库／提交**；真实视觉接话与重登录仍待独立验收，A3/B未实现。见[实施记录§14](20-会话能力/全渠道智能会话Agent平台_图片识别与原生收藏表情实施方案_P3-R2.md#14-单独授权的真实dpapi初始化与两样本复验)。  
> **P3-R2 A1＋A2离线接通**：用户确认微信／服务关闭并批准CurrentUser DPAPI方案。已实现派生密钥加密文件、仅当前用户ACL／原子替换、账号／实例／实际版本／客户端会话绑定，显式受控初始化CLI；启动只解封、不自动取钥。按精确消息shard及媒体标识只读本地文件，生产与探针共享V2核心，wxgf独立有界静态转换、拒绝多帧、不取首帧冒充静态；缺钥等有WARNING与用户说明、普通文字保留。修复单条追问传空文本导致未带历史图片，worker回归先复现再通过。正式FFmpeg依赖与二进制GPL许可边界已记录。标准六步gate **1171 passed**、15分层契约、mypy227文件；全通道 **287 passed**、本批11文件定向Ruff／mypy通过，涵盖真实Windows DPAPI与ACL（仅合成密钥）、原创1／2帧HEVC、来源→上传及失效／资源限制，验证2000万像素／4096长边／8MiB实际边界与去元数据。不等于真微信实时识图验收：**未执行真实密钥持久化、图片外发、服务启动、UI／发送、共享库清理或提交**。微信客户端重启需重新授权初始化；A3及B包未实现，P3-R2总体不关闭。详见[实施记录§13](20-会话能力/全渠道智能会话Agent平台_图片识别与原生收藏表情实施方案_P3-R2.md#13-a1a2离线实施记录2026-11-02)。  
> **P3-R2 文档交付**：按用户要求新增独立[媒体解密突破实录](10-架构与决策/全渠道智能会话Agent平台_微信媒体解密与像素读取突破实录_P3-R2.md)，冻结失败路线、密钥／容器规则和4样本实测边界；新增[识图与原生收藏实施方案](20-会话能力/全渠道智能会话Agent平台_图片识别与原生收藏表情实施方案_P3-R2.md)，建议先A1密钥供给／A2实时静态识图，再分离原生输入、收藏目录、发送准入与类型化投递。DPAPI持久化、真实视觉外发、UI操作与sticker契约等均为待确认提案，未执行。此次仅更新文档与地图，不改变生产代码／配置、测试基线或媒体功能完成状态。  
> **P3-R2 实质突破：本机4/4媒体样本读出像素**。用户单独授权后，在微信4.1.15.56主进程读取配置、核对预期账号，再次单独授权最多2图片+2表情缓存验证。两次各请求9,863,124字节、均有外层超时；不读数据库主密钥、不全内存回退，不保存seed或明文。2个普通V2图片均解出wxgf并读出非均匀像素；2个表情缓存分别PNG完整读取、wxgf读出像素。新授权样本非旧阶段0同集，未核对8收藏全量，HEVC仅验证帧不算完整动画理解。新增36项合成／模拟API测试，全通道 **249 passed**，新两文件Ruff／mypy及Pylance语法通过；平台gate仍沿用1170。临时FFmpeg环境只供诊断，无生产依赖／配置变更。尚未接入实时取图／视觉调用或原生收藏发送，完整上线门槛未通过；无外发图片、无微信发送、无业务库清理／服务启动／提交。见[实机证据§11.7](20-会话能力/全渠道智能会话Agent平台_图片理解与文字接话_P3-R2.md#117-单独授权实机验证媒体像素读取首次打通)。  
> **P3-R2 最小运行时探针准备阶段记录**：用户批准先离线准备，微信与服务保持停止。新增不接启动的独立诊断模块，显式PID、模块可写非执行段定位、预期账号核对后才读4字节cfgDword；不读数据库主密钥、不遍历堆、不全内存回退，不保存密钥。单段16MiB／总32MiB及10秒检查点预算。准备阶段新增25合成／模拟API测试，全通道 **238 passed**，新两文件Ruff／mypy及探针Pylance语法通过；当时尚未做实机读取，后续另行授权结果见上方最新记录。见[图片方案§11.6](20-会话能力/全渠道智能会话Agent平台_图片理解与文字接话_P3-R2.md#116-最小运行时探针离线准备与边界)。  
> **P3-R2 夜间恢复尝试**：用户确认微信／服务关闭，授权微信自身小程序日志有界只读验证。2个radium用户槽均缺 `applet\local`；另一 `applet\data\8` 布局只有数据库及WAL，无所需日志。日志内容读取0字节、候选0、解码尝试0，未打开小程序数据库、未扫描进程或访问媒体。仅排除这条离线seed来源，不否定公开密钥派生算法；仍NO-GO，等待另一受控密钥供给方式。生产代码／配置和测试基线未变，证据见[图片方案§11.5](20-会话能力/全渠道智能会话Agent平台_图片理解与文字接话_P3-R2.md#115-恢复调查离线seed来源验证2026-11-02夜间)。  
> **W3／W5 群聊控制修复（第一批）**：原始@名单透传、决策账本对象与三轮上限、同人静默窗补充、当前群30分钟暂停／恢复已实现。新增暂停开关默认关闭，真实配置未改。标准六步gate **1170 passed**、15分层契约、mypy227文件；独立临时PostgreSQL **19 passed**、通道 **213 passed**及四文件定向类型／Ruff通过。79条同组合成回复前后均过门槛，最新漏回／误回／越权／超长／截断／退化／错误均0；另与既有baseline比较共有78条。7个合成burst覆盖 **16/19=84.21%**、不完整率 **28.57%**、实际条数／批 **1.1429**，较历史基线改善但仍漏子问，**不能标多问质量通过**。未修改Prompt、未外发真实语料、未操作微信、未启用新开关、未启动服务、未清真实库、未提交。规则见[W1–W4 §16](20-会话能力/全渠道智能会话Agent平台_微信聊天功能开发清单_W1-W4.md#16-群聊控制修订w3w52026-11-02)。  
> **P3-R2 扩展阶段0**：缓存密钥离线探针＋单独授权的只读收藏面板检查完成，**当前NO-GO，完整准入未通过**。本机8条收藏可按MD5关联文件，但本地像素解码失败；1条普通图片精确shard定位成功、V2副本因专用密钥缺失读取失败；1条原生表情有MD5入口但解码失败。当前面板UIA仅3个外壳节点，无法安全定位收藏。定向离线回归**32条通过**、文档链接**107条无失效**，全量测试基线不变。未激活辅助功能gate、未扫描进程密钥、未发送、未启用视觉、未启动平台／通道。详见[阶段0实测](20-会话能力/全渠道智能会话Agent平台_图片理解与文字接话_P3-R2.md#11-扩展第一版阶段0可行性实测2026-11-02)；不将后续发送或真机闭环记为通过。  
> **M6 午夜时段修复**：确认 `SystemClock` 已返回北京时间，但时段再次加8小时，00:02错误注入“现在是早上”。改为带时区时刻转换一次，拍一拍/反思本地日边界同步修复。新增25条回归，实际生成请求动态段为“现在是深夜”、稳定段不变；标准gate **1137 passed**、15分层契约、gate mypy227文件，全平台含脚本mypy **243** 文件通过。00:01:33发送日志为目标会话打不开，保留队列后00:01:57成功；未证明UI首次搜索失败的更细原因，不改窗口或放宽门禁。用户确认微信及服务关闭后离线开发，未重启、未补发、未清真实库、未提交。  
> **23:41 漏回复跟进（P3-R4 / W6-R1）**：标准六步 gate **1112 passed**、15 分层契约、mypy 226 文件；通道 **208 passed**，发送/消费两文件 mypy、定向 Ruff、vendor 语法通过。修复 Windows 活跃 SQLite 读句柄与可变缓存替换冲突、确定未发却被 ACK、失败紧循环重试；称呼提议误抽片段有正反回归及完整两段出站队列验证。六条合成语料真实模型核验通过，前测79条普通合成回复门槛全通过、与实际存在的 `tests/eval/baseline.json` 仅比较共有78条。私聊原稿未保存，无法确认当时具体被删句或唯一原因；补丁后的真微信验收待用户。已确认微信/服务关闭后离线验证，未重启、未补发、未清真实库、未提交。  
> **W6-R1 最新验收**：标准六步 gate 全通过，**1099 unit+contract passed**、15 条分层契约、gate mypy 226 文件；额外 `src/tests/scripts` mypy **242 文件无错误**。独立社交 PostgreSQL **21 passed**，迁移往返及漂移检查通过；社交合成模型 **12/12**、普通合成回复 **79 条全部门槛通过**。目标库已升级 `21c045e7ae9f`，社交记忆与相关群聊开发者认知已本地启用。未启动服务、未发送微信消息、未清真实库、未提交。详见[可信身份与微信社交学习](20-会话能力/全渠道智能会话Agent平台_可信身份与微信社交学习_W6-R1.md)。  
> **P3-R2 图片子项最新验证**：标准六步 gate 全通过，**1087 unit+contract passed**、15 条分层契约、mypy **226 source files 无错误**；通道 **198 passed**，本轮通道源码及图片测试的19文件定向mypy、Ruff、vendor语法通过。真实模型两张合成截图（404/500）＋原创静态梗图理解通过，同图核验通过；PNG无损细线回归与真实模型PNG截图识别通过，10条同组合成文字评估前后均达标。独立[图片理解文档](20-会话能力/全渠道智能会话Agent平台_图片理解与文字接话_P3-R2.md)已保留。默认关闭，未改真实配置、未启动服务、未操作微信、未运行共享PostgreSQL集成测试。全通道mypy仍有既有consumer测试两处类型错误，未改无关文件。  
> **发送焦点事故修复**：用户确认微信已退出并授权暂停；检查平台/通道已无进程与监听，本轮未重启。发送新增真实焦点/严格内容回读/数据库前水位门禁，通道禁止 OCR 兜底和内部发送重试；最新 channel **188 passed**，本次改动定向 Ruff/mypy、vendor 语法及 **72/72** 文档链接通过；真机验收未做。全通道 mypy 另有并行开发的 consumer 测试两处类型错误，本轮不改无关文件。  
> 此前人设验证：**标准六步 gate 全通过，1020 unit+contract passed**、15 条分层契约、全库 mypy **215 source files 无错误**，本轮三个评估脚本另行 mypy 通过。独立 PostgreSQL 保留此前 **36 passed**；通道当前基线以本次图片子项验证为准，此前人设调整未修改发送路径、未跑真实库集成测试、未操作微信。  
> **鲸鱼娘一致性验收**：新增 17 条回归，348 字人设；新角色连续对话 **12/12**、实际配置人设与偏好下事件评估 **12/12**、偏好真实向量 **11/11**、口味一致性 **5/5**。明确恶意后有反应/道歉后回温，至少三种不同状态注入，未误入冷落；轻度调侃不再推进负面心情。最终 79 条回复合成评估门槛全通过，漏回/误回/越权/超长/硬截断/退化/错误均 0，软截断率 3.28%、复读率 0、平均 1.93 句、成本 9,363 微美元。同批前后 79 个 case 对比完成，不用不同集合总指标作结论。  
> 当前目标库已迁移到 `21c045e7ae9f`；`NEXUS_EPISODE_MEMORY_ENABLED=true`、`NEXUS_SOCIAL_MEMORY_ENABLED=true`、`NEXUS_DEVELOPER_PUBLIC=true` 已配置。唯一私聊 allow wxid 仍为 creator、active operator=0，原有 allowlist 未改。此前两条无证据饮食候选已标记 rejected，错误 active fact 已 retracted（superseded 历史仍保留）。用户确认关闭后，迁移前只读检查未见平台、通道和 WeChat 进程；本轮未重新启动。`uia` / `interest_shadow=false` 未改，未清空真实聊天库。  
> **P5-R7 验收**：12/12 合成语料真实模型事件探针通过，已检查实际回复主体和当天日期；79 条普通回复合成评估全部达标，漏回/误回/越权/超长/截断/硬截断/退化/错误均 0，复读率 5.38%、平均 2.13 句。此前项目基线有非合成案例，不把不同集合整体指标当作同集比较。  
> **行为评估**：本轮 101 条真实模型探针全部通过门槛，`missed/false/overreach/too_long/truncated/hard_cut/degenerate/error=0`，`sentence_reuse_rate=8.22%`、平均 2.0 句、成本 12,181 微美元；与 `tests/eval/baseline.json` 对比，私聊技术案例显著收短。四轮心智探针 `has_reaction=true`、`never_stonewalled_before_hostility=true`、`has_warming=true`；四轮无哭闹。  
> **下次继续请直接跳到 [§9 下次继续的入口](#9-下次继续的入口)**

---

## 1. 总体进度

| 阶段 | 目标 | 状态 | 完成度 |
|---|---|---|---|
| **P0** 工程基线 | 分层成为 CI 可执行规则 | ✅ 完成 | 100% |
| **P1** 首个垂直切片 | ReceiveCanonicalEvent 穿透四层 | ✅ 闭环（缺远程 CI，转 TD-6） | 100% |
| **P2** 世界状态 + 决策 | reducer + 自治预算 + 参与决策 | ✅ 完成 | 100% |
| **P3** 微信通道 | 只读 + dry 发送 | ✅ 采集/决策/生成/真实发送/还原窗口全链路打通 | 100% |
| **P4** 生成 + 证据 + 披露 | 决策→生成→门禁→响应 | ✅ 完成 | 100% |
| **P5** 记忆治理 + 检索 | 候选→验证→事实→召回→遗忘→证据绑定 | ✅ 完成 | 100% |
| **P6** 可观测 | Trace、成本核算、评估、Console | 🟡 成本/预算/trace 已通，**评估集已由 W1 补齐**；缺 span 与 Console | 65% |
| **P7** 官方通道 | 企微 / 微信客服 | 🟡 能力协商已完成 | 20% |

**全项目加权完成度：约 95%**（P0–P5 是绝大部分工作量，均已闭环；剩余集中在 P6 的 span/Console 与 P7 的企业认证）

**群聊行为（W 系列）**：W1 评估集 ✅ / W2 发送护栏 ✅ / W3 对谁说+分条 ✅ / W4 Agent 偏好兴趣判断 ✅（当前影子模式、不发送）/ W5 消息聚合 ✅ / W6 人设与心智模型 ✅

W6 当前角色已调整为 DSH 社区鲸鱼娘启发的原创版本：统一身份、轻抗议接梗、
种子偏好、情绪评价、拍一拍意象及陈述核验排除边界；不承诺复制官方统一人格。
资料与连续验收见[人设说明](../config/personas/README.md)，待用户新启动平台后真机验证。
W6-R1 已补齐可信应用开发者认知、本人授权的场合称呼、实际回采确认后的熟悉积累、
私密印象及社交遗忘；B站和跨平台身份绑定留待后续。
**记忆可用性（G 系列，2026-11-18）**：模型自己调 6 个只读记忆查询工具（有界循环，最多 2 轮）
+ 出站校验（逐字保真 / 内部占位符清理 / 背诵字数豁免）+ `person_aliases` 别名表。
**默认关**（`NEXUS_MEMORY_TOOLS_ENABLED=false`），关掉时与引入前逐字一致。
详见[记忆可用性与人味缺陷方案 G1-G6](20-会话能力/全渠道智能会话Agent平台_记忆可用性与人味缺陷方案_G1-G6.md)。
—— 详见 [微信聊天功能开发清单](20-会话能力/全渠道智能会话Agent平台_微信聊天功能开发清单_W1-W4.md)、
[心智模型设计方案](20-会话能力/全渠道智能会话Agent平台_心智模型设计方案_M1-M6.md)

---

## 2. 已完成能力清单（可直接使用）

### P0 工程基线

```text
✅ pyproject（uv + ruff + mypy strict + pytest）
✅ .importlinter 9 条分层契约
✅ 契约 codegen + 漂移检查（scripts/gen_contracts.py）
✅ pre-commit 闸门（6 个 hook）
✅ 本地全量闸门 `scripts/gate.py`（7 步，约 8s；代替不可用的托管 CI）
✅ 配置 / 结构化日志 / Clock Port
✅ 6 条负向验证全部实际执行通过
✅ scripts/lint_imports.py（规避 Windows cp936 假失败）
```

### P1 垂直切片

```text
✅ 领域基类：Entity / AggregateRoot / DomainEvent / ValueObject / 错误体系
✅ 应用基类：Result / UnitOfWork Port / Clock Port
✅ Conversation 聚合（3 条不变量：幂等 / 序号单调 / 作用域一致）
✅ ReceiveEventHandler（事务边界 + 失败无残留）
✅ 4 张表 ORM + Alembic 首版迁移脚本
✅ 5 个 fixture 全部通过契约校验
✅ scripts/replay_fixtures.py（dry 模式验证通过）
```

### P2 世界状态与决策

```text
✅ ConversationState reducer（3 字段，hypothesis 证明幂等/可重放）
✅ AutonomyBudget（整数能量、整分钟回血、可重放）
✅ QuietHours（支持跨零点）
✅ ParticipationPolicy（6 级规则优先级 + 低信息量判定）
```

### P3 微信通道（独立包）

```text
✅ channels/wechat_desktop 独立包，与主仓库零耦合
✅ 只读增量游标 + 白名单 + 公众号过滤
✅ RawMessage → CanonicalEvent 确定性映射
✅ DrySender / HttpSink / StdoutSink
✅ **appmsg 解析（引用回复 57 / 拍一拍 62）**——ElementTree + 正则双路径
✅ RawMessage 携带 raw_content，quote/pat 映射为结构化 content_parts
✅ P3-R2 静态图片子项：只读本机原图副本＋精确shard＋鉴权上传＋Redis TTL与容量保护
✅ 原生视觉生成＋同原图核验，图片文字共同聚合，原消息证据与逐条审计保留
✅ 图片失败有明确反馈；默认关闭，不自动下载原图／扫描密钥／操作微信／真实发图
✅ **出站消费 ResponseConsumer**（P3-R4）：consumer group + PEL 重试 + 幂等键 + 实例路由 + 过期跳过 + 毒丸 ACK
✅ 发送尝试阶段区分：确定未发不 ACK、15秒起退避；不确定仍防重复，到期 WARNING 记录实因
✅ Windows 解密查询不可变版本快照：读取器隔离，旧版本读者关闭后回收，作废不删除活跃读者
✅ 入站主线程 / 出站后台线程并行；Redis 不可用时只降级出站
✅ **自动回复桥接**：入站消息 → 决策 → 生成 → 门禁 → outbox，无需人工触发
✅ `sender.is_self` 随映射产出（此前恒为契约默认 False）
✅ 原始群@名单（含zstd）完整映射：@别人可被平台识别，原始目标优先于正文同名昵称
✅ **引用媒体可视化**（P3-R2 §43）：引用表情按 md5、引用图片按 svrid 反查本地行，图片/表情追加 image 段并标注「这是对方引用的那条」，语音引用补转写文本
✅ **动图多帧 / 视频封面 / 语音转写**（P3-R2 §37/§39/§41）：动图先解全片再采样（3 帧）、视频只读明文封面、语音 SILK→WASM→ASR，全部失败降级为占位
✅ **出站表情 V2.0**（[方案](20-会话能力/图片标签识别与发送V2.0升级.md)）：三帧拼图 + 结构化标签（`substitutes`/`scene`/`on_image_text`/VAD）+ 向量检索 top-8 + 同 scene 族 ≤2 + 跨会话 24h ≤4；只发表情是合法回复，配图正文压到 15 字
✅ **她自己的表情架子 + 自主收藏（影子）**：`agent_stickers`（16 panel + 3 shadow）、评分四维、每日 5 张、同族 1 张、冷静期 2h；`sticker_refresh.py` 让新收藏 ≤2 分钟自动进检索（真机 47 秒）
✅ **入站表情 md5**：契约 `ImagePart.sticker_md5`，`<emoji md5>` → 平台 `sticker_md5s`，收藏动作靠它定位
✅ 当前通道477个离线测试；事件按仓库根 contracts/ 的 JSON Schema 校验通过
```

### P4 生成与门禁

```text
✅ ILlmProvider 抽象 + DeepSeekProvider（重试/退避/错误分类/缓存命中解析）
✅ Prompt 稳定前缀 + 变动后缀 + 指纹 + 易变标记保险丝
✅ ReplyGenerator（JSON 协议、沉默协议、句末截断）
✅ OutputPolicy（敏感性优先 / 无证据 block / 部分证据 redact）
✅ ReplyPipeline（决策→生成→门禁，sendable 唯一判据）
✅ CanonicalResponse 装配（返回契约模型，非裸 dict）
✅ PostponeReason 领域子集 + 契约超集 + 穷尽映射
✅ ProduceResponseHandler（P4-R1 接线：读 state/预算 → 决策 → 生成 → 门禁 → 落库 → Outbox）
✅ World State 与 AutonomyBudget 持久化（P4-R2：JSONB 快照 + UPSERT，重启可恢复）
✅ chat_actions 审计流（每次决策都记，含 no_reply，可回答"为什么没回"）
✅ `POST /internal/replies` 调试接口（可 curl 触发完整链路，`/health` 报告 llm_ready）
✅ 证据引用核验（P4-R4：`msg:<id>` 查库 + 会话归属校验，验不过降级为 unsupported）
✅ Outbox → Redis Streams 投递（P4-R6：进程内 relay + 优雅关停 + 失败指数退避）
✅ 自动回复桥接（`AutoReplyWorker`：扫 `messages` 找未决策消息，逐条走完整链路）
✅ W3/W5群聊对象与轮数从回复决策账本读取，三轮上限不被交替气泡／兴趣命中绕过
✅ 指向Agent后的同人静默窗补充可合并，换人／@或引用别人／控制句截断，每消息审计不变
✅ 当前群30分钟暂停／精确恢复、明确@引用豁免，JSONB持久化且普通快照不覆盖；默认关闭待启用验收
```

### P5 记忆治理（领域层 + 抽取/落库/画像注入 + 语义召回已通）

```text
✅ TrustLevel L0-L5（can_assert_fact / requires_review / never_fact 语义属性）
✅ MemoryCandidate（构造期不变量 + is_about_speaker / is_third_party_claim）
✅ MemoryValidator（6 条规则，源码与否定标记可配置）
✅ FactRecord / FactLedger（publish / supersede / retract，构造期校验唯一 ACTIVE）
✅ ForgetRequest + ForgetTarget（默认表达 10 个清理目标，未实现项记 not_applicable，审计留痕不可删）
✅ 受控谓词词表（14 个，标量/集合两套语义）+ 隐私黑名单 + 打码（P5-R0）
✅ 身份解析（uuid5 确定性派生 channel_identities，不再有"先查再插"竞态）（P5-R1）
✅ MemoryCandidate 抽取用例（LLM → 解析 → 隐私过滤 → 验证 → 落库）（P5-R1）
✅ 事实落库与查询（fact_records 仓储，改口走 supersede，集合走并集）（P5-R4）
✅ 画像注入（城市/爱好等拼进回复 Prompt）+ 回复落库后抽取；启用社交记忆后称呼由专用授权来源提供，不再用全局 nickname（P5-R4 / W6-R1）
✅ Embedding + pgvector 检索（`IEmbeddingProvider` 适配硅基流动 bge-m3）（P5-R2）
✅ Rerank 重排（`IRerankerProvider` 适配 bge-reranker-v2-m3）（P5-R3）
✅ 情节记忆：「更早的相关对话」注入 Prompt，补上滑出最近窗口的缺口（P5-R2/R3）
✅ 遗忘执行器（`POST /internal/forget`；事实/候选/向量三处物理删除 + 请求与审计留痕）（P5-R5）
✅ 会话内触发遗忘（说「忘掉我的城市」→ 先问 → 回「确认」才执行，模板回复不经模型）
✅ 陈述抽取与证据绑定（回复生成后抽「关于对方/本次对话」的断言 → 绑证据 → 删掉验不过的那句）（P5-R6/P4-R3/P4-R5）
✅ 称呼许可问句复用社交解析器排除误抽片段，真实用户历史与相邻事实仍核验，两段入队不丢核心提议（W6-R1）
✅ M6时段与拍一拍/反思本地日边界按带时区时刻转换一次，不重复加8小时；实际生成请求午夜注入深夜
✅ 独立情节记忆：跨会话按本人共享、来源/时间授权、普通与私密披露、衰减/真实确认强化、遗忘防复活及分类成本账本（P5-R7）
✅ 可信社交记忆：配置与 access 联合核验开发者、本人许可称呼分场合、分条全部回采后积累熟悉、作用域隔离的私密印象、社交遗忘与旧来源防复活（W6-R1）
✅ 记忆查询工具（6 个只读，模型自己调，有界 2 轮）+ 出站校验 + `person_aliases` 别名表（G1–G6，2026-11-18；默认关）
✅ 事务事实三级键（人 → 谓词 → scope）+ 集合谓词各自成行（F1–F4，2026-11-17）
✅ 认人闭环（TD-11，2026-11-23）：通道按 wxid 点查昵称/备注 → `sender.display_name` → `channel_identities.display_name`；落库即学（自报「我是X/叫我X」、介绍「这是X/叫他X」、等价、显示名四路进 `person_aliases`；句子中间的自报必须有显示名旁证，否则「叫我去X」会被误当命名）；群聊历史用名字渲染（同名才加成员编号）
```

P5-R7 的开发、数据和验收边界见[情节记忆与情境披露](20-会话能力/全渠道智能会话Agent平台_情节记忆与情境披露_P5-R7.md)。
只观察启用后的正常消息，无历史回填；第三人须明确 mentions，承诺仍只在原会话。

**陈述核验的范围是实测改出来的（改这块之前先看）**

第一版把"具体数字、版本号、命令、错误码"也算成需要证据的陈述，实测直接压垮
可用性：让它写一条删除日志的 shell 命令，抽出 8 条陈述全部无据可依 → 整条回复
被拦。这类技术判断在本产品里**没有可查语料**（没有文档库），永远无法满足；
把闸门架在永远满足不了的地方等于把 Agent 变成哑巴。

现在只守一类：**模型替你"回忆"一件没发生过的事**（"你住在杭州""你上次说你在
做电商"）。它有明确依据来源——画像事实与会话历史，所以能核验、也真的会出错。

证据池由服务端构造，只放本轮真的喂给过模型的材料（最近对话 / 召回片段 / 画像
事实）。引用在池里本身就是一层核验；`msg` 引用仍查库核对会话归属（防跨会话引用）。

失败方向一律往"少拦"一侧：抽取失败/输出坏/模型编造正文里不存在的陈述 → 零 claims，
退回没有门禁的行为；一条验不过的陈述 → **删掉那句、其余照发**，只有一句都留不下
时才不发。

**会话内遗忘的三条设计取舍（改这块之前先看）**

1. **不自动执行**。删除不可逆，而意图识别有误判空间（「我忘了成都的地址」不是
   遗忘请求）。流程固定为「识别 → 落一条 `awaiting_confirmation` → 问 → 确认才删」。
2. **确认语不经模型**。让模型生成"要删吗"的问句，它可能在问句里自行判断删哪些、
   甚至在没人确认时就说"已经删好了"。这段文案是确定性模板，只带谓词标签、
   不带被删内容。
3. **确认判定也不用模型**。「确认/取消」是闭集短词，规则判定准确且零成本；
   交给模型只多一次调用和一个新的误判面。但**只认整句就是短词**——
   「确认一下明天开会时间」不算同意。

有效期默认 15 分钟：过期后回「确认」不执行，避免"三天后随口一句确认"把数据删掉。
确认态落库而不是放进程内存——否则进程重启后用户回「确认」会被当成普通消息。

**P5-R5 的三条硬规则（改这块之前先看）**

1. **物理删除，不是标记**。标 RETRACTED 的行仍可被检索到，等于没删。
   `forget_requests` 与 `audit_log` 是唯一保留的东西——它们证明"确实执行了"。
2. **向量索引必须按"被遗忘的值"一起清**。这是最容易漏、也最容易"以为做了"的一步：
   事实删了，但当初那句话的向量还在，语义召回照样把它捞回来。实测（9.2d）：
   遗忘前能召回「我上个月搬到成都了」，遗忘后只剩无关的那条。方向刻意选
   "宁可多删"——残留的代价远大于多删一句闲聊。
3. **未实现的子系统报 `not_applicable`，不能算成功**。`graph_projection` /
   `summary` / `cache` 目前不存在。算成成功会让审计说谎，将来真接入图谱投影时
   会以为历史请求已经清过了。同理，`completed_targets` 只记真正做完的。

**实现要点（改这块之前先看）**

- **谓词封闭**：模型不许自由扩展 predicate。词表在 `knowledge/domain/taxonomy.py`，
  自由扩展会让一年后出现几万个拼写不同的谓词，检索与聚合全废。
- **集合谓词只能"更新成并集"**：`uq_fact_records_active` 这条部分唯一索引规定
  「同一 (subject, predicate) 至多一条 ACTIVE」，所以"他又多了一个爱好"不能插第二行。
- **一次观察内先按谓词收敛**：标量取置信度最高的一条（两条冲突值本身有歧义，
  全留还会让第二次 supersede 撞上同一时间戳），集合先并成一条（否则同一条消息
  产出"被取代的旧并集 + 新并集"两行）。
- **落库顺序不能反**：`memory_candidates.resulting_fact_id` 是外键指向 `fact_records`，
  必须先写事实再写候选，反过来直接 `ForeignKeyViolation`（与"新会话先 save
  conversation 再 add message"同源，内存替身测试抓不到）。
- **隐私：值敏感才拒绝整条，原文只打码**。一句话里顺带提了手机号不该连带丢掉
  "我喜欢摄影"，但手机号绝不能写进 `text_snippet`。
- **V1 只抽"说话人说自己"**：第三人称是 L4，需人工审核，抽取器把主语锁死成说话人。
- **同秒改口**：微信 `create_time` 只到秒，新旧事实 `valid_from` 可能相同，
  而领域层要求有效期非零长，所以 supersede 时把生效时间推到旧事实 +1 秒。

### P5 未完成项

P5 原始阶段曾闭合；旧计划纠正及记忆全链防复活按 W6-R2-C／P5-R7 重新列为未完成，见 §9.3。

W6-R2-C 已有来源失效／原子提交与局部遗忘隔离测试；不代表原始消息物理删除、所有旧复述过滤或中断恢复已完成。

### P6 已完成 / 未完成

```text
✅ 成本聚合与月度预算告警（GET /internal/stats + worker 预算闸）（P6-R3）
✅ 按 message_id 串联 事件 → 消息 → 决策 → 投递（GET /internal/trace/{id}）（P6-R6）
✅ 本地结构化span接入接收／聊天阶段和七类LLM用途；精确出站／批次关联与歧义标识（P6-R1／W6-R2-A首批，未部署）
```

| 编号 | 欠账 | 阻塞原因 |
|---|---|---|
| ~~P6-R1~~ | ✅ 本地LoggingTracer与用例／LLM用途接线已完成（W6-R2-A首批） | 离线验证；未部署，OTLP仍另列P6-R2 |
| **P6-R2** | OTLP exporter 实际接入验证 | 需装 `opentelemetry-sdk`（可选依赖） |
| **P6-R4** | 评估集与回归对比（改 Prompt 前后效果） | 无阻塞，可开始 |
| **P6-R5** | Web Console | 前端工作量，优先级最低 |

### P6 可观测（追踪层已完成）

```text
✅ Tracer / Span Port（shared/application/tracing.py），应用层不依赖 OTel SDK
✅ NoopTracer / InMemoryTracer / OtelTracer 三种实现
✅ LoggingTracer（无SDK／无外部上报；注入Clock与单调耗时、异步上下文隔离、错误类型不含原文）
✅ configure_tracing：SDK 缺失时自动降级 Noop 并警告，不崩溃
✅ ModelPricing（微美元/百万 token 整数计价，先累加后舍入）
✅ is_peak_hour（北京时间工作日 9-12 / 14-18，高峰价 ×2）
✅ TracedLlmProvider（零改动装饰器，span 带 token/缓存命中率/成本）
✅ 错误原样透传，追踪层不改变语义
```

**可观测性已验证的经济指标**：成功LLM调用记录`llm.cache_hit_ratio`及用途、响应模型和有效费率；
已知价格才记录`llm.cost_micro_usd`，未知价格／失败为`llm.cost_status=unknown`。
这不等于持久调用账本或供应商账单；现有合并usage与逐调用各自舍入的差异见W6-R2 §19。

### P6 未完成项

| 编号 | 欠账 | 阻塞原因 |
|---|---|---|
| ~~P6-R1~~ | ✅ ReceiveEventHandler／ProduceResponse／worker阶段及LLM用途span接线（W6-R2-A首批） | 未部署；OTLP／持久调用账本另验 |
| **P6-R2** | OTLP / Console exporter 实际接入验证 | 需安装 `opentelemetry-sdk`（可选依赖） |
| **P6-R3** | 成本聚合与月度预算告警（DR-004 §4.3） | 需数据库 |
| **P6-R4** | 评估集与回归对比（修改 Prompt 前后效果） | 需 P5 检索 |
| **P6-R5** | Web Console（trace 查看、配置、白名单） | 需 P4-R1 |
| **P6-R6** | 按 `trace_id` 串联事件 → 决策 → 生成 → 发送 | 需 P4-R1 |

### P7 能力协商（已完成部分）

```text
✅ ChannelCapabilities（PresentationCapabilities + DeliverySemantics 分层）
✅ ChannelNegotiator.negotiate（格式降级 / 截断 / 主动拒绝 / 时间窗口）
✅ 5 个渠道预设：桌面 / 公众号 / 微信客服 / 企微 / Web
✅ passive_ack_window 由协商产生（闭合 P4-R7）
✅ 平台策略优先于渠道时序（postpone 覆盖 capability timing）
```

**关键预设差异**

| 渠道 | 被动窗口 | 回复窗口 | 重试 | 前台 |
|---|---|---|---|---|
| 桌面微信 | — | — | ❌ | ✅ |
| 公众号 | **5 秒** | — | ✅ | — |
| 微信客服 | — | **48 小时** | ✅ | — |
| 企微应用 | — | — | ✅ | — |

### P7 未完成项

| 编号 | 欠账 | 阻塞原因 |
|---|---|---|
| **P7-R1** | 企业微信自建应用适配器（回调验签 + 主动消息） | 需企业认证 |
| **P7-R2** | 微信客服适配器（48h 窗口 + 客服消息） | 需企业认证 |
| **P7-R3** | 公众号适配器（被动应答 + 异步补发） | 需认证服务号 |
| **P7-R4** | 能力声明从适配器上报到平台（当前为静态预设） | 需 P4-R1 |
| **P7-R5** | 多实例通道注册与健康检查 | 需 P4-R6 |

### 权限与准入（AC1–AC8，已实现）

- ✅ 常见加减名单命令由确定性语法提议；无法识别的明确管理请求显式反馈未修改。无待确认的“确认/确定”不交聊天模型、不抢遗忘/承诺确认；管理消息不合并进普通聊天。
- ✅ 本轮消息证据完整入池；必回回复被核验整轮删光时最多重生成并再核验一次，仍失败则短提示，全部已返回模型用量累计。非 directed 主动路径保持沉默，敏感度及显式 claims 门禁不放宽（P4-R5）。
- ✅ 新建 `access` 模块：creator/operator 角色、allow/deny 名单、一次性旧环境白名单导入。
- ✅ 所有写命令（包括精确 wxid）走提议与二次确认；确认消息重放幂等，名单/角色、审计和策略版本同事务提交。
- ✅ 回复生成前准入；拒绝时写 `chat_actions`，不调用模型、不写 outbox。
- ✅ 内部 Bearer token、策略 ETag/有界缓存、通道策略过滤与 fail-closed；本机 CLI 提供审计、导入/导出及 dry-run。
- ✅ Alembic 0008 自动生成；隔离库迁移往返、两条 access 集成测试通过。本机目标库已在 0008，owner/token 已配置，唯一 creator 已绑定；聊天 allowlist 未更改。
- ✅ 名称/微信号解析已扩展为本机 `contact.db` 参数化精确查询，经 loopback Bearer 端点返回有界候选；不调用模糊 `search_contact`，不枚举或持久化联系人。写操作仍须确认；运行中进程需安全重启后加载此更新。

---

## 3. P4 未完成项（欠账清单）

> 编号格式 `P4-Rx`，后续提交信息与文档引用统一使用此编号。

| 编号 | 欠账 | 当前状态 | 阻塞原因 | 恢复条件 |
|---|---|---|---|---|
| **P4-R1** | `ReplyPipeline` 接入用例层：读取 World State → 决策 → 生成 → 更新 state → 写 Outbox | ✅ **已闭合**（`ProduceResponseHandler`，9 单元 + 8 集成） | — | — |
| **P4-R2** | `AutonomyBudget` 持久化（当前仅内存值对象） | ✅ **已闭合**（随 R1 落地：`autonomy_budgets` UPSERT，重启可恢复） | — | — |
| **P4-R3** | 模型输出的陈述 → `Claim` 自动抽取与证据绑定 | ✅ **已闭合**（`ClaimExtractor` + 当前消息/历史/召回证据池 + 引用核验） | — | — |
| **P4-R4** | `evidence_refs` 解析与校验（指向 Message / DocumentEvidence 是否真实存在） | ✅ **已闭合**（`verify_claims` + `SqlEvidenceRepository`，9 单元测试） | — | — |
| **P4-R5** | `REDACT` 后续处理：删除被标记陈述后重新生成或直接发送 | ✅ **已闭合**（局部删句照发；必回整轮删光最多重生成一次，再失败给确定性提示） | — | — |
| **P4-R6** | `CanonicalResponse` 投递链路：Outbox → Redis Streams → 通道 | ✅ **已闭合**（relay 进程内接线，6 集成 + 4 单元） | — | P3-R4 已解锁 |
| **P4-R7** | interface 层注入 `passive_ack_window`（渠道能力协商） | ✅ **已闭合** | — | 由 `ChannelNegotiator` 产生，领域枚举不含该值 |
| **P4-R8** | 模型用量汇总到成本表（`audit.model_calls` 已有数据，未聚合） | ✅ **已闭合**（`cost_micro_usd` 按 `ModelPricing` 计算 + 汇总进 `chat_actions`） | — | — |
| **P4-R9** | 端到端：真实 LLM 调用 → 生成 → 门禁 → 序列化 | ✅ **已闭合**（`-m live` 标记，3 条测试，不进自动闸门） | — | — |
| **P4-R10** | **对话历史装配**：`ProduceResponseCommand.recent_messages` 之前恒为 `""`，Agent 看不到上一句，带指代的问题（"那要是清完还满呢"）只能靠猜 | ✅ **已闭合**（`ConversationHistoryQuery` + `render_history`，元组游标定序） | — | — |
| **P4-R11** | **人设不分私聊/群聊**：`DEFAULT_RULES` 写死"你在群聊里答疑，只回答与工作、技术相关的具体问题"，私聊里打招呼（"晚上好啊"）会被模型判为寒暄而拒答，表现为"装死" | ✅ **已闭合**（`GROUP_RULES` / `DIRECT_RULES` + `rules_for(kind)`） | — | — |
| **P4-R12** | **`max_chars` 无配置项**：恒定走默认 200。实测回复 191/198 字，两次撞线被截断 | ✅ **已闭合**（`NEXUS_AUTO_REPLY_MAX_CHARS`，默认 400） | — | — |
| **P4-R13** | **`reason_code` 被塞入模型自由文本**：形如 `model_suppressed:纯寒暄，无工作技术内容，不值得回复`，无法 `GROUP BY`、长度不可控 | ✅ **已闭合**（审计码只留机器码；模型原话进新列 `chat_actions.model_reason`） | — | — |

### P4-R1 落地说明（已完成）

实现：`application/produce_response.py` + 三个新 Port + 三个 SQL 仓储。

```text
1. states.load()  → ConversationState（行缺失用空状态，不报错）
2. budgets.get()  → AutonomyBudget（缺失用 .full() 初始化，budget_created=True）
3. ReplyPipeline.run()
4. 仅当 sendable：
   a. budgets.save(budget.spend(cost))       ← UPSERT，重启可恢复
   b. states.save(reduce(state, AgentActed)) ← 只更新 state 列，不动 version
   c. outbox.add("response.ready", CanonicalResponse)
5. 无论 sendable 与否：actions.record(kind=reply|no_reply, reason_code)
6. 单事务；任一步失败则预算/状态/审计/outbox 全部回滚
```

关键取舍（与原始拆解的差异）：

| 点 | 原计划 | 实际 | 原因 |
|---|---|---|---|
| 扣预算时机 | 决策后 | **生成成功且可发送后** | 生成失败没有发言，扣能量会让 Agent 因上游故障逐渐哑掉 |
| 沉默是否写 Outbox | 否 | 否（保持一致） | 下游只关心"要发什么"，沉默是本地审计事实 |
| 模型沉默的审计码 | 与规则拒绝同 | `model_suppressed:<reason>` | 两者在审计上必须可区分：一个是策略拦的，一个是模型自己不想说 |
| 新建预算的 `tenant_id` | 未提及 | 由 command 显式传入 | 预算行有 NOT NULL 约束，且要与会话作用域一致 |

遗留：`ParticipationSignal` 仍由调用方构造（微信适配器尚未产出它，属 P3-R4 范畴）。

### P4-R4 落地说明（已完成）

**问题**：`Claim.verification` 完全由调用方填写，`OutputPolicy` 只看这个枚举和
`evidence_refs` 是否非空，**从不查库**。所以 `{"verification":"supported",
"evidence_refs":["msg:FAKE-999"]}` 能让编造的内容通过门禁。实测确认：
`sendable=true`，而 `messages` 表里那条消息 **0 条记录**。

**修法**：应用层在调 `ReplyPipeline` 之前核验引用，验不过的 claim 降级为
`UNSUPPORTED`，由既有门禁拦下。领域层保持纯函数不碰库。

**引用格式**（带类型前缀，解析即校验）：

```text
msg:<message_id>     查 messages 表，且必须属于当前 conversation_id
fact:<fact_id>       P5 接入前一律视为不存在
doc:<document_id>    P5 接入前一律视为不存在
```

**三个行为决策**（已确认）：

| 决策 | 选择 | 理由 |
|---|---|---|
| 验不过怎么办 | **降级**而非 400 | 不可信 claim 是运行期常态（模型会编），不是调用方编程错误；降级复用同一条门禁路径，规则只有一处 |
| 会话归属 | **严格校验** | `messages.message_id` 虽是全局主键，但允许跨会话引用等于开了信息泄露口子 |
| 未接入类型 | 视为不存在 | 不假装 ``fact`` 存在，也不查不存在的表 |

**降级原因对外可见**：响应新增 `evidence_downgrades` 字段，形如
`c1: 证据不存在或不属于本会话: msg:xxx:FAKE-999`。

**实测双向验证**：

| 场景 | `sendable` | `evidence_downgrades` |
|---|---|---|
| 伪造 `msg:FAKE-999` | ❌ False | `c1: 证据不存在或不属于本会话: ...` |
| 真实 `msg:h2`（库中存在） | ✅ True | `[]` |

**运行时行为变化（需知晓）**：此前 `conversations.state` 永远写 `{}`，`last_agent_action` 恒为空，
`ParticipationPolicy._in_cooldown` **从未生效过**。P4-R1 之后该字段真正持久化，
连续消息会进入冷却期（默认 8 秒），群聊主动发言频率将明显低于此前测试表现。
这是设计意图而非回归——但接入微信时必须观察真实表现，8 秒对群聊可能偏长。

### 验证手册（P4-R1 之后）

**全量闸门（一条命令）**

```powershell
uv run python scripts/gate.py --full      # 7 步约 8 秒，含需要 Docker 的集成测试
```

**起服务并 curl**

```powershell
uv run uvicorn nexus.bootstrap.api:create_app --factory --host 127.0.0.1 --port 8000
curl http://127.0.0.1:8000/health         # llm_ready=false 表示没配 key
```

```powershell
# 群聊闲聊（不指向 Agent）→ 200，sendable=false，model_calls=0
curl -X POST http://127.0.0.1:8000/internal/replies `
  -H "Content-Type: application/json" `
  -d '{\"conversation_id\":\"demo\",\"message_id\":\"m1\",\"text\":\"今天中午吃啥\",\"signal\":{\"interest_score\":0.05}}'

# @ 它问技术问题 → 200，sendable=true，reply_text 是模型生成的话
curl -X POST http://127.0.0.1:8000/internal/replies `
  -H "Content-Type: application/json" `
  -d '{\"conversation_id\":\"demo\",\"message_id\":\"m2\",\"text\":\"磁盘满了怎么排查\",\"signal\":{\"mentioned\":true}}'

# 模型编造、无证据 → 200，sendable=false，blocked_reasons=[unsupported_claims]
curl -X POST http://127.0.0.1:8000/internal/replies `
  -H "Content-Type: application/json" `
  -d '{\"conversation_id\":\"demo\",\"message_id\":\"m3\",\"text\":\"什么时候满的\",\"signal\":{\"mentioned\":true},\"claims\":[{\"claim_id\":\"c1\",\"text\":\"两小时前满了\",\"verification\":\"unsupported\"}]}'
```

响应里同时有人看的摘要（`sendable` / `reply_text` / `blocked_reasons` / `audit_reason_code`）
和机读的完整 `CanonicalResponse`（`response` 字段）。

**直接查库**

```powershell
docker exec nexus-postgres psql -U nexus -d nexus `
  -c "SELECT kind, reason_code, occurred_at FROM chat_actions ORDER BY action_id DESC LIMIT 10;" `
  -c "SELECT aggregate_id, payload->>'action' FROM outbox;" `
  -c "SELECT conversation_id, energy FROM autonomy_budgets;"
```

**关键观察点**：`autonomy_budgets` 只在该说话时才有行；`chat_actions` 每次决策都有行；
`outbox` 只有 `sendable=true` 才有行。

---

## 4. P1 未完成项（第一阶段的 DB 验收）

| 编号 | 欠账 | 阻塞原因 |
|---|---|---|
| **P1-R1** | `alembic upgrade head` 实跑 + `downgrade` 回滚验证 | ✅ **已闭合**（0001→0002→0003 往返验证通过） |
| **P1-R2** | 8 条集成验收用例（幂等 / scope 回滚 / 乱序 / 失败注入 / fixture 回放） | ✅ **已闭合**（9 条全绿） |
| **P1-R3** | `POST /internal/events` 端到端（入库 + Outbox 各一条） | ✅ **已闭合** |
| **P1-R4** | Gitee 仓库建立 + 流水线首跑 | 🟡 **半数闭合**：仓库 `gitee.com/Leonx_niu/nexus-core-agent` 已建，首次提交 `acc874e` + 文档提交 `f3fa5a6` 已推送，全闸门本地通过。**流水线不可用** → 转 **TD-6**（Gitee Go 的 Python 上限 3.9 / 无 Docker，详见技术债表） |
| **P1-R5** | `pre-commit install` 实装 | ✅ **已闭合**（`.git/hooks/pre-commit` 已生成） |

### P1-R2 的 8 条用例清单（恢复后照此实现）

```text
1. F1 投递 → inbound_events 1 / messages 1 / outbox 1
2. F1 重复投递 → duplicate=true，三表行数不变
3. 不同 channel_instance_id + 相同 idempotency_key → 两条独立事件
4. 少字段事件 → 400，三表无写入
5. 作用域不一致 → 409，三表无写入
6. 乱序事件 → 入库成功、last_sequence 不变
7. 模拟 DB 写入失败 → 事务回滚，outbox 无残留
8. 5 个 fixture 顺序回放 → message_count 与输入条数一致
```

---

## 5. P3 未完成项

| 编号 | 欠账 | 阻塞原因 |
|---|---|---|
| **P3-R1** | UIA 真实发送（含锚点外置、版本自检、落库回读确认） | ✅ **已闭合**（2026-10-31 实测：文件传输助手，2.6s，落库确认通过） | — | — |
| **P3-R2** | 媒体下载（图片 / 语音）→ 供 ASR / 视觉使用 | 🟡 普通静态图主链路已多次通过：`:473` 单聊 dry E2E，fishTest `:798`–`:800` 三张相册图均本地读取成功（前两张产生视觉回复）。`:474`／`:475`、`:794`–`:796` 属 15 秒内本地媒体未就绪，已失败决策不回放。群聊 type47 的 Zstandard 元数据与发送者前缀解析已修复，别人发来且微信已缓存的表情也能读出（`:791` 72,638 字节）。**动图多帧已实现**（按 `MAX_FRAMES=2` 等距采样，一条消息多张 `ImagePart`），待重启服务后真机确认。DPAPI 密钥绑定微信进程会话；已按授权新增默认关闭的通道启动自动刷新（固定 `:476` 本地 V2 样本，失败拒启），真实新会话启动已验证成功。B1 收藏目录已实现（8/8 定位）、B2 UIA 稳定身份发送准入、B3 原生表情 typed 出站仍未实现。共享本地消息历史曾被误跑集成测试 TRUNCATE，未恢复/迁移。见[方案§28–§37](20-会话能力/全渠道智能会话Agent平台_图片识别与原生收藏表情实施方案_P3-R2.md#28-fishtest群聊连发type47实测与元数据解析修复2026-11-05) |
| **P3-R3** | `appmsg` 精细解析（引用回复 / 拍一拍） | ✅ 已实现（推导 + 双路径解析） | 结构来自 wechatauto 代码推导；待真实样本校准 fixture |
| **P3-R4** | 出站消费：订阅 CanonicalResponse 并调用 sender | ✅ **已闭合**（补齐确定未发/不确定阶段区分、间隔与有界重试、逐段幂等、实际原因到期告警；通道208项离线通过，补丁后真微信待验） | — | — |
| **P3-R5** | 新消息自动触发回复生成 | ✅ **已闭合**（`AutoReplyWorker`，19 单测 + 7 集成） | — | — |
| **P3-R6** | **拟人节奏**：思考延迟 + 打字延迟 | ✅ **已闭合**（4~18s 随机 + 按字数模拟打字） | — | — |
| **P3-R7** | **发送后不还原被最小化的遮挡窗口**：`ensure_visible()` 会最小化 VS Code/Edge 等窗口让微信置前，但从未调 `release_foreground()`，用户窗口一直保持最小化 | ✅ **已闭合**（`restore_foreground` 开关 + `finally` 里还原，4 测试） | — | — |
| **P3-R5** | 新消息自动触发回复生成（否则只能手工 `POST /internal/replies`） | ✅ **已闭合**（`AutoReplyWorker`，15 单测 + 7 集成） | — | — |

### P3-R5 落地说明：自动回复桥接

**问题**：`/events` 只入库、`/internal/replies` 只被手工调用，中间没有东西连着。
通道把消息推上来之后，没有人去问"这条要不要回"。这是"有人 @ 它就自动回"
的最后一环。

**落点**：`application/auto_reply.py`，组合根在 lifespan 里以协程启动。

**为什么是扫表而不是在 `/events` 里顺手调用**

| 方案 | 问题 |
|---|---|
| `/events` 内同步调用 | 一次 LLM 3~8 秒，通道 `HttpSink` 必然超时；超时后通道重投 → 同一条消息生成两遍 |
| `asyncio.create_task` fire-and-forget | 进程重启就丢，且完全不可观察 |
| **扫 `messages` 表（采用）** | 消息本来就落库了，扫表就是最省事的可靠队列；进程重启后仍在（受 lookback 窗口约束） |

**"已处理"用什么标记**

复用 `chat_actions`，不新建表。那张表每次决策都写一条（**包括 `no_reply`**），
它本来就是"这条我想过没有"的审计流。复用它不会出现"审计说没想过、
队列说处理过了"的两份真相。实现是一条 `NOT EXISTS` 反连接，配合新加的
部分索引 `ix_chat_actions_target`（`WHERE target_message_id IS NOT NULL`）。

**三条必须守住的边界**

1. **排除自己发的消息**：`exclude_sender = NEXUS_AGENT_CHANNEL_USER_ID`。
   没有它，Agent 会把刚说出去的话当新问题再回一遍，无限循环。
   这也是该配置项为空时**拒绝启动 worker** 的原因——不是可选优化。
2. **只处理 lookback 窗口内的消息**（默认 300 秒）：否则一次启动会对着
   历史积压连发生成，既烧钱又是最典型的风控信号。
3. **一次只决定一条**（`batch_limit=1`）：多条回复同时涌向通道正是风控
   最敏感的节奏。决定完睡 `NEXUS_AUTO_REPLY_INTERVAL_SECONDS`（默认 3 秒）。

**信号从契约字段来，不读 `ext`**

契约明确写了 `ext` 仅供排障、核心逻辑不得依赖。因此：

| 信号 | 来源 |
|---|---|
| `text` | `content.parts` 里只有 `type == "text"` 的段（`quote` 是被引用者的话、`system` 是拍一拍，混进去会让模型答错对象） |
| `mentioned` | `content.mentions` 里 `channel_user_id == agent_id`。**`@所有人` 不算**——群里公告很频繁 |
| `replies_to_agent` | `content.parts` 里 `type == "quote"` 且 `quoted_sender_id == agent_id` |
| `is_direct_message` | `conversations.kind == "direct"` |

**失败方向**：生成失败（LLM 抛错）时 `chat_actions` 不写，消息保持 pending
等下一轮重试；超过 lookback 自然淘汰，不会无限重试也不会"三天前的消息
今天突然被回"。

**已知限制**：`recent_messages` / `memory` 目前传空字符串，上下文只有本条消息。
补齐属于 P5（记忆检索）与对话历史装配，不在本项范围内。

---

## 6. 已知技术债（不阻塞，但要记）

| 编号 | 技术债 | 影响 | 建议时机 |
|---|---|---|---|
| **TD-1** | `nexus/contracts` 生成物的类名难看（`Kind1` / `Mention1` / `OutboundPart1`） | 可读性差 | codegen 参数调优 |
| **TD-2** | ~~微信通道未处理 `appmsg` XML 结构~~ | ✅ 已解决（P3-R3） | — |
| **TD-3** | ~~`OutboxRelay` 未接线（类已完成，无调用方）~~ | ✅ 已解决（P4-R6） | — |
| ~~**TD-7**~~ | ~~`OutboxRelay._claim_batch` 用裸 `SELECT`，没有 `FOR UPDATE SKIP LOCKED`，多实例会重复投递~~ | ✅ **已闭合**（整批在一个事务里「加锁领取 → 投递 → 标记」，`SKIP LOCKED` 让并发实例各拿各的；新增并发测试） | — |
| ~~**TD-8**~~ | ~~集成测试与真实运行共用同一个库，用例只在开头 `TRUNCATE`，跑完残留 `outbox` 里的 `response.ready`~~ | ✅ **已闭合**（`scripts/db_clean.py` + `gate.py --full` 末尾的 `db cleanup` 步骤）。实测残留的 `conv-p4r1` 被 relay 发布、通道消费，dry 打印成 `[dry] -> conv-p4r1: 先清日志。` | 根治要独立测试库，现在是"跑完闸门库必定为空" |
| **TD-4** | 未实现 OTel 埋点 | 无跨服务 trace | P6 |
| **TD-5** | 成本记账只有原始数据，无聚合与告警 | 无法评估真实花费 | P4-R8 |
| **TD-6** | **托管 CI 不可用，已用本地闸门替代**。Gitee Go 的 `build@python` 插件仅支持 Python 2.7/3.6/3.7/3.8/3.9（CentOS 8.3 镜像），项目锁 3.12；且共享 runner 无 Docker，集成测试无法运行。**决策（2026-10-30）：删除 `.workflow/ci.yml`，改由 `scripts/gate.py` 承担「本地 CI」** | pre-commit 可被 `--no-verify` 绕过；`gate.py` 靠自觉执行，无强制力 | 出现第二名开发者 / 需要强制 PR 校验时，改用 GitHub Actions 镜像仓或自托管 runner |
| **TD-9** | **Agent 不能上网**（无检索/网页读取能力）。造成的影响不是"少一个功能"，而是一整类对话场景她现在只能回避或编造：天气、新出的游戏/新番/新品、店里营业时间与价格、新闻时事、"这个东西怎么用"的具体步骤。详见下节「未来议题」 | 需要真实世界信息的问题，她要么说"我不知道"、要么被判无据而整条被门禁拦掉；P6 的 `idle_topic` 也因此只能靠"她和对方聊过的事"起头 | **P6 落地之后**（它依赖 P6 的"该不该开口"判断，现在做无处安放）；第一步只做"被问到才查" |
| **TD-10** | **UIA 调用没有超时，微信冷启动后第一次搜索型发送实测卡了 356 秒**（2026-11-13，日志空白期 23:29:46→23:35:43）。通道的重试间隔是 15 秒、熔断阈值是 3 次失败，所以一次长卡就能把队列里已生成的回复全丢掉 | "刚重启完微信它就不回话"，且日志上看不出原因（只有一行「打不开目标会话」） | 冷启动后首条群回复仍可能丢；真要修得给 UIA 调用加可中断的看门狗（`uiautomation` 的 COM 调用无法从 Python 侧打断，只能在独立线程里跑 + 设软超时后放弃并重建控件） |
| ~~**TD-11**~~ | ~~**人物关系卡里没有昵称 / 没有"别人怎么称呼他"**~~ **✅ 2026-11-23 已修**（见变更记录）。原描述有一处**错误归因**：写成「通道事件其实已经带了 `sender.display_name`，平台在写 `messages` 时丢弃」——实际是**通道从来没填**（`get_messages` 的行里没有 `nick_name`），映射层再把仅有的空值丢掉。所以修复分三段：通道按 wxid 点查 contact → 映射带出 `display_name` → 落库即学（自报/介绍/等价/显示名四路进 `person_aliases`）。仍未做的是"跨渠道合并同一个人"（persons 目前 1:1 回填） | 事故复盘只能对着 `wxid_xxx` 认人（2026-11-20 群聊复盘时按 wxid 后 8 位标人）；群里渲染只能写「成员1/成员2」；"认识谁"缺少称呼基线 | 已完成：`SpeakerNaming` 挂在接收侧、`render_history` 支持名字、`_terminal` 补观察。后续若要更准，可做"群昵称（chatroom 内的 display name）"——但那需要读群成员表，仍按敏感操作对待 |
| **TD-12** | **自发发言（`SendKind.AMBIENT`）还没有"统一账本 + 全局兜底"**（即 2026-11-23「回了两次」讨论里的 **L3**，已做 L1 轮次水位 + L2 短窗口预算，L3 未做）。现状是三处口径并存：`_PROACTIVE_REASONS`（`interest_match` / `follow_up`）与 `_AMBIENT_REASONS`（`continuation`）两份理由码集合；`count_proactive` 只数主动，自发只在**单会话**受 `ambient_burst` / `ambient_window_limit` 约束；而 `continuation` 同时仍在 `_DIRECTED_REASONS` 里，提示词侧享受"被点名必须回"的许可 | ① 自发言量随**群的数量**线性放大——主动有 `proactive_global_daily=15` 的跨会话兜底，自发没有，多进几个热闹的群就等于把"她一天开口多少次"的瓶颈交给群数；② 续话的沉默余地不在模型手里，预算一变严格就会出现"该接的没接"而日志只显示 `ambient_limit`；③ 两份理由码集合意味着以后加任何"没人点她也开口"的路径都要记得同时改两处，漏一处就回到"既不算主动也不算自发"的老坑 | **等 2026-11-23 这轮真机数据落地之后**（先看 `covered_by_turn` / `ambient_limit` 的实际命中量，再决定 ambient 要不要也纳入全局日额度、以及 `continuation` 是否退出 `_DIRECTED_REASONS`）。做的时候要动 `SendKind` 的账本口径 + 迁移（新增跨会话计数），按"一项一个提交"推进 |
| **TD-15** | **冷落（stonewall）实际不生效**：`nudge._decide_in` 用 `uow.mind.load_relationship(agent_id, channel_user_id)` 读 ``relationship_states``，而那张表**没有渠道维度、写入已冻结、实测 0 行**——所以 `relationship.is_stonewalling()` 永远拿到 `None`，"她说了暂时不想理他"不会真的生效。同一个缺口也在 `MindService.load` 的无 social 上下文回退里。真正在推进的关系在 ``social_relationships``（带 tenant/channel_type/channel_instance_id，29 行、197 次互动）。 | 被冒犯后该冷落却没冷落；日志与库都看不出问题（读到 None 是"正常"返回） | 给 `AgentMindRepository.load_relationship` 补 `tenant_id / channel_type / channel_instance_id`（或让 `nudge` 直接拿发送侧的 social 上下文），改读 ``social_relationships`` 后删掉 `relationship_states`。与"关系层统一"一起做 |
| **TD-13** | **通道 → 平台的投递没有重试，失败即丢消息**：`EventSink.emit` 在 `httpx` 超时或平台 4xx/5xx 时返回 `False`，`ChannelAgent._emit` 只打一行 WARNING 就 `popleft()`——游标照样前进，事件再也不会被投递。2026-11-24 实测丢 3 条：`投递失败：timed out` 2 次（11:10:52、13:28:21）+ `平台拒绝 status=409 body=concurrency_conflict` 1 次（11:10:57）。平台侧 `event_id` 幂等已具备，重放是安全的，**缺的只是通道这一侧的分类与重试**。 | 平台永远不知道有人说过话（模型看不到、记忆抽不到），而通道日志只有一行 WARNING，事后与"自己没收到"无法区分 | 🟡 **2026-11-25 已修代码，待真机验收**：`EmitResult` 三态（accepted/retryable/rejected）+ `ChannelAgent._pending` 待重投队列（2s 起指数退避、上限 6 次、退避封顶 60s、队列上限 200 条）；`timeout` / 408 / 409 / 425 / 429 / 5xx 重投，其余 4xx 立即丢弃并留 ERROR。进程重启仍会丢在途事件（未做磁盘缓冲），已记账 |
| **TD-14** | **真 @ 通路依赖 OCR，而 `winsdk` 根本没装**：`_send_with_mention` → vendor `at_member` → 先向输入框打字 `@` → `ScreenOCR.recognize()` 里 `from winsdk.windows.media.ocr import OcrEngine` 抛 `ModuleNotFoundError`。`winsdk` 不在 [channels/wechat_desktop/pyproject.toml](../channels/wechat_desktop/pyproject.toml) 依赖里，且是**懒加载**——"缺依赖由 preflight 拦下"对这条路径无效。更糟的是异常被归为"结果不确定"（`retryable=False` → ACK），而 `click_send` 一次都没执行，**整条回复彻底没发出去**。2026-11-24 实测：尝试 5 次（10:51、10:59、13:28、13:33、18:19）、失败 5 次、成功 0 次，对应 5 条"发送结果不确定，已 ACK"。输入框残留的 `@` 会被下一次 `input_text` 的 Ctrl+A 覆盖，不串消息（已核对），所以危害集中在"丢回复"。 | 用户看到的就是"我让她 @ 人，她 @ 不出来"，而且那 5 条回复可能一条都没送到 | 🟡 **2026-11-25 已修"保消息"，真 @ 待真机单条验证**：① `ScreenOCR.recognize` 缺 winsdk 时返回空列表（不再抛异常），并新增 `ScreenOCR.usable()` / `WeChatGUI.ocr_ready()`，`sender._send_with_mention` 在**开始之前**就问一次，不可用直接走普通文本（连 `@` 都不打，避免悬空弹层）；② `winsdk>=1.0.0b10` 写进 `channels/wechat_desktop/pyproject.toml` 并已装进通道 venv（import 验证通过）；③ preflight 新增 OCR 检查（WARNING 级：缺了照样收发，只是 @ 退化）。当天新数据：又是 6 次失败、6 条带 mentions 的回复全丢（09:29 @chiri / 09:38、09:45 @李孬蛋 / 10:06、10:09 @茶云 / 11:32 @🌠），**说明她的 @ 决策是对的，死在依赖上**。真 @ 是否真能落 `atuserlist` 仍需关微信后单条验证 |

### TD-6 详细调研结论（2026-10-30）

| 项 | 结论 | 依据 |
|---|---|---|
| 配置文件位置 | 仓库根 `.workflow/*.yml`，文件名无强制规则，可多个 | `help.gitee.com/gitee-go/get-started-in-3-steps` |
| 顶层字段 | `version / name / displayName / triggers / strategy / variables / stages` | `/gitee-go/pipeline/basic-config` |
| stage 嵌套 | `stages[]` 元素直接是 `name / displayName / strategy / trigger / executor / steps[]`，**没有 `stage:` 键**（文档示例的 `- stage:` 是笔误，以平台生成文件为准） | `gitee-go/spring-boot-maven-deploy-case:.workflow/pipeline-20221130.yml` |
| step 字段 | `step:` 必须是**插件 ID**（`build@python` / `build@maven` / `shell@agent` / `deploy@agent` …），不能自造名字；脚本用插件私有字段 `commands:`，不是 `script:` | `/gitee-go/pipeline/scheduling`、`/gitee-go/plugin/ci-build` |
| **Python 版本上限** | **2.7 / 3.6 / 3.7 / 3.8 / 3.9**，基础镜像 CentOS Linux 8.3.2011 | `/gitee-go/plugin/ci-build`（已实测抓取页面确认） |
| 自定义镜像 | 旧版 YAML **无 `image:` 字段**；新版「基于镜像的脚本执行」插件支持自定义 Docker 镜像，但属另一代产品，字段映射未验证 | `/enterprise/pipeline/plugin/image-script-run` |
| 启用方式 | **必须在网页「流水线」Tab 手动开通 + 新建流水线**；仅推 `.workflow/*.yml` 不会注册 Webhook | `/enterprise/pipeline/create`、`/enterprise/pipeline/source/trigger` |
| 免费额度 | 每仓库 200 分钟（永久）+ 个人每月 500 分钟；新版按核分 1000/月 | `/gitee-go/price`、`/enterprise/pipeline/billing` |
| 开通门槛 | 账号须绑手机号、仓库非空、有流水线权限 | `/gitee-go/get-started-in-3-steps` |

**不可行的根因**：本项目 `requires-python >= 3.12`，且唯一有验证价值的测试（17 条 schema 约束 + 9 条收事件 + 8 条 API 端到端）需要真实 PostgreSQL。Gitee Go 共享 runner 两条都不满足。

---

### 未来议题：让 Agent 自己上网（TD-9）

> 记录于 2026-11-11。**尚未排期**，只把"为什么现在做不了、做了会影响什么"先写下来，避免以后每次讨论都从零开始。

**它不是一个功能，是一类能力。** 现在至少六处设计在等它：

| 场景 | 现状（无联网） | 有联网之后 |
|---|---|---|
| 问天气 | 只能"我这边看不到天气"，或编一个（证据门禁会拦） | 查一次，给具体温度和穿衣建议 |
| 新出的游戏/新番/新品 | 她的知识停在训练截止日，说"还没玩过" | 能接住"《XX》昨晚刚上线"这类话题 |
| 店/价格/营业时间 | 编"去过"＝伪造经历（已被门禁拦过多回） | 查点评/地图类来源，说清"我查到的是" |
| 新闻/时事 | 完全回避 | 可接一句，但必须带来源与时间 |
| 具体操作步骤（"怎么用这个"） | 靠常识，不确定就说不懂 | 查官方文档后回答 |
| P6 的 `idle_topic` 起新话题 | 只能用①未完成的事 / ②话题回访 | 可多一类"查到的、和她兴趣相关的新消息" |

**它和现有多条铁律直接冲突，这几条必须先想清楚再动手**：

1. **证据门禁**（`claim_extraction._EXEMPT_RULES`）：现在"具体数字/版本/命令"被判成需要证据的陈述时，本产品**没有可查语料**，于是要么删句要么拦整条。有了联网，"依据"第一次真的存在——但必须把来源落进证据池，否则等于把门禁拆了。
2. **不许编造**：联网的失败方向必须是"查不到就说不知道"，绝不能"查不到就用模型记忆补"。这两件事在代码里必须分开，不能交给提示词。
3. **隐私**：查询串里不能出现对方的昵称、手机号、住址、聊天原话。用户说的"我家附近那家"要先经过脱敏/泛化才能出去。
4. **成本与延迟**：每次查询 ≈ 1~3 秒 + 1 次生成。只能在"被明确问到"时查，且要缓存（同一问题一天内只查一次），**绝不放进 P6 的每次扫描里**。
5. **合规与风控**：不抓微信、不抓私域、不绕过任何站点的 robots/登录墙；不把抓到的内容原样群发。

**落地雏形（等 P6 之后细化）**：`WebLookup` 一个 Port（`lookup(query) -> list[Source{title,url,text,fetched_at}]`），只读、带 TTL 缓存、来源白名单；生成侧把"查到的事实"和"模型记忆"分开注入，引用必须带出处；任何一步失败都降级为"不知道"而不是猜测。

**明确不做**：不让模型自由决定调用工具链（D5 的同一理由）、不做"她自己在网上冲浪然后主动分享"（那是最强机器指纹）、不做浏览器自动化（`wechatauto` 那套 UIA 已经够脆了，不要再维护一个爬虫）。

---

## 7. 环境相关事项

| 事项 | 状态 |
|---|---|
| **数据库已就绪** | PostgreSQL 17.11 @127.0.0.1:5433（Docker，healthy）+ Redis @6380 + pgvector 0.8.7 |
| 迁移状态 | `0001_init` → `0002` → `0003`，共 15 张表；downgrade 往返验证通过 |
| 启动命令 | `docker compose up -d`（Docker Desktop AutoStart=false，重启后需手动起） |
| Docker 出网 | DNS 污染严重，必须走镜像源 `docker.m.daocloud.io`（见 `daemon.json`） |
| 云服务器 4C4G 无法承载平台核心（DR-003） | 已记录；本地开发先行 |
| 本机 Python 3.14 为系统默认，项目锁 3.12（uv 管理） | 已处理 |
| Windows 需 `tzdata` 才能用 `ZoneInfo` | 已加入依赖 |
| Windows 重定向下 import-linter 假失败 | 已用 `scripts/lint_imports.py` 规避 |
| 云服务器 4C4G 无法承载平台核心（DR-003） | 已记录 |
| 云服务器 Docker 不可行（轻量无嵌套虚拟化） | 待用户确认实际环境 |

---

## 8. 变更记录

| 日期 | 变更 |
|---|---|
| 2026-11-25 | **表情 V2.0 收口 + 进入影子观察**。两条链路补完：①UI 收藏 `probe_sticker_favorite.py --chat filehelper --yes` 真机通过（`ok=True detail=favorited` + 回读命中），顺带修掉 `_right_click_latest_row` 调错对象（`gui` → `gui._get_uia()`）——`hasattr` 恒假让"没调过"被记成"右键不到消息"；②通道新增 `StickerCatalogRefresher`（每 60s 比对收藏表，新增即重建目录 + 后台补标，写盘后回调再重建），真机闭环 47 秒：`23:29:59 autolabel_done new=1 total=16` → `23:30:42 app.sticker_shelf_resynced count=16`，库里 16 条 `favorited` + 16 个 sticker 向量，用「你是不是生气了」检索这张新图排第 1（0.727）。**开关口径**：`NEXUS_CHANNEL_STICKER_FAVORITE_ENABLED=true`、`NEXUS_STICKER_FAVORITE_SHADOW=true`（只评分不落 UI）。影子第 1 天就查出设计问题：`taste`/`social` 未接线恒 0.5，凡是"有反应"的候选分数都是 0.665，阈值 0.6 形同虚设——已写进 V2.0 §19.3 并列为放量前置项，不在观察期内改尺子。`eval_stickers.py` 双窗口对照：30 天 `top1_share=0.456 / 24h_max=17`，7 天 `0.356 / 9`（含上线前历史）。验证：platform **1945 passed**、通道 **477 passed**、gate 6 步全绿、文档链接 193 条 0 失效 |
| 2026-11-25 | **批次 6 真机通过 + 「收完立刻能发」补链**。`probe_sticker_favorite.py --chat filehelper --yes` 一次成功：`ok=True detail=favorited` + 回读 `kFavEmoticonOrderTable` 命中（md5 `f749297e`）。第一次跑返回 `no-message：右键不到最新一条消息`——真因是 `_right_click_latest_row` 挂在 UIA 引擎（`gui._get_uia()`）上，却调在 GUI 对象上，`hasattr` 恒假，于是“没调过”被记成“右键不到”；现在能力不可用返回 `uia_not_ready`，与“最新一条不是表情”（`no-favorite-item`）分开。真机同时暴露第二个缺口：**收藏成功但发不出去**——发送目录（收藏 md5 + 面板指纹 + 标签）只在通道启动时建一次。新增 `sticker_refresh.py::StickerCatalogRefresher`：每 60 秒比对收藏表 md5，有新增即 `build_entries` 重建目录交 `sender.use_stickers`，缺标签的后台补标并**在写盘后回调再重建一次**；平台侧 `StickerShelfSync` 按 mtime 感知 → ≤2 分钟进检索。只读库、不驱动界面，上一轮打标未完不重复起线程（否则费用翻倍）。通道 **477 passed**（新 7 条守“没变不重建／有变必交／读不到不崩／V1 算未打标”），platform **1945 passed**，gate 6 步全绿 |
| 2026-11-25 | **图片标签与表情发送 V2.0（六批全做，批次 6 待真机）**。起因是「同一张表情占全库 46%」与「标签只有 4 个汉字」。查证：全库 752 条回复 158 条配图，`34bf3a4f`（标签「理直气壮」）**72 次 = 46%**；目录 8 个键只有 7 张有标签；打标脚本只取**最后一帧**且 prompt 明文禁止输出图上的字——那张图的全部信息（「你骂我也没用 因为我是吃白饭的蓝色大肥鱼」）被主动丢弃，模型只在 7 个情绪词里挑。另查到两处结构性问题：**群聊里同一个人的连发永不合并**（`select_turn` 的 `supplement` 要求"批首必须 directed"，实测鱼群「你看 / 露馅了 / [图]」三条 10 秒内被拆成三轮，纯图单独成轮去回）；**提示词与代码口径不一致**（提示词说"上一条配过就别配"、代码要求隔 3 条，一天 17 次合法选择被静默丢弃）。外部调研四条（AAAI 2019 贴纸推荐"表情替代的是一句话"、STICKERCONV 的 Intention/Query/Select + top-K、StickerInt 的"纯图回复是一等公民"、动图多帧 + VAD）后定六批：①只发表情合法化 / 图文同轮 / 禁描述图片 / 禁自评库存 / 配表情压正文 15 字 / **跨会话同张 24h ≤4**；②契约 `ImagePart.sticker_md5` + 新表 `agent_stickers`；③三帧拼图 + 结构化标签（`substitutes` 为主字段 + `scene` + `on_image_text` + VAD）+ 通道启动后台补标 + 平台 **mtime 热加载**；④向量检索 top-8（查询 = 对方的话 + 她的状态）+ 同 scene 族 ≤2 + exploration 加权，检索不可用退回清单；⑤四维评分（reaction 0.45 / taste 0.30 / novelty 0.15 / social 0.10）+ 每日 5 张 + 同族 1 张 + 冷静期 2h + **默认影子** + `sticker_history` 工具；⑥通道 `favorite_sticker`（右键最新一行 →「添加到表情」→ **回读 `kFavEmoticonOrderTable`**，无回读即失败、不重试）+ `ext.sticker_favorites` 投递。**批次 6 未真机验证，`NEXUS_CHANNEL_STICKER_FAVORITE_ENABLED` 默认关**，验收步骤见方案 §18。新增/改写单测 40 余条（`test_sticker_policy` 4、`test_reply_generation` 9、`test_response_assembly` 1、`test_auto_reply` 2、`test_sticker_shelf` 35、`test_sticker_collection` 9），迁移 `d4e5f6a7b8c9` 往返通过。方案见 [图片标签识别与发送V2.0升级](20-会话能力/图片标签识别与发送V2.0升级.md) || 2026-11-25 | **认人收口第三步：死表处置（一张概念只允许一张表）**。查证后动作分两类：① **`identity_aliases` 直接删表**（迁移 `c3d4e5f6a7b8`）——它从建表起 0 行、`grep -r IdentityAliasRow` 只剩模型定义，称呼的实际落点是 `person_aliases`（带渠道实例维度、唯一约束、读写都在用）。留着它的代价是真实的：11-24 排查"她不认识少萝"时第一反应就是去看这张"看起来才正统"的空表，而真正成因是另一处读错了 `social_names`。② **`relationship_states` 冻结写入、保留读**——它不是纯死表而是**陈旧平行存储**：回复路径总是带 social 上下文（`relationship_override`），`MindService.observe` 的写入分支从不触发（实测 0 行），而真正的 `social_relationships` 有 29 行、197 次互动在推进。删掉 `AgentMindRepository.save_relationship`（端口 + 实现 + `MindService.observe` 的写入块），并移除 `SqlSocialRepository._state` 里那段"从遗留表迁继承度"的兜底（每次新建关系白跑两条查询、永远命中不到）。模型 docstring 写清"⚠️ 不要写入 / 唯一事实源是 social_relationships"。**同时查出一个更严重的问题并记为新欠账 TD-15**：`nudge` 的冷落判断与 `MindService.load` 的回退读的正是这张空表，所以 `stonewalled_until` **实际上从不生效**——她"暂时不想理他"不会真的生效；正确修法要给这两处补 `tenant/channel_type/channel_instance_id` 并改读 `social_relationships`，属于"关系层统一"，与死表清理分开做。真库验证：迁移往返（`identity_aliases` 删→建→删）、`relationship_states` 仍 0 行、集成用例的 SQL 在事务里试跑后回滚（未污染观察数据）。测试：`test_mind_service` 把"心情+关系"改成"只推进心情，关系不在这里"，`test_mind_persistence` 三条关系往返用例合并成"遗留表只读 + 写入口必须保持删除"；platform **1884 passed**，gate 6 步全绿（集成用例未跑：会 TRUNCATE 观察数据） |
| 2026-11-25 | **认人收口第二步：熟人册改成「事件 + 可重建投影」**。`person_encounters` 保留为**接触事件**（主键含 `conversation_id`，它本来就是事件级表），新增 `person_summaries` 作为**按人聚合的投影**（PK `(tenant, instance, subject_channel_user_id)`，只存可由事件表重算的字段：首见会话/时间/原话、最后打交道时间、累计条数），排序键 `last_seen_at` 单独建索引。写入仍走事件表 upsert，之后在同一处 `refresh()` 该人的聚合——**投影刷新失败只记 WARNING，绝不阻断登记**（熟人册退化可接受，丢接触记录不可接受）。读路径由 `EncounterTracker(reader=…, projection=…)` 切换：`NEXUS_PERSON_SUMMARY_PROJECTION=false` 即回到引入投影前的现算路径（灰度/回滚用）。新增 `scripts/rebuild_person_summaries.py --check / --rebuild`：投影的价值全在可重建，所以"名单不对"从"她不认识人"降级成一个能修的数据问题——`--check` 用 `FULL OUTER JOIN` 对比事件表的 `min/max/sum`，`--rebuild` 整体重算。迁移 `b2c3d4e5f6a7` 建表时**立刻回填一次**（投影为空会让熟人册在迁移后瞬间变空）。真库验证：迁移往返（downgrade→upgrade）通过、回填 22 行、`--check` **漂移 0**、`refresh()` 连跑两次 `rebuilt_at` 前进而聚合值不变、`lookup()` 取回 283 条。测试 +4（`test_encounter_projection.py`：读投影不碰事件表 / 登记后刷新该人 / 投影失败不阻断登记 / 不注入投影时回落到事件表）；platform **1884 passed**，gate 6 步全绿。**未做**：死表处置（`identity_aliases` / `relationship_states`）、`persons` 跨渠道聚合 |
| 2026-11-25 | **认人收口第一步：「这个人是谁」只剩一个入口**。起因是用户问"人物记忆是不是一张主表关联子表"，查证后答案是否：`persons`（27 行）与 `channel_identities`（31 行）**1:1**、`persons.display_name` 全空、`identity_aliases` **0 行且全库没有写入方**；真正在用的是三套 key 并存——事实/事件挂 `identity_id`（有外键），称呼/接触/感情挂 `(tenant, instance, channel_user_id)`（**无外键**），`person_id` 空转。后果是同一问题有五条读路径（`who_is` / `people_named_in` / 熟人册 / 画像 / 证据池），各自决定查哪张表，改一处漏两处就"忽好忽坏地认人"。本次**不动表结构**，新增 `application/person_directory.py`：`PersonContext`（名字+别名+在哪认识+首见时间+事实+是否同名多解）+ `PersonDirectory` Port + `LocalPersonDirectory`（用已有端口组合，不写新 SQL）。`who_is`、补画像、证据池、熟人册全部改走它；`render_encounters` 降级成 `render_roster` 的适配器（**渲染只剩一份**）；新增 `EncounterTracker.resolve()` → `SqlPersonEncounterRepository.lookup()`：按 id 取人，不受"最近 N 个"窗口限制（很久没说话的人以前用 recent 反查不到，`who_is` 就答"不认识"）。顺带把 `scripts/probe_identity.py` 的第 [4] 步从**手写 SQL**（20 条、同一人重复 3 次、按第一次见排序）改成走生产同一份查询——探针以前是第六个口径，专供误判。真库实测：熟人册 15 人无重复、按最后打交道排序，**茶云与羊驼都在名单里**；`who_is 羊驼` 打出别名/相识/6 条事实。测试：`tests/unit/test_person_directory.py` 10 条；platform **1880 passed**，gate 6 步全绿。**未做**：`persons` 真正聚合（跨渠道合并）、死表处置（`identity_aliases` / `relationship_states`）、熟人册降级成可重建投影——见 §6 与后续排期 |
| 2026-11-25 | **一整天运行复盘后的七个修复（A/B/C 三组，用户批准全做）**。当天实际运行 08:35–11:40（约 3 小时）：491 条消息、431 次决策、54 条回复（55 段文本 + 8 个表情）、成本 ≈$0.12。**好消息**：观察任务 431 条 0 失败；`who_is` **真的被调用 20 次**（私聊 8、西安桌游 14 span、fishTest 6）；`sticker.panel_match score=0.89~0.99` 成功 7 次（§9.7 悬着的"表情 dry-run 待验收"实际跑通了）；9 条记忆候选全部 accepted、22 条 episode、`person_aliases` 22→33。**修的七件事**：① **@ 全丢（TD-14）**——6 条带 mentions 的回复全因 `No module named 'winsdk'` 被 ACK 丢弃（09:29 @chiri、09:38/09:45 @李孬蛋、10:06/10:09 @茶云、11:32 @🌠，最后一条还带着一个表情）；改为"OCR 不可用 → 直接普通文本"+ 依赖进清单 + preflight 检查 + 装 winsdk。② **熟人册被截断到 8 且按"第一次见"排序**——`person_encounters` 主键含 `conversation_id`（同一人 26 行里占 5 行），`recent()` 不去重、`first_seen_at DESC` 取 8，于是茶云/羊驼永远排不进；提示词又写"没写到的就是不知道"，她就把"表里没有"答成"我不认识他"。修成**按人聚合（min/max/sum）+ 按 `last_seen_at` 排序 + limit 15**，实测茶云、羊驼都回到名单；提示词改成"这只是最近一批，不是全部；不在这份名单里不要直接说不认识，先查再答"。③ **证据池只收发送者本人的事实**——「羊驼是谁知道吗」的答案属于羊驼、不属于提问者，于是判无据、整条删光、发一句系统话术（09:12/09:13 连续两次，用户只能重复问）。现在证据池覆盖**本人 + 本句提到的第三人的事实**，并新增 `ReplyDraft.tool_evidence`：`who_is` 等工具结果以 `doc:tool:<name>:<n>` 进池、参与核验（池内 `doc:` 本就不查库）。④ **兜底台词改人话**——`_EVIDENCE_FALLBACK` 从「这条回复里的信息我没能核实，请换个说法再告诉我。」改成「这个我一时想不起来了，你再提醒我一句？」，旧句还会被回采成"用户说的"污染下一轮。⑤ **`audit.tool_calls` 是常量 `[]`**——`_audit()` 里写死空数组，于是 who_is 实调 20 次、出站 54 条仍全记成"没查过"（11-24 的"3352 条零调用"结论有一半是它骗的）。现在 `ReplyDraft.tool_calls` 带真实调用名，审计照写。⑥ **反思 100% 未执行**——`agent_reflections` 全表 0 行；`_reflect` 在 `memory_corrections_enabled=true` 时直接 return，日志却写 `source_provenance_unavailable`（当天 366/366 全指"来源不可用"，排查方向被带偏一天）。理由码改为 `disabled_by_memory_corrections`，**是否恢复反思另议**。⑦ **日志不可读**：文件里 24949/24949 行带 ANSI 转义、96% 体积是 span（3 小时 16.19MB）；文件 handler 现在剥 ANSI，span 事件默认降 DEBUG（`NEXUS_LOG_SPAN_EVENTS=true` 可开）。另修 `invalid_value` 无样本（06 条生成失败无法归因，现在记 `reply.output_invalid` + `sample`）。测试：platform **1870 passed**、通道 **464 passed**，gate 6 步全绿。|
| 2026-11-24 | **收工复盘（21:20，代码未动，只记账）：三处新硬伤 + 一处未验收**。从通道日志 `wechatauto_logs/app_20261124.log`（5.5MB）逐项统计，不靠印象：① **「@ 不出来」的根因是 `winsdk` 没装**——`@ 发送异常 … No module named 'winsdk'` **5 次 / 成功 0 次**，每次都走 `at_member` 的 OCR 找成员，异常又被归成"结果不确定"ACK 掉，`click_send` 根本没执行，那 5 条回复彻底没发出去（记 **TD-14**；输入框残留的 `@` 会被下次 Ctrl+A 覆盖，已核对不串消息）。② **通道投递无重试 → 丢事件 3 条**：`投递失败：timed out` 2（11:10:52、13:28:21）+ `平台拒绝 409 concurrency_conflict` 1（11:10:57），`agent._emit` 收到 `False` 只 WARNING 就 `popleft`，游标照走（记 **TD-13**）。③ **图片白名单 bug 的现场证据**：`48734985746@chatroom` 今天 13:25:04 由 `allow_add` 加入 ACL（`access_policy_state` 已 `allowlist_enabled=true`、7 条），13:26 之后的 **7/10** 次 `vision_chat_not_allowlisted` 就发生在这之后——印证"采集走实时 ACL、媒体走启动时 env"。④ **表情出站今天 0 次触发**（`表情 dry-run` 记录 0 条），§9.7 记的"dry-run 待验收"仍未发生。决策侧当日分布：`no_signal` 646、`continuation_limit` 73、`covered_by_turn` 43、`ambient_limit` 6、`generation_failed:llm_unavailable` 9（第五轮 #2 已让其可重试）、`retry_exhausted` 1。**用户决定：先只记账，明天看真机再决定动哪一项。** |
| 2026-11-24 | **今日复盘的五个问题一次修完**。① **平台日志落盘**：`configure_logging` 原来**从来没被调用过**（全库只有定义），平台只打 `cmd /k` 控制台窗口——那天 9 条 `llm_unavailable` 事后连 HTTP 状态码都查不到。现在 `create_app` 里配置 `TimedRotatingFileHandler`，写 `logs/platform.log`、留 7 天、失败只退化为控制台（不影响启动）。② **工程腔不再当台词**：通道把「此会话未获准进行图片识别；图片不会发送到模型」塞进入站消息的 `system` 段，平台 `image_failure()` 取原文当 `forced_reply` 原样发出（今天说了 2 次，库里该句出现 13 次、11 次被记成"用户说的"污染上下文）。现在平台**按自己的话术回**（`IMAGE_UNAVAILABLE_REPLY`），且同会话 6 小时内只说一次；单测守住"不许出现 模型/未获准/识别"。③ **坏响应改判可重试**：`_RETRYABLE_STATUS` 只含 408/409/425/429/5xx，所以那 9 条是 **200 但 body 不合预期**（`_parse` 判 `retryable=False` → `abandon` → 永久丢弃）。现在 `_parse` 失败判可重试；并且**定向消息（@/引用/私聊）遇到非重试错误也保留一次机会**（走任务重试，`max_attempts` 兜底）——"被点名却不回"比多花两次调用糟得多。④ **白名单只剩一份**：通道里其实有两个——采集走平台下发的实时 ACL（`PolicyRefresher`），图片/语音识别却按启动时的 env（`config.whitelist`），所以"加进白名单"后采集立刻生效、识别一直说不；新增 `WechatDbSource.allowed_chats()` 并让 `ImageEventMapper` 每次判定现取。⑤ **单轮预算 + 冷却**：`turn_budget_seconds=60` 到点取消并释放 lane（回复还没进 outbox，取消安全）；模型连续失败 3 次开 60 秒冷却，冷却期内**非定向**消息直接收尾（`llm_unavailable_cooldown`），定向照旧排队——今天决策延迟峰值 24 分钟、17:00 一次排空 250 条就是这么来的。测试：`test_agent_loop` 9 条、pipeline 3 条、auto_reply 3 条、deepseek 1 条改写、channel 白名单 1 条；`tests/unit tests/contract` **1867 passed**、通道 **456 passed**，gate 6 步全绿，重启后 `logs/platform.log` 已落盘。补：测试也会走 `create_app`，文件 handler 因此自带「测试进程不落盘」守卫——修正前一次 gate 就往生产日志里写了 24 行 `testserver`／`tenant=t1` 的假数据（两种格式混在一起，真正的记录被冲散），修正后同一轮 gate 写入 `delta=0`。 |：查到根因是三条互不相通的读侧通路，没有一条是唯一事实来源**。用户反馈「问羊驼是谁她说不知道，但昨晚还记得；问少萝是谁不知道，后来问茶云又说知道」。数据侧完全正常（`person_aliases` 22 行干净、跨会话，`少萝`/`羊驼大王`/`Blue姐` 都在），坏在**读**：① **`who_is` 工具从未被执行过**——最近 **3352 条出站响应的 `audit.tool_calls` 全是空数组**。两层原因：`StableBlocks.tool_contract` **从来没被赋值**（全库只有定义与拼接两处，模型根本不知道有工具），而且 agent loop 把 `tools` 和 `json_mode` 塞进同一个请求——实测 `json_mode` 下 DeepSeek 不返回 tool_calls，还常直接返回空 content。② **「这句话提到了谁」读错了表**：`people_named_in` 查 `social_names`（5 行、其中 3 行是句子碎片「了我为啥不来」「呢」、且按会话隔离），不查 `person_aliases`。③ 私聊的熟人册只渲染**显示名**（「茶云」），而用户问的是别的叫法（「少萝」）。于是她答"知道"是上下文里碰巧有、答"不知道"是真的没入口——**前后矛盾的本质是入口不唯一**。**修法（F1–F4）**：**F1 统一索引**——`people_named_in` 改读 `person_aliases`（只读本模块表，不跨模块读 identity），并加"短叫法"匹配（前缀 ≥2 字且不少于全名一半：`羊驼`→`羊驼大王` 命中，`冬天`→`冬天的大粉丝` 不命中）；原名命中优先于短叫法（问「茶云」不会用「茶云萝莉」回话）；私聊跨会话查（`any_conversation=True`），群聊仍限本会话（R1 红线）。**同时给熟人册补上别名**——`render_encounters` 渲染成「茶云（也叫 少萝、萝莉、宝宝）」。**F2 拆开 json_mode 与 tools**——探索轮 `json_mode=False + tools`，收尾轮回到 `json_mode=True`；新增"空正文 + 零 tool_calls = 模型没吃到工具"的识别，退回纯 JSON 单轮（否则上游会判 `empty_completion` 反复重试）。**F3 把工具契约写进稳定前缀**（`prompt.TOOL_CONTRACT`）：「被问到某人的事必须先 `who_is` 再答，包括你觉得不认识的称呼」。**F4 观察任务改用分钟级退避**——`ENHANCEMENT_MAX_ATTEMPTS=6` + `ENHANCEMENT_RETRY_AFTER=10min`（今天一次约 20 分钟的模型抖动里，104 条 observe 按 2s/4s/8s 三次全废，那段时间认识的人一个都没记住；而观察失败没有任何用户可见的替代品）。**实测闭环**：同一个 `MemoryAgentLoop` 打真实 DeepSeek、prompt 带上 TOOL_CONTRACT 后，模型**真的调了** `who_is({"alias":"少萝"})` 并据此答出「少萝就是茶云……2026-11-17」；生产库上 `少萝/羊驼/茶云/孬蛋/洋哥` 现在都能解析到人，`冬天好冷`/`今天吃什么` 不误命中。新增 `scripts/probe_identity.py`（`--chat/--ask` 打印整条链路、`--audit` 统计 `tool_calls`，防"改了半年其实没生效"）、`tests/unit/test_agent_loop.py`（7 条）、`tests/integration/test_named_people_isolated.py`（7 条）、`test_encounters` 2 条、`test_persistent_scheduler` 2 条。`tests/unit tests/contract` **1856 passed**，gate 6 步全绿。 |
| 2026-11-24 | **"她忽好忽坏地认人"：查到根因是三条互不相通的读侧通路，没有一条是唯一事实来源**。用户反馈「问羊驼是谁她说不知道，但昨晚还记得；问少萝是谁不知道，后来问茶云又说知道」。数据侧完全正常（`person_aliases` 22 行干净、跨会话，`少萝`/`羊驼大王`/`Blue姐` 都在），坏在**读**：① **`who_is` 工具从未被执行过**——最近 **3352 条出站响应的 `audit.tool_calls` 全是空数组**。两层原因：`StableBlocks.tool_contract` **从来没被赋值**（全库只有定义与拼接两处，模型根本不知道有工具），而且 agent loop 把 `tools` 和 `json_mode` 塞进同一个请求——实测 `json_mode` 下 DeepSeek 不返回 tool_calls，还常直接返回空 content。② **「这句话提到了谁」读错了表**：`people_named_in` 查 `social_names`（5 行、其中 3 行是句子碎片「了我为啥不来」「呢」、且按会话隔离），不查 `person_aliases`。③ 私聊的熟人册只渲染**显示名**（「茶云」），而用户问的是别的叫法（「少萝」）。于是她答"知道"是上下文里碰巧有、答"不知道"是真的没入口——**前后矛盾的本质是入口不唯一**。**修法（F1–F4）**：**F1 统一索引**——`people_named_in` 改读 `person_aliases`（只读本模块表，不跨模块读 identity），并加"短叫法"匹配（前缀 ≥2 字且不少于全名一半：`羊驼`→`羊驼大王` 命中，`冬天`→`冬天的大粉丝` 不命中）；原名命中优先于短叫法（问「茶云」不会用「茶云萝莉」回话）；私聊跨会话查（`any_conversation=True`），群聊仍限本会话（R1 红线）。**同时给熟人册补上别名**——`render_encounters` 渲染成「茶云（也叫 少萝、萝莉、宝宝）」。**F2 拆开 json_mode 与 tools**——探索轮 `json_mode=False + tools`，收尾轮回到 `json_mode=True`；新增"空正文 + 零 tool_calls = 模型没吃到工具"的识别，退回纯 JSON 单轮（否则上游会判 `empty_completion` 反复重试）。**F3 把工具契约写进稳定前缀**（`prompt.TOOL_CONTRACT`）：「被问到某人的事必须先 `who_is` 再答，包括你觉得不认识的称呼」。**F4 观察任务改用分钟级退避**——`ENHANCEMENT_MAX_ATTEMPTS=6` + `ENHANCEMENT_RETRY_AFTER=10min`（今天一次约 20 分钟的模型抖动里，104 条 observe 按 2s/4s/8s 三次全废，那段时间认识的人一个都没记住；而观察失败没有任何用户可见的替代品）。**实测闭环**：同一个 `MemoryAgentLoop` 打真实 DeepSeek、prompt 带上 TOOL_CONTRACT 后，模型**真的调了** `who_is({"alias":"少萝"})` 并据此答出「少萝就是茶云……2026-11-17」；生产库上 `少萝/羊驼/茶云/孬蛋/洋哥` 现在都能解析到人，`冬天好冷`/`今天吃什么` 不误命中。新增 `scripts/probe_identity.py`（`--chat/--ask` 打印整条链路、`--audit` 统计 `tool_calls`，防"改了半年其实没生效"）、`tests/unit/test_agent_loop.py`（7 条）、`tests/integration/test_named_people_isolated.py`（7 条）、`test_encounters` 2 条、`test_persistent_scheduler` 2 条。`tests/unit tests/contract` **1856 passed**，gate 6 步全绿。 |
| 2026-11-24 | **今天（第二个整天）运行复盘：两个新机制确认生效，另有一批新问题**。`covered_by_turn` **39 次**、`ambient_limit` **6 次**——精确核对"下一条回复的触发消息在上一条**送达前**到达"的情况全天才 4 例且全部合法（引用她／@ 她／私聊／图片未授权提示），**"回两次"已解决**；"我没权限/我是程序"今天一次都没出现。新问题：① **工程腔被当台词说了 2 次**——通道把「此会话未获准进行图片识别；图片不会发送到模型」塞进入站消息的 `system` 段，平台 `image_failure()` 取原文当 `forced_reply` 原样发出（库里该句出现 13 次，11 次被记成用户说的，污染上下文）；② **白名单加了图片识别仍不放行**（13:25 确认加入，13:26–14:55 仍产生 11 条未获准提示，疑似平台/通道两份名单）；③ **9 条 `generation_failed:llm_unavailable` 被永久丢弃**（16:49–17:09 模型 4xx 被 `llm_deepseek` 判不可重试 → `abandon`），其中两条是明确 @ 她的；④ **136 个任务失败**（105 `observe_turn` / 30 `observe_message` / 16 `reply`），自愈跑了 135 次但都撞在同一故障窗口；⑤ 决策延迟峰值 24 分钟（lane 被生成长时间占住）；⑥ **平台日志不落盘**（只有通道有日志文件），4xx 状态码只能靠 DB 反推。已修 ③(部分)/④ 见上一条；① ② ⑥ 待办。 |
| 2026-11-23 | **真 @ 人：从契约到通道补出整条通路（默认关，等真机单条验证）**。用户反馈「我让她 @ 出来她认识的人，但是她 @ 不出来」并怀疑认错人。查证后排除了这个怀疑：`person_aliases` 22 行全部指向有真实消息史、显示名对得上的 wxid（孬蛋/洋哥/蛋哥/松洋师傅 → `wxid_vjxd2y9f…` = 李孬蛋，428 条消息），21:57 她自己答的别名链也是对的。**真正缺的是输出通路，整条都不存在**：① `canonical-response.schema.json` 的正文只有 `parts[].text`，全库没有 outbound `mentions`；② 通道靠剪贴板粘贴，而微信的真提及是消息上的 **`atuserlist`**，由客户端在"选中成员"时写入——正文里拼一个「@李孬蛋」只是纯文本，被 @ 的人**收不到提醒**（她自己说过两次：「我打"李孬蛋"就是个名字，没点蓝的那种@」「我@不出真人来」）；③ 群成员/群昵称平台侧没有（`group_members` 按风控决定不建），她连"他在不在这个群"都不知道。副作用比 @ 不出来更伤：21:51 先答「能艾特，要我把他叫出来吗」，被追五次后改口「我艾特不了人，**手没这权限**」——空头承诺 + 用"权限"解释自己是程序。**做法（五段闭环）**：**契约**新增 `mentions: [{channel_user_id, display_name?}]`（只给身份，不给正文写法；`gen_contracts.py` 已重跑，drift 通过）；**决策**生成协议加 `"mention": "<名字>"`（照 `quote` 的既有形状），只接受**本会话说过话且有名字**的人（`_speaker_names` 已经在算），代码按名单把名字**解析成身份**（`_resolve_mention`：精确→唯一前缀，同名两人一律不 @），解析不成就只丢 @、**回复照发**；**提示词**按"有没有名单"分岔——有就给可 @ 名单并要求正文与 mention 说同一件事，没有就明确写「你 @ 不到人，不许说自己 @ 了谁、不许答应我把他叫出来，也不要用"没有权限/我只是程序"解释」；**通道**新增 `members.GroupMembers`（`chat_room`+`chatroom_member`+`contact` 点查一个群、60 秒 TTL）解析"这个群里显示成什么名字"（备注优先），`UiaSender._send_with_mention` 走 vendor 的 `at_member`（输入 `@` → 成员弹层 → 选中 → 正文 → 发送），目标不在群成员表就**退回普通文本**；**验证**发完回读她那条消息的 `atuserlist` 是否含目标 wxid——这是"真 @ 成功"的唯一硬证据（界面上看不出区别），对不上只记 WARNING 且**不可重试**（重试就是发两遍）。开关 `NEXUS_MENTION_ENABLED` **默认 false**：这条路径要驱动界面点击，必须先关微信→单条→库里验 `atuserlist`。测试新增 `tests/unit/test_reply_mentions.py`（10 条：解析/歧义/协议字段/提示词两档）、`channels/.../tests/test_mentions.py`（10 条：成员表/降级/异常不重试/atuserlist 校验/契约解析）、`test_response_assembly.py` 3 条（身份而非文本、缺名字合法）；平台 `tests/unit tests/contract` **1842 passed**，通道 **452 passed**，`gate.py` 6 步全绿。 |
| 2026-11-23 | **"她为什么回了两次"：把「轮」补成系统里的一等概念（L1 轮次水位）+ 自发发言单独记账（L2 短窗口预算）**。用户在群里看到她对两张图各评一句、间隔 24 秒，问「为什么这次回了两次？很多余」，并明确否决"按消息类型过滤"这类补丁："有没有标准解决办法"。查证后是三个结构性缺口，逐条都有实证：① **没有「轮」**——原子是"一条未决策的消息"，`find_pending` 只问"这条有没有 `chat_actions` 行"。实测消息 `24501`（21:49:13）在她 21:49:20 那条回复**之前**就到了，仍被当成新一轮，21:49:31 又决策一次（同日同类 6 条）；② **连说上限按"人"算不按"会话"算**——`derive_turn_context` 在 partner 变化时把 `consecutive_agent_replies` 清零，群里 4 个人 = 4 份"3 连轮"预算；③ **`continuation` 两头占**——它在 `_DIRECTED_REASONS` 里（享受"被点名必须回"的许可），却不在 `_PROACTIVE_REASONS` 里（不占主动额度），于是这条路径既不能沉默、也没有任何额度；平台侧只有小时/天配额（群 150/500，抓不住"两分钟六条"），通道侧只有 `per_minute=8`，正好都漏掉这个尺度。**L1 轮次水位**：新增 `SendLedgerQuery.last_agent_speech_at`（读 `social_deliveries.delivered_at`，**送达**时刻而非决策时刻——两者差几十秒，而"她在打字期间到达的消息"恰好落在这段），`AutoReplyWorker._covered_by_turn` 把"她上一次开口之前到达的非定向群消息"判为已被上一轮覆盖，写 `chat_actions(kind='no_reply', reason_code='covered_by_turn')` 留痕后收尾，**放在确定性拦截（遗忘/承诺/群控）之后**；定向消息（@ / 引用）与**私聊**不受水位限制（"她刚说完就听不见有人叫她"是另一个方向的 bug）。**L2 自发预算**：`SendKind` 新增 `AMBIENT`（`continuation` 归此类），`SendQuotaConfig` 新增 `ambient_burst=1/60 秒` 与 `ambient_window_limit=3/10 分钟` 两层窗口，`decide()` 里先照旧过小时/天上限；只数自发那几条——被 @ 的不占这份预算，否则"三个人同时问我"会变成"只能回一个"；新增审计码 `AMBIENT_LIMIT`（与 `PROACTIVE_SUPPRESSED` 分开，因为一个要调"每分钟间隔"、一个要调"每天几次"，混在一起调参会得出相反结论）。新增 `tests/integration/test_turn_watermark_isolated.py`（3 条，真库验"水位是送达时刻/未送达不算/不跨会话"）、`test_send_ledger_quota.py` 把 `continuation` 的断言改成 `AMBIENT`、`test_send_quota.py` 6 条窗口用例、`test_auto_reply.py` 6 条（覆盖收尾 / 定向不受限 / 私聊不受限 / 水位读失败仍回 / 积压不折叠 / 续话受一分钟约束）。`tests/unit tests/contract` **1829 passed**，两个集成文件 12 项全过，`gate.py` 6 步全绿，mypy 296 文件。**L3（自发/主动统一入账 + 跨会话兜底）本轮未做，已记为 TD-12**。 |
| 2026-11-23 | **语音出站：决策侧 + 全链路代码就绪，真机未发**。微信没有「提交一段新语音」的接口（`ForwardVoiceMessage` 只是把 SILK 当文件转发），唯一可行路径是 `TTS → CABLE Input → CABLE Output 当默认麦克风 → 长按「按住说话」`。本轮把它拆成两半：**平台**新增 `domain/voice_policy.py`（纯函数，五条判据：仅私聊 / 2~60 字 / 静默时段 / 代码与网址不念 / **按消息 id 稳定哈希采样**，默认 35%），判定通过后在 `ext.voice` 下发——放在 `ext` 而不是 `content_parts`，因为契约的 `voice` 段需要已上传的 `media_ref`，而音频是通道现场合成的；**通道**新增 `wav.py`（流式 WAV 的 `data` 长度是 `0x7FFFFFC0` 占位值，按头部算会得到 24 小时，必须按实际字节算）、`audio_win.py`（winmm ctypes：只播到指定设备、绝不改默认播放设备、可回环录音）、`tts.py`（CosyVoice2，音色必须写 `模型:音色`，只写 `anna` 会 400）、`voice_out.py`（合成 → 回环 → 定位按钮 → 长按播放 → **按 `sort_seq` 水位线回采 `local_type=34`**），以及 `consumer.py` 的路由与**降级**（任何不成功都退回文字；只有"已按下去但没回采到"判 `voice_unconfirmed` 且**不可重试**）。长按走新增的 `gui.wx_press_hold`：鼠标按下与松开之间跑回调，**不发任何键盘事件**（右 Alt 只是那颗按钮的快捷键）。**本机实测（不碰微信界面）**：真实合成 3.36s/24kHz；回环两次对比——系统默认麦克风 rms **0.0017**（静音）、直接录 CABLE Output rms **0.0249**（通），说明线缆正常而默认麦克风还没设成 CABLE Output。顺带修掉一个只有真机才会发现的坑：MME 把设备名**截断到 31 个字符**（`CABLE Input (VB-Audio Virtual`），所以匹配改成别名表；以及 `WAVEOUTCAPSW` 的字段顺序（`szPname` 在 `vDriverVersion` 之后），写错的症状是设备名整体左移一个字符而 `sizeof` 仍为 84。**没有按过按钮、没有发出任何语音**；`probe_voice_out.py` 提供 status/say/loopback/dry/send 五个子命令，真发需人工值守且先把默认麦克风设成 CABLE Output。`tests/unit tests/contract` **1811 passed**（新增 9 条 voice_policy 用例）、通道 **441 passed**（新增 16 条）；两处 ruff/format 干净，平台 mypy 295 文件、import-linter 15 契约通过。详见 [P3-R2 §49](20-会话能力/全渠道智能会话Agent平台_图片识别与原生收藏表情实施方案_P3-R2.md#49-语音出站实现记录2026-11-23代码就绪真机未发)。 |
| 2026-11-23 | **认人上线后的两处误抽（历史回填时抓到的）**。把 30 天历史按新规则过了一遍，`self_aliases` 抽出「你的主人」「急性子」「打联盟」「去呢」「通宵打LOL上分的」「啥时候」六类垃圾——它们**和真称呼在字面上完全同形**：① 「叫我X」在中文里同时是"（他）叫我去X"（「兄弟天天叫我打联盟」「不是你叫我通宵打LOL上分的」）；② 「我是X」同时是谓语/身份描述（「我是你的主人」「我是急性子」「我是肥鱼不是小猪」）。修法三条：**「叫我X」只在整句就是命名时无条件收**（`叫我8号` / `以后大家叫我老鹅` / `就叫我小明就行`），句子中间的一律要求**旁证**——与 `channel_identities.display_name` 互相包含；**「我是X」也只收有旁证的**；名字边界补上「不/没/别/才/又/再/还/吧啊呀哦嘛哈」，`_NOT_A_NAME_CONTAINS` 补「啥/时候」，并剥掉开头的第二人称（`这位是你洋哥` → `洋哥`）。重跑历史：56 条命中里正确的是 `孬蛋/蛋哥/洋哥/松洋师傅/8号/老鹅/羊驼大王/Blue姐/萝莉·少萝·宝宝`，噪声归零（残留一条 `茶云萝莉`，但它绑的是对的人）。新增 `scripts/backfill_aliases.py`：把历史消息按**同一套纯函数**过一遍并落库（`--dry-run`/`--out` 先看命中的是什么），已对生产库执行，`person_aliases` 从 0 行到 **19 行**，少萝/Blue/孬蛋/洋哥 现在都能反查到人。 |
| 2026-11-23 | **一条失败的观察任务会把整个会话永久冻住（重启后现场发现）**。19:26 查队列时西安桌游群有 **92 条 chat 任务堆在 pending**、18:38 之后一条都没决策。根因不在模型：领 chat 任务的 SQL 有一道 fail-closed 屏障（同会话存在 `pending/retry_wait/leased/failed/expired` 的观察任务就不许领 chat），而 `failed` 是终态、**没有任何自动恢复路径**——一条 `observe_turn`（`57171225270@chatroom:24250`）重试耗尽就把这个群冻结了，日志里只有一行 WARNING。修法（用户拍板"有限次自动恢复"）：`conversation_tasks.auto_recovered_at`（迁移 `a7b8c9d0e1f2`，含 downgrade 往返）+ 调度器每 30 秒扫一次"会话有 chat backlog 且存在未恢复过的失败观察任务"并重排它们 + 屏障改为只认「在跑」和「尚未自动恢复过的失败」。语义变成：失败一次 → 自动再试一次；再失败 → **观察丢失但会话继续运转**（宁可少记一次，也不让整个群停摆）。已用 `/internal/tasks/{id}/retry` 手工解开现场（重排后 47 条超时消息落 `task_expired`、14 条 `proactive_suppressed`，**没有回复风暴**）。`tests/integration/test_task_queue_isolated.py` 50 项全过（新增"恢复一次后停止阻塞"用例），`tests/unit` 新增 2 条（每拍先恢复、恢复失败不影响本拍）；`tests/unit tests/contract` **1799 passed**，gate 6 步全绿。 |
| 2026-11-23 | **认人：把"谁是谁"从三处断点补齐（修 TD-11）**。用户反馈「不知道谁是谁，介绍过的人不认识」。查证后是**三个独立断点**，任一处都足以让她永远认不出人：① **通道从来没上报过昵称**——`get_messages` 的行里没有 `nick_name`，`source._to_raw` 取 `row.get("nick_name")` 恒为空，全库 `inbound_events.sender.display_name` 非空行数 **0**、`channel_identities.display_name` 28 行**全 NULL**（TD-11 原写"事件已带、平台丢弃"，是错的：通道就没填）；② **平台三层都丢**——`interface/mapping.to_command` 只取 `channel_user_id`，`auto_reply._observe` 不传 `display_name`，`render_history` 只有 `成员N`；③ **介绍本身学不会**——`person_aliases` 建表以来 **0 行**：`domain/alias.py` 缺"这是X/称之为X/我是X"，只认"这位就是X/叫他X"，而真机介绍全是"我是松洋，你也可以叫我孬蛋""这是萝莉 你可以叫他少萝"这种夹在长句里的；`equivalent_pairs` 还把"补录就是Blue的谐音"抽成别名对。**修法**：通道按 wxid **点查一行** `contact`（`db.get_nickname`，按人缓存）填 `sender_name`——不是枚举群成员，不在反风控清单上；映射层把 `sender.display_name` 带到应用层；新增 `application/naming.py::SpeakerNaming` 挂在 **`ReceiveEventHandler` 提交之后**（认人跟落库走，不跟回复走——今天 1602 条里她只回了 106 条，那条介绍恰好赶上 `retry_exhausted`）；`domain/alias.py` 补齐 `这是X/称之为X/我是X/叫我X` 并加"疑问句/谐音解释/单字/动词开头不是名字"的门槛，新增 `self_aliases()` 把自报绑到**说话人自己**（与"介绍别人"分开）；`render_history/addressed_label/speakers_label/render_turn` 支持 `names`，有名字用名字、同名两人写 `名字(成员N)`、未知名才退回 `成员N`；`SqlTaskRepository._terminal` 在 **chat 任务 FAILED/EXPIRED** 时补一个 `observe_message` 观察任务（幂等）——生成失败不再等于这条消息没发生过。另新增两个一次性工具：`channels/.../export_contact_names.py`（通道 venv 读本地库）+ `scripts/backfill_display_names.py`（平台 venv 写库），已对生产库回填 **27/28**（茶云/Blue/李孬蛋/羊驼大王 全部对上），并用真实 12 条群历史验证渲染结果从 `成员1..4` 变成 `心煤/Blue/羊驼大王/传家宝`。`tests/unit tests/contract` **1797 passed**；`gate.py` 6 步全绿。**待用户重启平台与通道生效**（两个进程都要重启：通道改的是采集侧）。 |
| 2026-11-22 | **L4 表情：把"被点单"拆成"点单／抱怨"，约束建在选择集上**。事故同一天的第二个症状是"发图片还是老发重复的"，真库对得上：用户说「换一张 这张你发的太多了」之后 **2 分钟又收到同一张**。三处成因：① 旧的布尔 `is_sticker_request` 把抱怨判成**点单**，而点单分支恰恰**放开**同张频率闸并告诉模型"哪张都行，包括你今天用过的"——用户要的是"别的"，系统给的是"同一张"；② 提示词给的是**全量目录**（冷却中的也在），模型挑完被代码静默丢弃，于是它替这次拦截编理由（「我这就这点库存」「发了发了」）；③ 提示词看进程内缓存、闸门查 `outbox`，两边的"最近"不一致。修法：`domain/sticker_policy.py` 新增三分类 `sticker_ask()`（`ORDER` 要一张必须发／`COMPLAINT` 嫌重复必须发**且必须换**／`NONE` 照旧受闸），`COMPLAINT` **优先**于 `ORDER`（抱怨里通常也带"发/换"字样）；新增 `blocked_ids()` 与 `least_recently_used()`，`reply.py` 在**拼 Prompt 之前**把冷却中的编号从候选里剔除（排空时改说"这一轮别挑"，不是给空目录）；被点单/被嫌重复的轮次里模型仍挑到被排掉的编号（或干脆没挑）时，用 `least_recently_used` 换成**最久没用过**的那张并记 `reply.sticker_substituted`，`COMPLAINT` 额外排除刚发那张（隔了 6 分钟闸已放行，但用户刚说过"这张发太多了"）；普通轮次仍**只拒换不换**（表情是这句话的情绪，乱换等于发错情绪），但记 `reply.sticker_dropped`，不再静默。提示词的"最近配过"改与闸门同一份数据源（`_recent_sticker_uses`，查 `outbox`）。`_COMPLAINT` 只认"张"：`换个话题` 不会被误判成表情请求（有单测守）。`tests/unit` 新增 12 条领域用例 + 4 条生成器用例；`tests/unit tests/contract` 全绿，ruff/format、mypy 289 files、import-linter 15 contracts 通过。**eval 如实记录**：`scripts/eval_reply.py --synthetic-only` 连跑三次都报 `missed_rate=0.1148` 左右（门槛 0.05）**未达标**；逐条核对确认 `missed` 集合与 `error` 集合**完全相同**（6~7 条 `LlmUnavailableError`，且都集中在整批的**尾部** `d46`~`d51`），把这几条**单独重跑 7/7 全部成功**——是 79 条快速连打把供应商配额打满的限流，不是本次改动；54 条无错误的 `must_reply` 全部有回复，`false_reply_rate` / `overreach_rate` / `degenerate_rate` 均为 0。**没有把它算成通过**。 |
| 2026-11-22 | **L3 会话级合并：影子模式上线（只观测）**。事故的根因是任务模型本身——每条消息一个任务、按 `occurred_at` 升序串行，入站快于消化就无界积压。标准解法是**水平触发（只关心会话当前状态）+ 合并/conflation（同一会话只挑一个轮次，其余明确留痕）**。本轮落地纯函数 `domain/turn_plan.py::plan_turn`：① 新鲜的硬指向最优先且取最早一条（"我问了要回"不能被后来的闲聊饿死，先问先答）；② 没人点她只接最新一段；③ 全部过期就 `ALL_STALE`（逐条留痕，"决定不接"与"没看见"必须分得开）；④ 同一发言人的连续补充并进同批、上限 `merge_max_messages`，超出的落 `supersede_ids`——**`include` 与 `supersede` 永不相交**（`TurnPlan.__post_init__` 强校验）。窗口常量 `FRESH_DIRECTED_WINDOW=180s` / `FRESH_AMBIENT_WINDOW=90s`。**影子接线**：`AutoReplyConfig.reconcile_shadow`（默认 **true**，`NEXUS_RECONCILE_SHADOW`）在每次决策后多读一次快照并打一行 `reply.reconcile_shadow`，字段含 `same_target` / `superseded` / `superseded_directed` / `would_supersede_actual` / 两个年龄；**失败只 warning，绝不影响主流程**（有单测注入"快照查询炸了"验证照常回复）。配套 `scripts/probe_reconcile_shadow.py`（只读离线模拟，用同一纯函数）。**事故窗口实测模拟**：236 条消息 → **93 个 turn 槽位**（现为 236 次独立决策）、supersede 143 条、**`superseded_directed = 0`**、目标年龄 p50 **2s** / p90 **13s** / max 18s（现为 4~9 分钟）。`tests/unit tests/contract` **1738 passed**（新增 12 条 turn_plan 用例 + 1 条影子失败隔离）。 |
| 2026-11-22 | **L2 地址识别：一条 @ 只授权一条后续，且必须发生在提问之后**。事故里 46 分钟有 **21 条**群消息被判成 `direct_question`（必回），回放逐条对：绝大多数不是在对她说话。两处判定错误都在"提权"这一步：① **没有校验时间方向**——`active_pending_questions` 只判 `now - asked_at <= 窗口`，而积压把决策推到 5~9 分钟后，于是 09:28 发出的消息被 09:32 的 @ 点亮；② **一条 @ 一路授权**——同一个人接着说一句又一句，每句都被提升成必回。修法：`PendingQuestion` 新增 `consumed_by`（反序列化缺省 `None`，**旧状态不需要迁移**）；`active_pending_questions(channel_user_id, at, window)` 同时要求 `asked_at <= at <= asked_at + window` 与"没被用掉"；新增 `ObligationConsumed` 变更把"用掉"与"已回答"分开——这一轮即使没发出去（门禁/预算/模型判沉默）也要落库，否则同一条 @ 会继续授权后面每一句话；提权窗口从 10 分钟（`TURN_OBLIGATION_WINDOW`，它管的是轮次）改为独立的 **`DIRECTED_FOLLOWUP_WINDOW=180s`**（它管的是准入，两件事混用正是这次事故的成因）。`_advance` 里统计"这条回复答掉了哪些提问"改看原表，不再依赖被过滤后的列表。**真数据回放**：同一批 262 条消息，旧规则提升 **21** 条，新规则提升 **7** 条，且剩下的每一条都紧跟在一次真实的 @ 之后。新增 5 条领域用例（时间方向 / 窗口边界 / 一次性 / 幂等与序列化 / 旧状态兼容）+ 2 条用例层不变量（提问之前的消息不提权、第二次补充不再提权且"用掉"必须落库）。`tests/unit tests/contract` **1725 passed**。 |
| 2026-11-22 | **测试基建：把三处"假红"从集成测试里拔掉**（都是本机 `.env` / 旧语义造成的，与业务代码无关，但会挡住 `gate.py`）。① `test_api_end_to_end` / `test_replies_api` 的测试客户端现在带 `Authorization: Bearer <本机令牌>`——`.env` 配了 `NEXUS_INTERNAL_API_TOKEN` 时 `/internal/*` 一律要求鉴权，不带就是 14 条 `assert 401 == 200`，失败信息与"鉴权"毫无关联。② `test_mind_persistence` / `test_preference_persistence` 的 `TRUNCATE` 补 `CASCADE`：`agent_preference_sources`、`agent_reflection_sources` 有外键指回它们，不带 CASCADE 时 Postgres 直接拒绝（即使表是空的）；这两张表是 c0/d1 迁移之后才有的，**测试库一直没迁移到 head 所以从没暴露过**（本轮顺手把 `nexus_test` 从 `5e21a18b5ab8` 迁到 head，才发现）。③ `test_mind_persistence::test_reflection_is_scoped_per_person` 改成 `assert not other`：`recent()` 返回 `Sequence`，空集是 `()`，写 `== []` 会让这条**永远失败**且失败信息只有 `() == []`。**剩余 9 条仍红且确认为既有问题，未在本轮处理**：5 条 `test_replies_api` 因本机 `.env` 配了所有者而判 `access_policy_not_ready`（`ASGITransport` 不跑 lifespan，准入未 bootstrap）；3 条 `test_memory_persistence` + 1 条 `test_schema_constraints` 断言的是 F1 之前"集合并集成一行 / 同谓词只许一条 ACTIVE"的旧语义。 |
| 2026-11-22 | **回复链路健康度探针（第 0 步：只观测，不改行为）**。2026-11-20 那场"群里一直往上回复历史消息"复盘时，要靠手工 join 四张表才能回答"她决策时有多迟／回的是不是几分钟前的旧消息／同一张表情有没有连发"，说明**这套系统此前没有一个能自己说出这三个数字的地方**。本轮新增 `ObservabilityService.reply_health(tenant_id, hours, now=None)` 与只读路由 `GET /internal/replies/health`：① 决策延迟 = `chat_actions.occurred_at - messages.occurred_at` 的 p50/p95/p99/max，并统计超过 120 秒的"陈旧决策"占比（排除 `merged_into:`，合并成员与批尾同时决策，计入会让分布偏斜）；② 最慢会话 Top-5（按 p95）；③ 表情重复：同一会话内同一 md5 在 1 小时内第 3 次、或与上一次间隔不足 5 分钟（判据与 `sticker_policy.admits` 同源，所以它同时是"闸门有没有生效"的证据）。配套 `scripts/probe_chat_health.py`（只读、默认 ASCII 摘要、`--out` 写 UTF-8 全量）。**真库实测 72 小时基线**：决策延迟 p50 **236s** / p95 **644s** / max **721s**，陈旧比例 **59%（158/268）**，最慢会话 `57171225270@chatroom` p95 **669s**（n=193，即事故群）；表情 8 次里 1 次"同一张 1 小时第 3 次"、1 次"间隔不足 5 分钟"——三项全部与事故当天的现场记录吻合。顺带修掉一个**早已失效的测试**：`test_observability.py` 把 `NOW` 写死成 `2026-10-31`，而 `stats()` 用 `datetime.now()` 减 7 天，窗口一滑过去就有两条用例静默变红（失败信息只有 `assert []`，看不出是日期问题），改为相对当前时间。`tests/unit tests/contract` 全绿，`test_observability.py` 集成 11 条全过。**这一步不改变任何回复行为**，只为后续「新鲜度预算 / 地址识别 / 会话合并」提供可对比的基线。 |
| 2026-11-22 | **第 1 步（止血）：把拟人延迟与去抖等待移出"不说话的路径"**。第 0/1 步观测发现事故成因与最初判断相反——她回的对象 53 条里 49 条是 **directed**（必回），但它们在单会话串行队列里躺了 4~9 分钟：40 分钟 239 次决策中 **122 条最终不讲话却每条仍占用 lane 11.3 秒**（p90 20 秒）。两处修正：① **拟人延迟搬到 `ReplyPipeline`**，只在 `should_reply` 为真之后、生成之前付——它的观察者是"收到回复的人"，"决定不接"的路径上没人能看到它，白等只是占住 lane；`AutoReplyWorker` 不再自己睡（旧测试改为断言"worker 不再为空转等延迟"）。② **去抖等待的对象从"这个会话安静"改成"这个人说完"**：合并规则本来就只接纳同一发送者的补充，批尾之后若全是别人在说话就立即结束等待（`_same_speaker_stopped`）；没人再说话时照旧等（对方可能在打字）。忙碌群里 tail 永不安静，旧逻辑每个决策都等到 `merge_max_wait=20s`，这正是 p90=20s 的来源。配置侧：延迟区间只从 settings 读一次，同时喂给 pipeline（执行）与 `AutoReplyConfig`（校验），避免两处漂移。新增 2 条流水线用例（延迟在生成之前且只付一次／判为不接时不付延迟也不调模型），`tests/unit` **1718 passed**。**注意**：本轮同时把 W5 文档 §5.1/§5.3 的等待逻辑按新行为改写，并记录两处错误版本的成因。 |
| 2026-11-22 | 探针新增两段离线分析：① **freshness**——按 `directed`/`ambient` 分离，把"消息多旧才被写出"与"含打字时长后的**预计送达年龄**"一起算（`TYPING_SPEED_CPS=4`、切换开销 10s）。真库 72 小时结果：`directed` n=49 **写入年龄 p50 251s / p90 542s**，`ambient` n=4 只有 22s。结论是**回的对象几乎全是必回消息，而它们在队列里躺了 4~9 分钟**——此时若按计划上 180 秒预算，会**砍掉 51% 的必回回复**，等于把"回得晚"换成"问了不回"。② **fast path**——事故窗口内每条消息占用单会话串行 lane **p50 11.3s / p90 20s**，其中 122/239 条是明确不讲话的决策，它们**没有任何观察者能看到拟人延迟**，纯粹在占 lane。据此把实现拆成两半：`ParticipationPolicy.early_reject()`（把"不等待、不聚合就能定论的不接"抽成单一顺序，`decide()` 复用，两边不可能漂移）+ `FAST_REJECT_REASONS` 闭集（运行时与离线探针共用同一份清单）。**本轮不接线、不改时序**：`early_reject` 尚未进运行路径，`think_delay` 仍在 worker 开头。新增 3 条单测（矩阵一致性、闭集、兴趣/指向留给完整流程）。`tests/unit tests/contract` **1716 passed**。下一步需要单独拍板的是「把拟人延迟挪到"确定要说话之后"」——它才是积压的真正杠杆，而预算必须等积压消除后再定阈值。 |
| 2026-11-19 | **微信原生语音出站预研（未交付）**。确认现有微信 vendor 没有“发送新语音”接口，`ForwardVoiceMessage` 只会把已有 SILK 作为**文件**转发。公开案例提供的可行方向是“VB-CABLE 虚拟麦克风 + 微信真实录音 UI”，本机受控核查结果：① 官方驱动经 EV 签名校验并安装；② `CABLE Input` 输出到 `CABLE Output` 的约 1.5 秒合成 SILK 解码音频回环通过（RMS 0.037017 / peak 0.065063）；③ 微信 UIA 可确认当前会话为“文件传输助手”，底部语音按钮为“发语音（按住右 Alt）”。真实发送前的窗口可见性预检中止，**音频没有播放、没有消息送出、没有改 `.env` 或生产代码**。公开原型依赖系统默认输入设备、微信前台和全局右 Alt，自动化风险与项目纪律冲突，因此不能直接接生产；下一步仅允许用户手动值守的一次原型，脚本不发键盘事件、不自动重试，并以本地回采确认原生语音气泡。试验结束已卸载 VB-CABLE；端点已消失，驱动模块仍需重启 Windows 后彻底释放。 |
| 2026-11-18 | **G1–G6 全部落地：记忆从“只能被注入”改成“模型自己查”**。用户质疑“不经过模型直接查表不是标准做法”后改成 **tool calling**：**G1** 端口层加 `ToolSpec`/`ToolCall`/`LlmRole.TOOL`，DeepSeek provider 支持 `tools`/`tool_choice`（实测 `content=null` 不能变成字符串 `"None"`），`MemoryAgentLoop` 做有界循环（默认 2 轮、单轮最多 3 个工具，到上限拿掉 tools 再问一次，usage 并账）；**G2** 六个只读工具（`recent_acquaintances`/`who_is`/`recall_quote`/`person_facts`/`pending_commitments`/`search_conversations`），**可见性在工具返回值构造处**（群里调 `who_is` 物理上拿不到“他在别处说过什么”）；**G3** 出站校验：工具回了原文而回复拄错或说“记不清”→ 用原文替换（留 ≤20 字开场），`成员\d+` → “有人”，背诵场景字数上限提到 600（群聊 200 字装不下 255 字段落，实测两次被剪断）；**G4** `person_aliases`（`bind` 幂等、`resolve` 只认 ACTIVE、`retire` 打墓碑）+ 介绍动作识别，worker 只给本条 `@` 到的人绑称呼；**G5** 配对成功后清 pending，问句不当正文；**G6** `favorite_food`→`food_preference` 归一、新值包含旧值时 `FactLedger.retire()` 退旧行、渲染同组子串只留长的。新开关 `NEXUS_MEMORY_TOOLS_ENABLED`（**默认 false**，关掉时回复路径与引入前逐字一致）。实施中另发现并修掉两个真 bug：`label_of` 对 F1 新谓词抛 KeyError（表现是“有这个记忆就不回复”）、谓词归一绕过了“饮食类必须有明确偏好标记”的防御。测试基线 1690 → **1713**。 |
| 2026-11-17 | **人物事务事实记忆 F1–F4 全部落地**。用户要的是「他英雄联盟王者、永劫会钩锁百裂、喜欢猫不喜欢狗」——这些事实的键是三维的（人 → 谓词 → **scope**），而旧结构二维且同谓词唯一，集合值只能并集进一个字符串，造成 `fandom = 永劫无间·刘练、玩CF、古月方源` 这条**改不掉也读不准**的 blob（用户说三次「不是刘练」也删不掉）。**F1**：`fact_records.scope` + 唯一索引换成 `(tenant, subject, predicate, scope, md5(lower(value)))` + 8 个事务事实谓词 + `SCOPED_PREDICATES`（游戏类必须指定哪个游戏）+ `normalize_scope()`（`lol/撸啊撸→英雄联盟`，未命中保留原写法，**不让模型自己合并查询键**）。**F2**：抽取产 `scope`（游戏类缺 scope 整条丢弃，不猜）；`dedupe_for_apply` 改按 `(predicate, scope)` 分组且集合**不再合并**；`_apply` 集合分支改成**逐值 publish 新行**（删一个值只需给那一行打 `valid_to`）；失效链重放不再 `merge_values`。**F3**：`render_facts` 按 scope 分组渲染（`- 永劫无间：段位 无痕；招式 钩锁百裂、赶尸`），并加一句硬约束「没写到的就是不知道，不要把一个游戏的段位安到另一个游戏头上」（她真机上说过「刘炼在你手里都得喊声哥」）。**F4**：`teaching_fact()` 把「记住我永劫的段位」+「我是龙王大人」判成 `game_rank/永劫无间/龙王大人`，再经 `MemoryExtractor.record_fact()` 走**现有**抽取闸门落库（L2 信任等级、受控词表、敏感度、来源防复活），会话模块只经新建的 `FactRecorder` 端口写事实（不直接碰 knowledge 的表）。注意：真机上 `memory_candidates` 也已清空重来（2用户授权）。**验证**：`tests/unit tests/contract` **1650 passed**（新增 3 个测试文件：词表 8 条 / 三级键与集合语义 11 条 / 教学→事实 4 条）；Ruff、mypy(165)、import-linter 15 契约、文档链接 181-0 全过。**落地过程中删了 4 条旧用例**（它们断言的正是这次刻意取消的「同谓词只能一条 ACTIVE」与「集合并集成一个字符串」），替代覆盖在 `test_fact_scope_semantics.py`。**待用户重启平台生效**。 |
| 2026-11-17 | **人物事务事实记忆 F1 落地（结构层）**。用户要的是「他英雄联盟王者、永劫无间会钩锁百裂、喜欢猫不喜欢狗」——这些事实的键是三维的：人 → 谓词 → **对象（scope）**。而旧结构是二维且同谓词唯一，于是集合值只能并集进一个字符串，直接造成 `fandom = 永劫无间·刘练、玩CF、喜欢古月方源` 这条**改不掉也读不准**的 blob（用户说三次「不是刘练」也删不掉）。F1 只做结构：新增 `fact_records.scope`；唯一索引从 `(tenant, subject, predicate)` 换成 `(tenant, subject, predicate, scope, md5(lower(value)))`；词表新增 8 个事务事实谓词并区分 `SCOPED_PREDICATES`（游戏类事实必须指定哪个游戏）。迁移 `f1b2c3d4e5f6` 在独立库 `upgrade → downgrade -1 → upgrade` 往返通过，**生产库已 upgrade**；downgrade 里带了收敛语句（回退前必须把同谓词重复 ACTIVE 标 superseded，否则旧索引建不起来）——这句话本身就是「集合必须多行」的证据。**F2–F4 未做**：写侧的难点不在加 scope，而在 `repositories.py` 的失效链重放会用 `merge_values` 把集合**拼回一行**，与 `extract_memory.py` 两处并集必须同时改（只改一处会得到「存多行、纠错又拼回一行」的半成品），精确落点已写入方案 §8.5。`tests/unit tests/contract` **1639 通过**（新增 8 条词表/ scope 用例），Ruff/mypy(165)/文档链接 181-0 全过。**F1 不改她的行为**：在 F2+F3 打通前，问「我永劫什么段位」她仍然答不出来，这不是回归。 |
| 2026-11-17 | **第三次「还是记不住」：正文和指令是分三条发的，逐条判定一条都不算教学**。库存查证：22:00 之后 `agent_knowledge` 一行没多。真机实录（13:56）：`① 因为困难多壮志，不教红尘惑坚心。/今身暂且栖草头，他日狂歌踏山河。` → `② 这段记好了` → `③ 是仙尊励志的语录`，三条各自单独看：①没有指令词、②"记好了"不在标记表里、③只是补充说明——于是四行诗一条都没进库，**而她还回了一句"记牢了"**（13:57:08）。修法三件：① `_STORE_MARKERS` 补 `记好了/记下/记牢/记着`；② 新增 `KnowledgeService.learn_batch`——**整批一起看**：先逐条走单条逻辑，都不成立时找"纯指令句"再回头取它前面最近的那条正文，来源记在正文那条上（真机三条被 W5 聚成一批，正好是现成的分组）；③ 单行 `fact` 保持"可以自己组织语言"，但**多行正文自动升级为 `quote`**（贴一段话让你背，几乎没有例外）。`auto_reply._learn_knowledge` 改为调 `learn_batch`。数据侧：`backfill_knowledge.py` 新增 `--pair` 模式（按窗口内同一发送者的连续消息成组，先让影子仓储判一遍再决定写不写，并**按 body 去重**），已对生产库回填这段诗（33 字，`quote`/`public`/`open`），重复跑跳过。**真实 DeepSeek 验证**：你实际问过的三句（"来一段十分燃的仙尊语录""不是让你编的，是因为困难开头的那段""因为困难那段你背一下"）**全部逐字回出那两行，不再现编、不再说没有**。`tests/unit tests/contract` **1631 通过**（新增 2 条：三条式教学成一条 quote 且来源指向正文、普通聊天不成组不误存）。**待用户重启平台生效**。 |
| 2026-11-17 | **「我教你的这段背会了吗」→ 她回「背不全，就记住头一句」**（原文 67 字就在库里）。21:44 真机定位到三个叠加缺陷：① `asks_to_recite` **漏了这种说法**——标记表里只有"那段/还记得/原话/背一下"，而用户说的是"背会了吗/这段"，于是这条消息**既没查记忆也没加约束**，她只能照抄自己对话历史里那句"我背不全"；② 背诵指令**只写了退路**（"记不清就直说记不清"），等于把最省事的那条路递给她，项目里已经踩过两次（「可以用 parts」1/100、「可以轻轻纠正」等于没写）；③ 13:43 那句引用里**自带指令尾行**（对方引用自己 13:33 那条"诗 + 记住这段…语录"），整段进了 `body`，她会把「记住这段十分正能量的仙尊语录」当成诗的一部分背出来。修法：`_RECITE_MARKERS` 补 `背会/会背/背得出/记全/记得住/这段`；`render_knowledge` 改成**正向约束 + 堵退路**（"整段照抄、有几行念几行、念完就停"＋"不许只说头一句，不许说记不全/背不会/只记得开头——原文就在你手上"＋"对方说「来一段」也用这段原话，别另写一句新的"）；`body_before_instruction` 公开化并用于**清理引用正文**；索取原文时**只渲染最相关的一条**（渲染两条时她会把两段拼成一段背）。数据侧：新增 `backfill_knowledge.py --repair`，把已入库那条 83 字脏 body 修成 67 字（不新增行、不改版本号），生产库已修 1 条。**用真实 DeepSeek 连跑三轮验证**：三种问法（"我教你的这段背会了吗"/"背那一段，历经九十四次劫开头的"/"来一段十分正能量的仙尊语录"）**全部逐字背出四行**，且不再拼接另一段、不再自造新句。`tests/unit tests/contract` **1629 通过**（新增 3 条：引用尾行被剥、只渲染一条、渲染约束含堵退路）。**待用户重启平台生效**。 |
| 2026-11-17 | **「教她一段话」在真实顺序下依然失败（正文在前、指令在后）+ 索取原文时会现编**。用户实测：先贴四行诗、末尾补一句「记住这段十分正能量的仙尊语录」——`agent_knowledge` 仍是空的。查真机数据：13:23 她回「语录呢，光喊我记住，正文没飘过来」（引用内容确实是断的，已在上一条修掉），13:33 贴全文后再教**依然没落库**。根因是 `_extract_body` **只处理"指令在前 + 冒号分隔"**：正文在前时切不出 body → 走"等下一句"的 pending 分支 → 教了个空气，而她还回一句"记住了"，比不回更糟。修三处：① `_body_before_instruction`——最后一行是指令、上面是正文时，取上面那几行；② 「记住…语录」按 `quote`（逐字）而不是 `fact`，同时「来一段…语录」这种**索取**不判成教学（否则下一句长消息会被当成正文吞掉）；③ `_MEMORY_QUESTION`：带"教你"字样的**提问**（「我教你的那段…你还记得不」）不是教学——回填脚本真抓到过它被存成 body=「历经九十四次劫」。另外补上**"没有原文时禁止现编"**：`asks_to_recite` 扩到「语录/来一段/整段/全文/开头/那一段」，命中且一条都对不上时注入 `_NO_SOURCE_BLOCK`（"一句都没有，不许现编，让他再发一遍"）；有但被分寸挡住时注入 `_BLOCKED_BLOCK`（"记得，但这个场合不能说"）。改前 13:35 那句「世人皆求光，我便求光——逆着光走一百年」就是这么编出来的。同时新增 `scripts/backfill_knowledge.py`（默认 dry-run、`--apply` 写库、按 `source_message_id` 幂等），把**功能上线之前**教过的语录补进 `agent_knowledge`，否则"你教我的那段还记得吗"在新表里永远查不到。已对生产库 `--apply` 回填 3 条（两版《天无绝人之路》、四行《历经九十四次劫》，均 `quote`/`public`/`open`），重复跑跳过 3 条。验证：`tests/unit tests/contract` **1627 通过**；新增 3 条领域用例（正文在前能切、索取不是教学、提问不是教学）+ 2 条服务用例（无源禁止编、挡住时不说）。**待用户重启平台生效**。 |
| 2026-11-17 | **引用消息的内容她一直看不到（她只能看到"我引用了什么"这件事，看不到被引用的正文）**。真机证据：13:23 对方引用一段诗 + `你给我记住吗`，落库的 `content.parts` 里 `quoted_text` 完整存在，但 `_text_of()` 刻意只取 `type=text` 段——于是她只收到后半句，回了一句"什么诗？"。这个取舍原本是对的（引用内容混进正文会让模型把它当成本次提问），错的是**没有第二条通道**。修法：新增 `_quoted_texts` / `_quote_context`，把被引用文本**单独**送进 Prompt 的「本轮要求」，并明确标注"**被引用的旧话，不是他这次说的**"（同 W5 批尾游标的教训：混在一起模型会当成对方在重复强调）。三件事必须分开：`signal.text`（他这次说的话，驱动参与决策／敌意计数／群控判定／记忆抽取）不动、`quoted` 只进 Prompt、证据池 `_render_parts` 本来就已包含引用内容，所以"顺着引用回答"不会被陈述核验判成无据。**被引用的图片与语音本来就能读到**（通道侧 `_quoted_image_event` / `_quoted_voice_event` 会把那张图作为 image part 塞回、把语音转写作为 text part 追加），这次只补了纯文本这一段盲区。顺带修好一条连带路径：**「引用一段话 + 你给我记住」现在能真的被教进去**——`KnowledgeService.learn` 接受 `quoted`，正文为空时用它当正文；改之前这条消息会教个空气，而她还回一句"记住了"，比不回更糟。验证：新增 3 条 `insert` 用例（signal 不被污染／占位符跳过／整批按顺序收集）、2 条 Prompt 用例（引用块出现且标明是旧话、无引用时不出现）、1 条授知用例（引用即正文），`tests/unit tests/contract` **1623 通过**，Ruff／mypy 通过。**待用户重启平台生效**。 |
| 2026-11-17 | **记忆共通与分寸 D1/D2/D4 落地（"教她一段话只在教的那个会话里生效"的正面修复）**。前一天已经证明根因在**读侧门禁**而不是模型：11:01 私聊教一段诗、11:20 私聊背得出、**11:34 同一秒**私聊完整背出而群里现编「不是怕了，是懂了」。这次补的是她自己的知识层。① **`agent_knowledge` 新表**（`alembic/versions/d1a2b3c4e5f6`，生产库已 upgrade）—— 独立于 `fact_records`（那人是什么样，13 个闭集谓词 + 同谓词唯一）与 `episode_records`（那次聊了什么），因为"背下一段话"两样都不适用；`topic` + 部分唯一索引 `WHERE valid_to IS NULL` 保证同话题只有一条 ACTIVE，第二次教是 supersede 而不是插新行（对应昨天 11:02→11:18 反复横跳「九十四劫/九十九次劫」）。② **教学意图用确定性规则识别**（`domain/knowledge.py::detect_teaching`）：只有"教你/背下来/这段话/原话"这类措辞才落 `quote`（=`kind` 走逐字返回、禁止生成），"记住这个：X"落 `fact`（可以用自己的话说）——**判宽了会把随手一句也变成"必须一字不差"**；「我教你一段话」+正文分两条发时靠进程内 TTL 提示接力（丢了两条都不会更糟）。③ **分寸三档**（`classify_sensitivity` / `decide_lock` / `visible`）：隐私黑名单与敏感模式 → `locked`（只在教她的人的私聊可用，群里即便当事人在场也不读）、工作/行程等 → `confirm`（本会话可用、跨会话不注入）、语录与设定 → `open`。四档判定与可见性各有一组单测，含"记住我手机号"必须被隐私规则拦住。④ **出站整形去元叙述**（`reply.py`）：新增 `_MECHANISM_KEYWORD`——**第一人称与记忆机制词必须在同一小句内才删**，这条边界是刻意的（用户是开发者，正经讨论"数据库加索引"不能被误删，有单测守着）；另加整句替换（「没原话没时间戳」→「具体哪天我记不清了」、「不是长期记忆」→「记不太牢」、「我认的是」→「我记的是」）与「不是A，是B」限频（第二处塌成陈述句）。⑤ **`_WITNESS_RULE` 改写**：上一版写的"你只看得到当前会话"正是她自己开始解释记忆机制（8/97 条）的源头，改成"想不起来就说想不起来，不要解释为什么"。验证：`tests/unit tests/contract` **1608 通过**；新增隔离容器集成测试 6 条（含同秒改口不丢更新、遗忘留墓碑）；Ruff lint/format、mypy（165 文件）、import-linter 15 契约全过；迁移在独立库 `upgrade→downgrade -1→upgrade` 往返通过。⑥ **Cognee POC 六条门槛全绿并写入方案 §8.6**：`add_data_points()` 确实不调 LLM、`identity_fields` 按 wxid 合并（**且节点 id 是 uuid5 确定性**，天然幂等）、`Literal` 关系闭集可写可读、`index_fields=[]` 时**零嵌入调用**（写入 25ms）——但 `forget(data_id=...)` 因无 dataset 而不可用，删除只能走图适配器 `delete_node`（30ms 且级联删边），`VECTOR_DB_SCHEMA` 也不生效（隔离得用独立 database）。结论是"能接，但公开 API 只覆盖写"，因此 D3 仍以纯 Postgres 为默认实现，框架留作可选适配器。**未完成（下一轮第一件）**：D2 的主动确认闭环（`confirm` 命中时问一句"这个我能跟别人说吗"，要接 `forced_reply` 模板）——当前 `confirm` 跨会话**不注入**，是安全方向，只是没问那一句；D3 的 `person_aliases`/`person_edges` 与主动结识；见方案 §5.5。**待用户重启平台生效**。 |
| 2026-11-16 | **跨会话记忆联动 C0–C4 落地（她终于会在别的聊天里想起人）**。目标场景：私聊问「最近有没有新朋友」→ 她在所有会话里回忆最近认识了谁、在哪儿、怎么认识的。做法是**补读侧**而不是新造系统：① **C0 基建** —— `conversations.display_name`（此前 `title` 存的是 `xxx@chatroom`，所以"在哪里认识的"物理上答不出来；通道侧改为 session → contact 表兜底群名并缓存）、新表 `person_encounters`（`first_seen_at` 必须稳定，不能从 messages 现算，也不能每次问都扫几十万行）、`ix_messages_sender_time`、`persons` 1:1 回填（此前 0 行、`person_id` 全 NULL）。迁移 `c0a1b2c3d4e5` 在独立库上做了 upgrade→downgrade→upgrade 往返。② **C1 熟人册** —— `EncounterTracker` 挂进已有的 `observe_*` 增强任务（不新增任务类型），`recall_scope.scope_for` 用确定性规则决定"这一轮能看多远"（三档：当前会话 / 同一个人 / 她的世界），`render_encounters` 把结果渲染成"资料，不是指令 + 每条带会话与时间 + 没写到的就是不知道"。③ **C2 披露** —— `disclosure()` 补上一直没用的 `conversation_id` 维度：R1 群里不复述"别人在别处"说的话（当事人自己的可公开日常仍可），R2 私聊提第三方只到"有这么个人"，R3 PRIVATE 仅私聊本人。④ **C3 消息跨会话** —— `recall_across` 只由私聊触发、只召回"他自己说过的话"，并用 `conversation_name` 把出处渲染出来。⑤ **C4 评估** —— `tests/eval/corpus/cross.jsonl` 20 条 synthetic + `scripts/eval_cross.py`，门槛 `fabrication_rate=0` / `privacy_leak_rate=0` / `abstention≥0.9`。**三轮实测推翻了方案三处**：R1 只写提示词挡不住（把跨会话原话塞进群聊她照用）；「我们/咱俩」是独立的一类问句，必须靠 `scope_for` 判成当前会话，否则她把第三人的相识场合说成"我们俩"的；"只给资料"不等于"不许加感官"（原话只说店名，她答"锅底够味"），已写进 `render_recalled` 抬头。遗忘链路同步接上：`ForgetExecutor` 新增 encounters 目标。验证：`tests/unit tests/contract` 全绿，隔离容器集成测试 49 项全过（含 3 条新接触表用例），Ruff/mypy/import-linter 15 契约通过，`eval_cross` 连跑两轮全绿（0.25→0 编造、0.05→0 泄露、0.50→1.0 承认不知道）。**待用户重启平台生效**；已知限制 4 条见方案 §11.4（含 P7 的"你不就是老张吗"渲染问题）。 |
| 2026-11-16 | **全天实跑复盘：三条「不回」的真因 + 一条幻觉边界**（622 条消息 / 558 次决策 / 58 条回复）。① **自治预算永久闭麦**：`_load_state_and_budget` 读出来的预算不调 `refill`，而 `refill` 只在 `spend` 里被调用、`spend` 又只有"真发出去"才执行——能量一旦掉到 `base_cost`(5) 以下就再也回不了血。真机证据：私聊 `autonomy_budgets` 卡在 `energy=2`、`last_refill_at` 停在 15:31，之后 15:49/15:55/15:56/17:10 四条（含三张图）全是 `budget_exhausted`。修法：读数时 `loaded_budget.refill(now)`（纯函数，不回写；真发出去时 `spend` 落库完整状态）。② **成批消息被整批丢弃**：`reserve_batch` 用 `available_at > now` 拒批，而 `available_at` 是「**接收**时刻 + 静默窗」、worker 聚合用的是「**消息** `occurred_at` + 同一静默窗」，两个时钟差一个投递延迟 → 批量里后到的那条"还没到点" → `TaskLeaseLostError` → 批首已生成好的回复一起消失，且**不重试**。真机证据：`conversation_tasks` 一天 12 条 `last_error=task_lease_lost`、`terminal_reason=generation_failed`，每条只耗 10~15 秒（租约 90 秒，不可能是真超时）。修法：`available_at` 只是 claim 的调度提示，不再参与批量准入。③ **主动额度拦了被动回复**：`produce_response` 会在"这是她在等对方的答案"时补 `addressed_to_agent`，而配额更早一步按"没人点她"记成主动账（单群主动 1 次/天）→ `participation` 看到 `signal.is_directed` 便把拒绝记成 `quota_exceeded` 丢掉（一天 7 条，含 4 条纯文本）。修法：主动侧理由（`PROACTIVE_*`）不拦 directed 消息，被动上限照旧。④ **幻觉边界**：私聊被问「你在群里有什么开心的事」，她答「有人发猫图一群人抢着认领」——消息库里搜不到任何「猫」，她的独白写的是「随口编大事件就假了，说点小日常最真」。召回按 `conversation_id` 收窄，事实门禁只挑"关于对方/本次对话"的断言，"别的群里发生过什么"完全不在射程内，所以只能在 `prompt.py` 加 `_WITNESS_RULE`（群聊/私聊都挂）。验证：affected 单测 + `tests/unit tests/contract` 全绿，Ruff lint/format、mypy、import-linter 15 契约通过；79 条 `synthetic-only` 评估除 `missed_rate` 9.84% 外全部 0，而该死指标全部来自 6 次上游调用失败（5×「模型调用失败」+ 1× 空输出），非行为回归。**待用户重启平台生效**；`autonomy_budgets` 的旧行不需要修数据（下次读数即回血）。 |
| 2026-11-13 | **群聊回复发不出去：搜索框没有键盘焦点 ⇒ 微信不弹搜索结果 ⇒ `open_chat` 恒失败**。现象：私聊能回，群里 @ 她一直不回；通道日志只有「当前会话是「+」，切换到「fishTest」」→「拒绝发送 → fishTest：打不开目标会话」，重试两次后熔断把队列里三条回复全部丢弃。真机只读探针抓到关键状态：搜索框里留着上一次失败的 `fishTest`、`HasKeyboardFocus=False`、树里**没有** `search_list`；手点一下同一个框，`search_list` 立刻带着 `search_item_fishTest` 出现。根因是 `open_chat` 走 `_search_box(expand=True)`：搜索框**收起**时它会点「搜索」按钮展开（顺便给了焦点，所以 11-12 的 6 次切会话都成功），一旦搜索框已被展开（例如上一次失败把词留在框里），就只 `SetValue` 写文本、不给焦点——微信 4.2 只在输入框有键盘焦点时才物化结果下拉框，于是 `_collect_results` 恒空，且失败又继续把词留在框里，**自我维持、永远好不了**。修法：新增 `_focus_search_box`，每次尝试前确认焦点（没焦点就点一下框），并把「搜索没有任何候选」「点了结果但当前会话不是它」写成 WARNING，不再静默返回 False。真机验证：修复后 `open_chat("fishTest")` **3.77s 成功**、当前会话变为 fishTest；通道全量 **422 passed**（新增 3 条 `open_chat` 回归，去掉修复即红）。**同一时段发现的另一件事（未修，另记）**：WeChat 冷启动后第一次搜索型发送耗了 **356s**（UIA COM 调用被卡住，期间日志空白），这段时间足够把 15s 重试窗口和熔断额度耗光——冷启动后首条群回复仍可能被丢弃。 |
| 2026-11-11 | **主动开口 v1 整体还原，改为先定方案再实现（P6）**。用户否定了 v1 的定位：它把「2 天内有人 @ 过她 / 群最近 48h 有对话」当成开口的**前置条件**，结果是没人点名时她永远不主动——而产品要的正是"按兴趣参与、帮没人答的求助、安静太久起个由头"。已删除 `domain/proactive.py`、`SqlPendingMessageQuery.proactive_threads`、`AutoReplyWorker.run_proactive_once`、`proactive_open_*` 六个配置与 `/health.proactive_open`，`.env` 里对应开关注释掉，运行中的平台已重启为不含该功能的版本。新方案见 [Agent 主动行为方案](20-会话能力/Agent主动行为方案.md)（**已确认，待实现**）：判据换成「内驱（兴趣/信息缺口/静默）× 时机（轮次空档/安静时段）× 社会约束（配额/冷却）」，模型只回答"说什么"，不回答"要不要说"；外部依据是 CHI'25 的内省动机研究（arXiv:2501.00383）——最优偏好档是"积极参与者"（6/12 首选），而"高度挑剔"档被 7/12 评为最差，说明**过度保守比偶尔多一句更伤**。同批还补了她的兴趣面：`ds_whale.json` 新增 `gaming`（游戏）与 `pets`（猫狗），真机探针 17/17 符合预期（游戏 0.812、流浪狗 0.724、猫 0.646 贴阈值属"会漏接"一侧）；顺手修了偏好打分器的**静默截断**（上限 40 → 64、截断时 WARNING、单测钉住种子总数）。同批提交（74ea90e）：表情三层真因、引用回复、拍一拍模板池、出站整形与共情读取。 |
| 2026-11-10 | **表情发不出的真正根因（前一条只修了皮）：点击穿透 + 收藏格子是原生格子的 2 倍大**。用户报「还是发不了表情」，实测排查出三个叠加缺陷。① **模拟点击穿透**：微信渲染子窗口 `MMUIRenderSubWindowHW` 带 `WS_EX_TRANSPARENT`+`WS_EX_LAYERED`，`WindowFromPoint` 命中的是 Qt 主窗口而不是渲染层；而 `sender._click` 用的是 `_input.send_input_click`，不做样式处理 → 点击落到外壳上被丢弃。证据：同一套坐标点左侧会话列表和「更多」按钮（都有 UIA 元素）能生效，点右侧聊天区的表情按钮连 hover 变色都没有（`changed_pixels=0`）。修法：`_click` 改走 `gui.wx_click`（点击前后临时摘掉该样式）。② **TOPMOST 下右侧不接收点击**：`ensure_visible()` 默认把微信设成 `HWND_TOPMOST`，实测该状态下即便走 `wx_click` 也无效，`release_foreground()` 取消置顶后立刻恢复。修法：表情路径改 `ensure_visible(keep_topmost=False)`，probe 脚本同步并在收尾 `release_foreground()`（原先会把用户的窗口一直留在置顶+被最小化状态）。③ **收藏 tab 的几何完全不同**：原常量 `(197,290)/66/10×8` 是「所有表情」tab 的，❤收藏 tab 实测是 **5 列、节距 132×133**（列中心 232/363/495/629/759，恰好是原生格子的 2 倍），于是每一格都裁到了半个表情加隔壁留白。修法：`GRID_FIRST_CENTER=(232,265)`、`GRID_PITCH=132`、`GRID_COLUMNS=5`、`CELL_BOX=104`。④ **抗抖动偏移选错**：`cell_marks` 原先按"信息量最大"预选一个偏移，抖动 2~4px 时最信息丰富的那次往往含隔壁格子边缘，分数反被拖到阈值以下（离线对静态图 0.969 的「尴尬流汗」线上只剩 <0.86）。修法：把偏移枚举挪进 `choose_cell` 的打分层，每个偏移各算一遍取最优。⑤ 阈值按实测重标：`MATCH_THRESHOLD` 0.93 → **0.86**、`MATCH_MARGIN` 0.04 → **0.15**（收藏 tab 命中格 gap 实测 0.38~0.86，误配格 gap 全 <0.15，0.15 卡在空档；绝对分只做底线，"认不准不发"仍成立）。真机验证：`choose_cell` 对 8 个收藏表情 **8/8 命中**，score 0.880~0.994、margin 0.444~0.854（此前是 0/8 全 MISS）。通道全量 **414 passed**，新增 `test_favorites_grid_is_twice_the_native_grid`。 |
| 2026-11-10 | **表情发不出 + 鼠标反复点会话列表：两个真机根因**。① 表情：`sticker_panel.py` 的面板几何是按 **1320×960** 量的，而本机渲染窗口是 **1320×1154**（日志 `rect=(1001,542,2321,1696)`），写死的 `SMILEY_BUTTON=(483,911)` 落在输入框上方——点了打不开面板，`choose_cell` 拿聊天区去匹配必然全部认不准，日志表现为 `sticker.panel_not_confident` → `panel_match_uncertain`。修法：新增 `panel_point(point, height)`，所有底部元素按「距底距离不变」随 `render_h` 换算，`cell_marks` 用截图自身高度，probe 同步并打印实际 `render=WxH`。**注意这与项目里「别用窗口尺寸解释 UIA 可用性」那条不冲突**：那条说的是 UIA 树节点数，这里是坐标点击。② 鼠标反复点会话列表：日志里每次发送都是「当前会话是「None」，切换到「X」」——说明 `uia.current_chat()` 读不到（窗口未激活时 `chat_input` 这个 EditControl 未物化），于是每次都判成"不是目标"→ 每次都 `open_chat` → 每次都点搜索/结果行。修法：读当前会话**之前**先 `uia.ensure_window(wake=False)`（只激活窗口，不最小化任何窗口；`open_chat` 内部本来第一步就是它）。通道全量 **412 passed**，新增坐标换算用例；Ruff lint/format 通过。表情面板的真实几何仍需 `scripts/probe_sticker_panel.py` 实测确认——本轮换算是按「面板贴底展开」推导的，`choose_cell` 的双阈值保证「算错就不发」而不会发错表情。 |
| 2026-11-10 | **收藏表情正式上线（关闭 dry-run）**：`.env` 的 `NEXUS_CHANNEL_STICKER_DRY_RUN` 由 `true` 改为 `false`，`NEXUS_CHANNEL_STICKER_SEND_ENABLED` 保持 `true`。上线依据：dry 期间真机命中 **15 次**（11-09 两次、11-10 十三次），说明模型挑表情与目录装载（8 个收藏表情，7 个有标签）都正常。仍在生效的四道安全网：认不准不发（`panel_match_uncertain`）、点击前二次抓图防坐标漂移（`panel_moved`）、dry 分支完全不碰界面（历史事故：dry 里按全局 Esc 关掉了用户微信窗口）、`declined` 结果不重试。**未验证项（必须说清）**：`sticker_panel.choose_cell` 的面板定位在生产链路里从未真正点过——dry 分支在匹配之前就返回了，真机验证只能跑 `scripts/probe_sticker_panel.py`（人工盯着、不点表情格）。首次真发建议盯着看前几次。回滚：把 `NEXUS_CHANNEL_STICKER_DRY_RUN` 改回 `true` 并重启通道。 |
| 2026-11-10 | **回复前共情评估（M12）**：新增 `application/empathy.py`——生成之前先调一次模型读对方情绪（`sad/angry/tired/joking/excited/anxious/neutral` 闭集），把「他在难过，陪着比讲道理重要」「别讲道理」这类**可执行**结论注入「此刻的你」段，和心情/关系并列。三条边界：① 失败无声（调用失败/不可解析一律不注入，主链路照常生成）；② 标签是闭集，模型给别的值一律按 `neutral`，不让野字符串进提示词；③ 这次调用**并进 `draft.usage`**，否则 `chat_actions.cost_micro_usd` 会系统性低估。新增 `NEXUS_EMPATHY_ENABLED`（默认开，关掉与引入之前逐字一致）。**真机实测 5 条全部判对**：「最近绷太紧了」→ `tired`＋「别讲道理」、「？？怎么不回话」→ `angry`＋「马上回应一句」、表情包 → `joking`＋「接个梗别一本正经」、「是不是不适合干这行」→ `anxious`＋「给一句肯定的话」。实测同时抓到一个坑：`max_output_tokens` 给 160 时思考会吃光预算、5 条里 3 条 `unparsable`（有一条只吐半截 `{"tone": "anxious",`），已提到 1200——同一个坑换气诊断里踩过。表情同时加约束：正烦着、被冒犯、或对方在说难过/求助的事时这一轮必须不挑表情。`test_empathy.py` 7 条 + 容器 purpose 断言同步（顺手补上漏掉的 `nudge_expression`）。unit+contract 仅剩 9 条 `.env` 污染导致的既有失败；Ruff lint/format、mypy 通过。**不做「未回应降频」**：`hanging.py` 的 `SELF_OPEN_LOOP` 只在她说「回头聊」这类话尾时触发，且 `follow_up_cost_ok` 已有「每会话每天至多一次主动」的硬闸，现有设计已覆盖。**不做「带昵称的成员编号」**：昵称在 `channel_identities`（identity 模块），会话模块取用会破分层约定；`social_names` 只覆盖她主动记住的少数人，收益不抵改动。 |
| 2026-11-10 | **说话去人机味（出站整形 + 人味纹理规则）**：新增 `reply.py::_deslop` 出站整形层——按小句丢掉「这总不像人机了吧」「被你抓到口癖了」这类元评论自证，把「我这边／没加载出来／识别／通道」换成口语，`「」`统一成双引号、顿号后接连接词改逗号，并把模型偶尔输出的 `['a','b']` 数组壳还原成分段；**正文与 parts 一起整形**（只洗 text 会让实际发送的 parts 还是原话）。`prompt.py` 新增 `_HUMAN_TEXTURE_RULE`（长短要有起伏、十次里至少四次只回半句、不许每条都以评价+反问收尾、允许说「一般」、不许自证、工程词黑名单），群聊/私聊两份规则都挂上；`config/personas/ds_whale.md` 补「有一半时间只是在应声」；生成指令加同样的长度分布约束，并明确「只 @ 一声没内容就回一句『在，啥事』」。通道侧 `media.py` 的 5 条图片/视频兜底文案也从「请检查通道日志中的错误码」「需要维护者重新初始化」改成口语（技术细节本来就在日志里）。改动来源是 2026-11-09～10 的 49 条真机回复复盘（「我这边」7 次、「挺+X」9 次）。unit+contract 通过（新增 8 条整形／规则用例；剩余 9 条失败为 `.env` 环境变量污染导致的既有失败，与本次无关）；Ruff lint／format、mypy 通过。79 条 `synthetic-only` 评估全部过阈值：missed 3.28%（全部来自 2 条上游空输出，可重试）、false／overreach／too_long／degenerate 0、truncated 1.69%（基线 8.33%）、hard_cut 1.69%（g04 技术长答复被 200 字上限截断）。抽查短回复为「行」「嗯」「在，说」「没呢，咋了」，中长回复无「挺+X」模板。规则与整形待用户重启后生效，本轮未重启运行中的服务。 |
| 2026-11-06 | **微信句末标点自然化**：`GROUP_RULES`／`DIRECT_RULES` 对微信短句和普通陈述句明确要求句末不加 `。`／`.`，疑问、感叹或停顿有语气需要时保留对应标点；不做发送后字符串裁剪。Prompt与标点敏感的claim extraction单测 **54 passed**，Ruff／mypy通过。79条 `synthetic-only` 回复评估全部过门槛（missed/false/overreach/too_long/degenerate/error=0，truncated 3.28%，hard_cut 0%）；W5 burst **7/7** 运行无生成／判定错误，merged_coverage **0.8947**、incomplete_burst_rate **0.2857**、reply_per_burst **1.1429**，与前测一致。新规则待用户重启后加载；运行中的服务未由本轮重启。 |
| 2026-11-06 | **W6-R2 真实测试配置准备**：按用户授权打开已实现开关；本机`.env`不设置`TEST_CHAT_ID`额外限制，测试沿用现有通道准入／白名单策略。`startup_backlog_seconds=120`恢复正常值，UIA打字速度恢复为批准的4.0 cps；`natural`、发送／目标验证、配额及quiet hours未改。通道定向测试**55 passed**，Ruff lint／format、改动源文件mypy通过，文档链接167有效。配置数据库从`21c045e7ae9f`加法迁移至`5e21a18b5ab8`，未清理数据。00:44只读检查发现平台／通道正在运行；本助手未重启，`.env`变更待用户重启加载。仓库无Windows开机自启动，重启后须手动运行`start-nexus.bat`；真实测试窗口为2026-11-07 08:00–19:00（北京时间），结束须人工停服。总进度仍约62%，开关准备不计作行为验收。 |
| 2026-11-05 | **P3-R2普通图片落盘重试复测**：dry服务重启后，`:474`／`:475`均为来自批准私聊的普通图片，进入15秒延期后`media.deferred_expired code=image_not_available_locally`。平台只保存unavailable part，无ImagePart／视觉调用；无真实发送。两条不是type47样本，实际原因仍需以原图本地缓存状态判断；失败决策不重放，需有完整原图的新消息验证。 |
| 2026-11-05 | **P3-R2 A3静态type47本地读入首批接线**：新增`decrypt_sticker`共享AES-CBC/PKCS7纯函数，probe与生产共用；`LocalStickerReader`按当前快照及精确消息身份筛选type47，解析emoji MD5，只在两个已调查缓存目录有界查找，拒绝路径链接、超限和歧义；隔离规范化后复用鉴权图片上传并标`is_sticker=true`。动画仍明确拒绝；最近25行批准私聊元数据未发现真实type47样本，故E2E未验。新增合成回归；微信通道全离线测试、改动文件Ruff lint/format及mypy通过。该代码只实现A3输入首片，不实现收藏目录或出站发送。详见[方案§27](20-会话能力/全渠道智能会话Agent平台_图片识别与原生收藏表情实施方案_P3-R2.md#27-a3静态type47本地读取首批接线2026-11-05)。 |
| 2026-11-05 | **P3-R2新入站图片dry E2E通过**：来自「+」账号的新图`:473`包含1个ImagePart，Redis作用域／SHA-256核验通过，规范化1280×1706 PNG与用户另存图片一致。模型回复准确提及桌椅、黑色折叠椅与桌下橘白猫；1次模型调用、623 micro-USD。`response.ready`已发布，通道`send_backend=dry`，未触碰UI或发送微信。`:471`手动另存后的原图本地读取成功但旧失败决策不重放；`:472`为Agent自发图片，按防自答规则忽略。服务验证后停止；当前只证明单张静态图dry链路一次通过，动画、原生表情及真实发送未验收。详见[方案§26](20-会话能力/全渠道智能会话Agent平台_图片识别与原生收藏表情实施方案_P3-R2.md#26-42013第五轮新入站图片dry-e2e通过2026-11-05)。 |
| 2026-11-05 | **P3-R2手动另存后本地解码与发送方向确认**：用户手动另存的JPG（168,356字节）为目标桌椅照片；使用当前DPAPI和正式`LocalImageReader`对原消息`:471`只读解码成功，得到1280×1706 PNG（982,228字节）。不重放`:471`已决策记录。平台消息`:472`元数据确认是Agent自身账号发图，只有占位文本、无ImagePart，按防自答边界不触发视觉。当前dry服务仍单聊限定、backlog0；用户从「+」对应发送端发来的新图`:473`已完成dry视觉链路。 |
| 2026-11-05 | **P3-R2延期图片读取实测及原图缺失判因**：新消息`:471`触发`media.deferred`，15.2秒后`image_not_available_locally`；未再出现`image_source_missing`，证明当前快照精确重查已接通。针对该消息唯一V2标识核验附件路径，发送约265秒后仅有`_t.dat`，无`_h.dat`／`.dat`，平台无ImagePart、无视觉调用；因此是客户端未缓存原图，而非等待窗口不足。队列保持15秒，不以缩略图代替原图；用户手动打开/下载后需以新消息重发。之前误跑仓库根集成/live测试导致共享库TRUNCATE及数据丢失已在本文件和方案§25记录；服务当前仍仅单聊、dry出站。 |
| 2026-11-05 | **W6-R2验收方式调整**：按用户要求，不等待A–F整包完成，改为功能切片逐项验收；分别记录单元／契约、隔离PostgreSQL、synthetic与需人工／真机验证项。已验收切片可单独确认，未覆盖范围继续标待验证；真实微信、生产服务和真实聊天模型仍不自动启动。 |
| 2026-11-05 | **W6-R2 C 精确引用纠正、msg/fact/episode/commitment来源快照与发送前查询**：新增默认关闭的`NEXUS_MEMORY_CORRECTIONS_ENABLED`。纠正旧来源前在同一事务失效事实／候选、建立conversation recall fence并取消尚未发布的关联`response.ready`；AutoReply在提示词装配前后比较稳定事实与承诺来源集合，变化时不生成。纠正／遗忘会取消来源关联的开放承诺，并由查询／确认排除失效来源。CanonicalResponse携带msg/fact/episode/commitment引用；标记响应到通道后，在每个文本段发送前通过Bearer保护的`/internal/responses/preflight`校验这些来源状态。复验：unit+contract **1415 passed**、mypy256、15分层契约、全量Ruff lint；四组隔离PostgreSQL **80 passed**，WeChat consumer/preflight **34 passed**，含承诺来源取消、并发来源变化和分条逐段复核。校验故障fail-closed或有界重试。没有schema变更或新迁移，head仍`982060e9cd9d`；偏好／反思来源、已回采旧回复、校验—UI发送竞态仍未闭环，旗标未开启，未启平台／微信或真实主动行为。 |
| 2026-11-05 | **W6-R2 C 无来源学习记忆的保护模式 fail-closed**：由于学习偏好／反思尚无消息来源坐标，纠正保护开启时暂停加载／学习已学习偏好、暂停反思注入／新反思写入，配置种子偏好与情绪／关系保留；关闭保护模式仍会重新暴露旧无来源数据，因此不能作为来源追踪完成。新增4条回归，unit+contract **1419 passed**；15条分层契约、mypy256、全量Ruff lint、改动文件格式、契约检查通过；文档链接166有效。四组隔离PostgreSQL **80 passed**、WeChat consumer/preflight **34 passed**。标准gate仅因并行P3-R2修改`channels/wechat_desktop/src/nexus_channel_wechat/agent.py:76`未格式化而在首步停止；本轮未修改该文件，其余步骤独立验证通过。旗标未开启、未启动平台／微信或真实聊天。 |
| 2026-11-05 | **P3-R2恢复当前会话图片dry-run**：当前微信4.2.0.13的DPAPI文件发现绑定旧进程会话，使用批准私聊中精确`:464`对应的77,933字节V2附件受控重初始化，完整样本解码后写入并复验当前会话密钥（`verified_samples=1`）。PostgreSQL/Redis健康，未执行迁移；启动前全局近5分钟未决策消息为0。平台`127.0.0.1:8000`健康、vision ready；通道只采已批准单聊，startup backlog=0，`send_backend=dry`，视觉与必要回复仅本进程开启，mind/memory/recall/social/preference/interest/follow-up/tasks关闭。通道`media.readiness=ready`、test chat available、首轮读取25条候选且`emitted=0`。当前等待用户重新发送截图里的桌椅图；没有UI操作或真实发送，服务保持运行。详见[图片实施方案§24](20-会话能力/全渠道智能会话Agent平台_图片识别与原生收藏表情实施方案_P3-R2.md#24-42013当前会话dryrun恢复2026-11-05)。 |
| 2026-11-05 | **W6-R2 A provider usage／成本统计扩展**：DeepSeek与SiliconFlow Embedding／Rerank每次传输尝试均有不含正文attempt span；`llm_calls`保留nullable逻辑attempt_count，Embedding只为cache miss记录实际input tokens，Rerank调用数与attempt数持久记录、缺供应商usage则保留NULL。`/internal/stats`新`provider_calls`按purpose展示已知／未知成本和在途／失败数量，并明确不并入旧决策／情节总额以免双计；ledger关闭时不访问新表。隔离账本测试验证Embedding token、Rerank usage未知和成本NULL。unit+contract **1397 passed**、mypy254、15契约、全量Ruff lint、改动文件格式、四组隔离PostgreSQL **76 passed**；标准gate仍因两个未改动通道文件格式未全绿。总进度约51%，0/6整包关闭；失败attempt成本、可靠provider价目、Rerank实际usage仍未知。 |
| 2026-11-04 | **P3-R2 4.2.0.13二轮单聊图片dry E2E**：`:464`在23:32进入平台，图像缓存作用域／摘要校验通过（1280×1706 PNG），回复与这张大雁塔夜景图相符；上传与事件接收均HTTP 200、平台记录1个image part，reply generation及claim verification完成。用户截图中的22:24桌椅图片不是`:464`，且未在平台记录中出现；本轮startup lookback=0，启动前旧图被有意跳过，必须在dry服务启动后重新发送目标图，不能误报已验收。`:461`的附件落盘延期仍失败；未见`media.deferred`，真实等待分支待测。无真实微信发送；调用成本分别396／468 micro-USD；`memory_source_invalidations`缺表未迁移。8000/8001无监听，临时解密目录清理，Docker PG/Redis保持运行。用户决定暂停至明日，服务保持关闭。详见[图片实施方案§23](20-会话能力/全渠道智能会话Agent平台_图片识别与原生收藏表情实施方案_P3-R2.md#23-42013二轮单聊图片dry-run2026-11-04)。 |
| 2026-11-04 | **W6-R2 A Embedding／Rerank调用可观测**：新增`TracedEmbeddingProvider`并置于embedding cache内层，仅cache miss登记；以provider真实token usage写入`llm_calls`，价目未知时成本保持NULL。新增`TracedRerankerProvider`，持久记录模型／成功状态／候选数的无正文调用记录，缺usage则token／成本NULL。组合根统一走既有日志span与可选ledger开关。临时PostgreSQL集成验证embedding token和rerank未知用量均正确落账；单测覆盖失败传播、无正文属性及cache已有行为。unit+contract **1393 passed**，mypy252、15契约、Ruff lint与改动文件格式通过；四组隔离DB **76 passed**。A仍缺可靠SiliconFlow定价、Rerank token usage和失败attempt独立账单。 |
| 2026-11-04 | **W6-R2 A DeepSeek transport attempt 可观测**：429／网络错误重试现在为每次HTTP attempt写入`llm.provider_attempt` span，并把attempt_count持久在逻辑`llm_calls`行；调用未结束或通用异常时计数为NULL。迁移`982060e9cd9d`在一次性PostgreSQL完成upgrade／downgrade／upgrade／漂移检查。unit+contract **1393 passed**，mypy252、15契约、Ruff lint通过；标准gate仍因不相关通道媒体测试文件格式问题未全绿。账本仍按逻辑调用，不含各失败attempt独立usage／成本；Embedding/Rerank调用已可观测，但价格及Rerank usage仍未知。总进度约50%、0/6整包关闭。 |
| 2026-11-04 | **W6-R2 D 有界会话段／接话义务**：补齐原有`conversation_segments_enabled`旗标的接收与回复接线，默认仍为false。显式@鲸鱼或引用鲸鱼的群消息在同一事务写入不含正文的pending-question状态（上限20条、10分钟有效）；同一成员在窗口内普通追问可获一次硬指向资格，但预算／配额／群暂停、@他人、群控制、过期状态仍拦截；可发送回复提交outbox时清除本批已覆盖及此前同人问题，不等同渠道确认送达；模板／拍回复不误清。新增41例参与策略矩阵、40例拍邻接边界和隔离PostgreSQL持久化回归。标准unit+contract **1393 passed**、15契约、mypy252文件；隔离数据库 **76 passed**。全gate只在未改动通道文件的Ruff format检查处停止，其余gate步骤与改动文件格式均通过。总体50%、0/6整包关闭；拍自然度人工评估、真实发送／回采仍未验收。未启用开关或操作微信。 |
| 2026-11-04 | **W6-R2 D 拍一拍与邻近文字闭环加固**：原分支会把拍标记为已决策、却让紧邻文字继续挂起，造成拍不读上下文，或后续文字另答一次。现先判拍一拍许可；仅在上下文拍开关启用时，等待同一静默窗，并将同一会话、同一发言人的连续文本并入短回应，`chat_actions` 记录批次覆盖，其他发言人／@他人／引用他人等边界不跨越。新增行为回归；标准gate **1286 passed／15契约／mypy251文件**，调度器定向测试通过。未做拍一拍30例人工自然度评估，功能默认关闭，D包仍未验收；未启动平台或操作微信。 |
| 2026-11-04 | **W6-R2 C 来源屏障隔离补验**：新增实际跨租户来源回滚测试；等锁测试通过`pg_blocking_pids`确认数据库确实在等持锁会话，再检查两侧标记未提前提交。四组临时数据库测试 **74 passed**；标准gate在本轮最终复验为 **1286 passed／15契约／mypy251文件**。 |
| 2026-11-04 | **W6-R2 C 删除提交后、进度登记前中断的恢复修复**：隔离库复现事实已删除但请求未记任何完成目标时，人工将中断请求置为`partial`后恢复会误报`completed`；现在所有`partial`恢复在缺少完整清理清单时对未证明的向量／相关情节目标继续标记`partial`。`executing`仍不自动重领；内部遗忘HTTP错误改为要求人工核验、不建议重复提交新请求。标准gate **1285 passed／15契约／mypy251文件**，四组隔离集成 **73 passed**。总体约41%、0/6整包关闭；完整工作清单和自动故障恢复仍未实现。 |
| 2026-11-04 | **W6-R2 C 已知遗忘来源的跨模块事务屏障**：隔离库先复现事实已删除、知识来源已标记但会话情节仍为`private`的窗口。现由组合根注入同事务会话屏障：事实／候选删除及知识失效与已知消息的`forgotten`屏障一起提交；缺少装配、来源不存在／越租户、主体冲突或写屏障异常均拒绝／回滚，不伪报删除成功。隔离测试覆盖失败回滚、等锁、in-flight向量防复活、证据过滤及生产装配；本次四组隔离集成 **72 passed**，迁移建库后既有遗忘／召回 **17 passed**，标准gate **1284 passed／15契约／mypy250文件**。此屏障只涵盖已知来源，不能替代无原文恢复清单、字面值关联清理、纠正入口和生成／发送前复核；总体约41%、0/6整包关闭。 |
| 2026-11-04 | **W6-R2 D 拍一拍隐私边界补强**：先用现有隐私规则打码历史和人设再截断，命中相同规则的模型输出回退模板；新增2条回归，保护规则覆盖范围不等于全面识别所有隐私。标准gate **1283 passed／15契约／mypy250文件**。79条单轮合成语料评估成本6531微美元，所有指标过阈值；与先前同集相比决策变化0、截断率1.64%→4.92%（均低于25%），并检查4条文本。历史基线为100条、重合78条，不直接解释差异；此评估未覆盖拍一拍自然度。上下文拍仍默认关闭，群聊非明确指向的文字合并尚未传递拍的接话义务。未发送真实聊天、未启动服务或微信自动化。 |
| 2026-11-04 | **W6-R2 C 遗忘故障日志隐私保护**：遗忘执行及消息／情节向量清理失败不再记录可能含待删除内容的异常正文或SQL参数；保留失败目标、机器理由、异常类型及数据库状态码，原异常仍冒泡或按原语义记为`partial`。新增2条合成隐私回归，定向20 passed；标准gate **1281 passed／15契约／mypy250文件**，调度／账本／记忆四组隔离集成 **65 passed**。总进度仍约40%、0/6整包关闭，未部署或连接共享业务库。 |
| 2026-11-04 | **W6-R2 B/C 并发与遗忘加固**：隔离负载复现等锁期间租约、可用时间或观察水位变化后仍被领取；增加锁后复核及3条确定性竞争测试，995／1990条合成任务逐条终态与审计复验通过。记忆观察按主体／来源锁原子提交事实和候选；失效来源阻止重放，事实／情节／消息向量与证据有隔离回归。遗忘按来源及渠道主体清理，物理删关联情节并计入向量数量；确认转移和执行领取按租户原子化，无法证明清理完整时保留`partial`／需人工检查，不保存被遗忘原文作恢复清单。标准gate **1279 passed／15契约／mypy249文件**；四组隔离集成 **65 passed**，另迁移建库的既有记忆测试 **28 passed**。总体约40%、0/6整包关闭；纠正生产入口、跨模块竞态、删除恢复清单、所有召回与发送前复核、真实峰值与D–F仍待完成。未启动服务／微信自动化、未调用真实聊天模型或访问共享业务库。 |
| 2026-11-03 | **P3-R2 dry E2E与游标修复**：创造者chat-only、视觉进程覆盖、零回看、dry出站的测试运行未见入站事件；不把空查询伪报成模型通过。合成回归复现`time.time()`浮点cutoff过滤整数秒`create_time`并推进游标导致永久漏消息，改为source创建时快照整数秒cutoff；加入test-chat范围、session读取/poll计数、首轮轮询日志。当前新会话DPAPI更新失败于选中的动画样本被旧“只认静态”验证拒绝，helper已改为最多2样本/严格多帧识别后才可保存；旧key未替换，无明文／seed。通道301 passed，平台定向检查通过；视觉持久关闭，服务已停，E2E/动画/收藏原生发送仍未验收。 |
| 2026-11-04 | **W6-R2续作（A账本迁移、B持久增强恢复）**：新增`llm_calls`与`memory_source_invalidations`迁移并在临时PostgreSQL验证往返／无漂移。入站任务同事务登记；回复决策与每条批次消息的增强任务同事务提交，双池调度、观察水位、worker故障重试和需 bearer token 的 failed／expired 增强任务重排已实现。隔离测试覆盖登记原子性、重试、重放、水位阻塞与解除；标准gate六步 **1265 unit + contract、15契约、mypy248文件**，任务队列及账本隔离集成37 passed。粗略总进度约35%，0/6整包关闭；B心跳／取消／崩溃完整矩阵与公平／背压、C专用DB及D–F仍未完成。未启动服务／微信自动化／真实模型，未访问共享业务库。 |
| 2026-11-04 | **W6-R2 B调度故障与公平性补验**：修复同一时间戳下洪峰 lane 与未服务 lane 平局导致低频会话延迟；隔离PostgreSQL模拟10会话、1个持续洪峰、9个低频任务、双并发／每wave 1秒，所有低频任务4秒内被领取。新增真实队列停机取消→租约到期→新令牌重领／旧令牌fencing测试；scheduler校验租期／心跳／idle参数，单测覆盖续租成功及丢失。新增bearer-token保护的`GET /internal/tasks/backlog`，tenant-scoped报告各池状态、最老排队／活跃年龄与增强水位阻塞数；确认容量限制不拒收或丢弃用户入站任务。标准gate六步 **1269 unit + contract、15契约、mypy248文件**；队列与账本隔离集成 **40 passed**，2条testcontainers弃用警告。粗略总进度约38%、B约85%，0/6整包关闭；995／2倍峰值、真实provider P95、过载预算／终态演练仍待验收。未启动平台／微信自动化、未调用真实聊天模型／访问共享业务库。 |
| 2026-11-03 | **W6-R2续作暂停记录**：A–D部分实现后按用户要求暂停；当时粗略进度约25%，无实施包完整关闭。unit + contract 在最后一批类型修复前通过；标准gate后续mypy未通过、修复未复验。任务队列隔离容器测试命令退出码0；记忆失效集成测试因未配置专用验证库而跳过。任务表迁移存在，`llm_calls`／`memory_source_invalidations` 迁移缺失；E/F与B/C/D验收未完成。新增逐步续作清单；未启动平台／微信通道、未访问业务库／调用真实模型／发送消息。 |
| 2026-11-03 | **W6-R2-A首批／P6-R1**：先复现16项失败后修复精确Outbox关联（正式reply_to优先、合并批尾、缺失／歧义不伪造），trace未记金额保留null、微信源投递时刻与未采集确认接收时刻分开。本地LoggingTracer装入接收／worker／生成核验提交及七类LLM调用，ContextVar隔离、单调耗时、脱敏错误、用途／token／费率与unknown成本；原有合并账本舍入不变。共用占位过滤接入情节／事实提取和向量索引，保留真实文字及原始审计。新增47回归；最终标准gate **1219 passed／15契约／mypy232文件**，151文档链接无失效。无真实模型／微信／配置／服务／库数据／迁移／提交；仅合成及隔离内存SQL，不算真库／真机验收。A持久账本／向量费用／完整时间线等未关闭，B–F待实施。 |
| 2026-11-03 | **W6-R2 整体方案交付**：冻结当日截至18:35:40的匿名统计与不确定边界，制定A–F实施包及依赖，覆盖任务租约／终态／顺序／幂等、异步记忆一致性、计划纠正与召回防复活、上下文拍、会话段、私聊／热群主动、精确trace／费用、组件准入、合成故障验收和灰度回滚。全部实施包待实施；现行拍一拍零模型／三轮／主动策略未变。文档链接151条、失效0；未改业务代码／运行配置、未操作微信／服务／数据库、未调用真实模型；既有产品测试基线不变。 |
| 2026-11-03 | **P3-R2 验收前状态可见性**：只读日志／配置／数据库确认真实视觉开关false、媒体密钥路径空、微信会话变更；当日34个图片占位段、144个表情占位段、0个结构化图片Part。通道对关闭的图片及原生表情明确标记不可识别，启动状态区分disabled／unavailable／ready及上传HTTP错误；平台`/health`公开无凭据vision状态。合成回归与定向检查通过；标准gate1172、通道294、130文档链接有效。未改真实配置／重启活动平台与通道／外发图像／提交。 |
| 2026-11-02 | **P3-R2 本机DPAPI初始化**：用户另行批准且手动登录，平台／通道保持停止。指定主进程一次只读配置，验证第一张后保存CurrentUser加密派生密钥，解封成功；第二张失败定位为wxgf元数据伪起始码，合成先复现再修复VPS定位，保留严格错误／多帧限制。仅用原2样本与已保存密钥复验，最终2/2静态PNG成功，未再次取钥。通道290、定向11文件Ruff／mypy通过，平台gate1171。实际配置未改，无真实图片外发／UI／发送／服务启动／清库／提交；实时视觉闭环及重登录仍待验。方案§14记录失败与修复证据，临时脚本清理。 |
| 2026-11-02 | **P3-R2 A1＋A2离线实施**：DPAPI CurrentUser派生密钥、ACL与原子保存、账号／实例／真实版本／客户端会话绑定、显式指定PID的受控初始化；不在启动／收图时自动读取进程配置。精确shard与媒体标识定位，不调用vendor首帧／旧密钥回退；有界进程静态解码，拒多帧，正式FFmpeg依赖／许可说明。单条追问空正文缺陷经worker先失败再修复通过。标准gate1171、15契约、mypy227文件；全通道287、定向11文件Ruff／mypy通过，含像素／长边／字节边界与元数据清理。所有本批密钥／图像测试为合成，未真实取钥保存、外发、启动、操作微信、清库或提交。A3／B及真机验收保留欠账；方案§13、通道README／环境模板同步。 |
| 2026-11-02 | **P3-R2 独立实录与下一版方案**：保存微信媒体解密／像素读取突破的可回查MD，明确本机4样本、账号核对、只读边界及wxgf发现，不含真实密钥与媒体。制定A包实时识图、B包已有原生收藏表情的阶段依赖、改动面、验收、回滚及另行授权事项；同步原文入口与文档地图。仅文档交付，既有平台1170／通道249测试基线未变，不将提案标为完成。 |
| 2026-11-02 | **P3-R2 媒体解码突破**：离线日志来源缺失后，按两次单独授权读取指定微信4.1.15.56主进程配置；账号匹配，未读取数据库主密钥。再次授权的新2普通图片＋2表情缓存全部解密并读出像素（3个wxgf、1个PNG）；不等同完整动画、原收藏全量或真实视觉接话／发送验收。独立诊断模块不接启动、不存seed，36合成／模拟API回归、通道249、新两文件类型／Ruff和Pylance语法通过。真实媒体不外发、不写明文、无微信发送／业务库清理／服务启动。记录§11.5–11.7，临时执行脚本清理。 |
| 2026-11-02 | **W3／W5群聊控制第一批**：透传微信source里的完整@名单，修复@他人被吞；对话对象及连轮改查reply决策的源消息，不受插入表情／分条／回采延迟影响；连续三轮不再转兴趣绕过。普通群聊允许指向Agent后的同人静默窗补充，@／引用他人及控制句截断。新增默认关闭的当前群30分钟暂停／恢复，精确整句识别、无模型调用、逐消息审计；状态独立原子JSONB更新，入站／出站旧快照不覆盖。标准gate1170、mypy227文件、15契约；独立临时库19集成、通道213及定向类型／Ruff通过。79条普通合成前后达标；burst16/19覆盖仍有缺项，质量欠账不关闭。未改真实配置／Prompt／节奏、未操作微信或清真实库。 |
| 2026-11-02 | **P3-R2 扩展阶段0调查**：用户确认关闭微信及服务后，用既有数据库缓存密钥、独立快照和有界本地文件探针验证。8条收藏稳定ID可关联，本地24个候选不能直接识图／按CDN密钥方式解码；1条V2普通图片因专用密钥缺失失败，1条type47消息有MD5／媒体密钥但本地解码失败。用户另授权手动展开收藏面板后的只读UIA检查，仅见3个外壳节点，无安全候选定位；未发送、未写辅助功能gate或扫描进程，平台／通道未启动。公开源码区分CDN与本地缓存密钥，但本机派生方式未验证。完整阶段0门槛未通过，暂不进入自动发送；补充独立文档§11及后续授权／验收门槛，生产代码和原测试基线不变。 |
| 2026-11-01 | **P3-R2 图片子项**：按用户确认范围交付静态图片／截图／梗图理解与文字接话。利用既有ImagePart，增加只读本机精确shard取图、鉴权上传、规范化／去元数据、TTL与原子容量保护；PNG保留无损，图片与文字共同去抖，同原图核验与失败反馈，原消息证据和每条merged／overflow审计不变。标准gate六步通过，1087 unit+contract、226文件mypy、15条分层契约；通道198离线测试，本轮定向类型／Ruff／vendor语法通过。真实模型合成双截图、无损PNG及原创梗图通过，10条同组文字评估前后达标。新增独立MD并接入地图；默认关闭，未改真实.env、未启动或操作微信，语音／动图／原生表情／发图继续保留欠账。 |
| 2026-10-30 | 建立本文件；P0/P2 完成；P1/P3/P4 部分完成；记录 9 项 P4 欠账、5 项 P1 欠账、4 项 P3 欠账、5 项技术债 |
| 2026-10-30 | P5 领域层完成（记忆候选/验证/事实版本/遗忘），记录 6 项 P5 欠账 |
| 2026-10-30 | P6 追踪层完成（Tracer Port / Pricing / TracedLlmProvider），记录 6 项 P6 欠账 |
| 2026-10-30 | 渠道能力协商完成，**闭合 P4-R7**；P7 前置完成 20%，记录 5 项 P7 欠账 |
| 2026-10-30 | **P3-R3 完成**（appmsg 引用/拍一拍解析，关闭 TD-2）；发现并修正契约缺口：`QuotePart.quoted_message_id` 改为可选（微信不提供原消息 ID） |
| 2026-10-30 | 数据库解封物料就绪：`docker-compose.yml`（PG17+pgvector / Redis）、`.env.example`、`scripts/wait_for_db.py`、`Dockerfile` |
| 2026-10-30 | **数据库就绪**；新建《数据库设计 v1》；迁移 0002/0003 落地 15 张表；**闭合 P1-R1**；17 条约束测试全绿；发现并修正自引用外键必须 DEFERRABLE 的设计缺陷 |
| 2026-10-30 | **闭合 P1-R2 / P1-R3 / P1-R5**：9 条验收用例 + 8 条接口端到端全绿；发现并修正 `ReceiveEventHandler` 消息先于会话插入导致外键失败的真实 bug；pre-commit 钩子已安装 |
| 2026-10-30 | **首次提交 `acc874e`**（162 文件 / 21774 行，P0+P1 全量）；解通 pre-commit 4 个连环坑：formatter 不固定 → CRLF → ruff 需 `--force-exclude` → 临时目录找不到 `pyproject.toml`。最终 `gen_contracts.py` 改为「`.codegen_tmp` 仓内生成 → 用仓库 ruff 配置格式化 → 归一 LF」，漂移检查连续 3 次 exit=0 |
| 2026-10-30 | **推送成功**（`main → origin/main`，`acc874e`）。调研 Gitee Go 后发现**托管 CI 对本项目不可行**：`build@python` 仅支持 ≤3.9、共享 runner 无 Docker、`step:` 必须为插件 ID。记入 **TD-6**，P1-R4 流水线部分转技术债 |
| 2026-10-30 | **决策：放弃托管 CI，改本地闸门**。删除 `.workflow/ci.yml`（语法与平台不符，留着会误导）；新增 **`scripts/gate.py`**——把 CI 的 7 步检查收敛为一条命令（ruff format / ruff check / 分层契约 / 契约漂移 / mypy / unit+contract / integration），实测 8s 全过。`--full` 才跑需要 Docker 的集成测试，与 pre-commit 形成「快速钩子 + 全量验收」两层防线 |
| 2026-10-30 | **闭合 P4-R1 + P4-R2**：新增 `ProduceResponseHandler`（P4-R1 接线）+ 三个新 Port（`ConversationState` / `AutonomyBudget` / `ChatAction`）+ 三个 SQL 仓储 + UoW 挂载。修正原计划的一处判断：扣预算移到「生成成功且可发送后」，避免上游 LLM 故障把 Agent 饿死。`model_suppressed:<reason>` 与规则拒绝的审计码分离。9 单元 + 8 集成（共 363 测试全绿）。mypy 抓到真实问题：unit/integration 同名测试模块冲突 → 集成版改名 `test_reply_persistence.py` |
| 2026-10-30 | **修复审计盲点**（端到端演示发现）：门禁拦截时 `chat_actions` 记成 `(no_reply, direct_mention)`——"决定回复却没回复"的自相矛盾记录。`reason_code` 补齐 `output_policy_blocked:<reasons>` 分支，2 条测试锁死 |
| 2026-10-30 | **新增 `POST /internal/replies`**：`ProduceResponseHandler` 接入组合根与 HTTP（此前无任何外部入口）。`build_container` 支持注入 `clock` / `llm` 供测试。`/health` 增加 `llm_ready`。请求体精简（人设可缺省），响应同时给人看摘要与机读完整 `CanonicalResponse`。10 条接口集成测试（含未配 key 的 503 兜底、非法枚举的 422 边界校验）。共 375 测试全绿 |
| 2026-10-30 | **修复 Prompt 正文丢失**（首次真实 LLM 调用发现）：`_instruction` 输出的是 `对方这条消息：{message_id}`——把消息 ID 当正文喂给模型，导致模型对所有消息都回答"没有具体问题可回答"。`GenerateReplyCommand` 增加 `message_text`，由 `ReplyPipeline` 从 `signal.text` 注入；无文本时给显式占位（图片/语音），不再塞 ID。2 条测试锁死。真实调用验证通过（MySQL 连接池问题的排查建议质量可用，1.7s） |
| 2026-10-30 | **新增 `.github/copilot-instructions.md`**：把散落的约束固化（领域层纯函数、生成物禁改、新增 Port 必须同步 fake、自引用外键 DEFERRABLE、Windows 编码与 commit 坑）。所有技术断言逐条核实 |
| 2026-10-30 | **闭合 P4-R6 + TD-3**：`OutboxRelay` 接入 FastAPI lifespan（进程内后台任务 + 优雅关停 + 可被 stop 提前唤醒）。`build_container` 装配 relay，`create_app(enable_relay=False)` 供测试。Redis 统一 `decode_responses=True`（否则消费端每次都要手动 decode）。relay 单批异常不退出（退出会让回复永久卡死）。6 集成 + 4 单元测试。新增 **TD-7**：`_claim_batch` 无 `SKIP LOCKED`，多实例会重复投递。实测端到端：curl 生成回复 → 1 秒内自动进 Redis Stream，`published_at` 与 `attempts` 符合预期 |
| 2026-10-30 | **踩坑记录**：PowerShell 5.1 的 `Get-Content -Raw` / `Set-Content -Encoding utf8` 用系统编码读写，会**毁掉 UTF-8 文件里的中文并加 BOM**。批量改文件必须用编辑工具或 .NET 的 `WriteAllText` + 无 BOM 编码 |
| 2026-10-30 | **契约变更**：`canonical-response.schema.json` 新增必填 `channel`（`channel_type` + `channel_instance_id`）。原因：出站响应此前无路由依据，同一 stream 上多个适配器实例会抢同一条响应。入站事件本就有 `channel`，出站补齐对称字段 |
| 2026-10-30 | **DR-007**：明确不引入 Kafka / 独立 MQ。Outbox 模式已把 MQ 降级为可替换传输层（Redis 挂了不丢数据、换 MQ 只改 `OutboxRelay`），并给出四条切换触发条件。**同时修正 Redis 配置**：`allkeys-lru` → `noeviction`（原配置会在内存压力下静默驱逐未消费消息与幂等键），上限 200MB → 512MB |
| 2026-10-30 | **发现测试隔离缺陷**：平台服务运行时 outbox relay 每秒扫描 `outbox` 表，与集成测试的 `TRUNCATE outbox` 竞争，导致"单独跑全过、`gate.py` 连跑偶发 1 failed"。已写入 `copilot-instructions.md`：跑集成测试前必须停服务 |
| 2026-10-30 | **闭合 P4-R9**：新增 `live` 标记与 `tests/integration/test_live_llm.py`（3 条，真实 DeepSeek 调用）。`gate.py` 用 `-m "integration and not live"` 排除，避免为不稳定且花钱的调用让自动闸门变红。断言的是契约不变量（非空、不超长、不漏协议外壳、不同问题不同回复、闲聊 0 次模型调用），不断言具体文案。实测通过，单次约 0.0001 美元。**顺带发现 `audit.model_calls.cost_micro_usd` 恒为 null**（P4-R8 未做，成本未计价） |
| 2026-10-30 | **P3-R1 可行性确认**（参考 fishDev 实现 + 只读自检）：新增 `preflight` 模块（vendor 导入 / 数据目录 / 数据库连接 / 自身账号 / **会话与消息真读** / 主窗口 / UIA 引擎）。实测：wechatauto `1.2.7.0+fishbot` 可用、密钥提取成功、读到 5 个会话与真实群聊消息、**wxid 自动获取无需手填**；唯一阻断项是微信客户端未启动（只影响发送）。补齐 vendor 的 6 个运行期依赖（pillow/numpy/pyperclip/pywin32/comtypes/uiautomation）。`SEND_BACKEND=uia` 时自检失败即拒启（DR-006 第 4 条） |
| 2026-10-30 | **解除与 fishDev 的活耦合**：把 `wechatauto` 复制进 `channels/wechat_desktop/vendor/`（878 KB / 37 个纯 .py），由本仓库维护。此前 `WECHATAUTO_PATH` 指向 fishDev 工作目录，对方改代码或移目录都会直接影响本通道。补齐 Apache-2.0 `LICENSE`（原目录缺，`__init__.py` 声称有但实际不存在）与 `THIRD_PARTY.md`（来源/版本/裁剪说明）。`vendor/` 已从 ruff 与 mypy 排除——第三方代码不按本仓库规范检查，也不得顺手修改 |
| 2026-10-30 | **解决发送重试冲突**：`SendResult` 新增 `retryable`。`ResponseConsumer` 遇到 `retryable=False`（已操作发送但数据库未确认）时 **ACK 掉而非重试**——UIA 本质是往当前窗口打字，此类失败重试会让用户收到两条相同消息。确定没发出的失败（窗口不可见 / 会话校验失败）仍留 PEL 重试。新增 1 条测试专门锁死这个语义 |
| 2026-10-30 | **收紧风控参数**（依据 `vendor/wechatauto/rhythm.py` 记录的 2026-09-21 真实风控事件）：`ParticipationConfig.cooldown_seconds` 8s → **20s**（原值比 fishDev calm 档的 6~14s 写动作间隔更激进）；通道新增 `rhythm` 配置默认 **calm**（写动作 6~14s 间隔、5 分钟内最多 3 次、跨进程落盘节流），以及 `send_verify` / `verify_target_chat` / `skip_when_fullscreen` 三项护栏开关。通道 README 新增《真实微信测试前的检查清单》：首次仅发「文件传输助手」、五项护栏、五个立即停止的观察指标、止损步骤 |
| 2026-10-31 | **P3-R1 真实发送实测通过**。首次尝试失败，护栏正确拦下（`目标会话校验失败：打不开目标会话`，`retryable=True`，库里 0 条）。定位根因：**微信 4.x 非最大化时大量控件不在 UIA 树里**——3840×2160 屏幕、窗口 1342×971 时 `back_to_chat_tab()` 返回 False、搜索按钮与搜索框都查不到；最大化后全部正常。修复：`foreground.ensure_maximized()`，发送前自动最大化（只动微信窗口，不用 vendor 的 `ensure_visible` 以免最小化用户其他程序）。同时修掉 `UiaSender.start()` 直接 `import wechatauto` 的 bug（未经 `load_wechatauto` 加入 sys.path，uia 模式一启动必挂）。第二次实测成功：2.6s、`消息已发送并确认`、数据库回读找到该消息。**⚠️ 本条把"窗口必须最大化"当成了根因，该结论已于同日被推翻，见下方「推翻错误归因：UIA 树不看窗口大小」一条** |
| 2026-10-30 | **闭合 P3-R4**：新增 `ResponseConsumer`（通道包）。consumer group 从 `nexus.events` 读 `response.ready` → 校验 `channel_instance_id` → 只拼 text 分段 → `DrySender` → ACK。**发送失败不 ACK**（留 PEL 下轮重试）；**幂等键在发送成功后才写**（重复骚扰比延迟更糟）；**毒丸消息必 ACK**（不能堵住链路）；过期响应跳过。入站主线程 + 出站后台线程。10 条测试（真实 Redis）。**实测全链路闭环**：curl → 决策 → 真实 LLM → 门禁 → outbox → Redis → 消费者 → `[dry]` 打印 → ACK |
| 2026-10-31 | **闭合 P3-R5：自动回复桥接**。此前 `/events` 只入库、`ProduceResponseHandler` 只能手工 `POST /internal/replies` 触发，中间没有任何东西连着——这是"有人 @ 它就自动回"的最后一环。新增 `application/auto_reply.py`：`AutoReplyWorker` 轮询 `messages` 表找未决策消息，逐条走「决策→生成→门禁→outbox」。**选扫表而非在 `/events` 里调用**：一次 LLM 3~8 秒，通道 `HttpSink` 必然超时并重投，同一条消息会生成两遍。**"已处理"复用 `chat_actions`**（每次决策都写，含 `no_reply`），配 `NOT EXISTS` 反连接 + 新部分索引 `ix_chat_actions_target`，不建新表也不会出现两份真相。三条硬边界：`exclude_sender` 排除 Agent 自己发的（否则自问自答，故该配置为空时拒绝启动 worker）、`lookback` 默认 300s（启动时不补历史积压）、`batch_limit=1` + 3s 间隔（多条回复同时涌向通道正是风控最敏感的节奏）。信号只读契约字段不读 `ext`：`@所有人` 不算指向、`quote` 段不进正文。顺带修掉通道 mapper 从未产出 `sender.is_self` 的契约缺口。15 单测 + 7 集成，实测 @ 消息 → 真实 UoW → outbox `response.ready` 闭环 |
| 2026-10-31 | **推翻错误归因：UIA 树不看窗口大小**。用户在 fishDev demo 里用小窗口就能发送，追查后发现自己上一轮把"最大化之后成功了"误当成因果。真相：微信 4.x 是 Qt 5.15 应用（`Qt51514QWindowIcon`），`QAccessible` 响应 `WM_GETOBJECT` 前先看 `Weixin.dll` 里一个运行时 active byte——**冷启动为 0 时整棵 mmui 子树不物化**，UIA 只见空壳。实测同进程对照：894×647 与 2574×1414 两种尺寸下树节点数**完全相同**（2 个节点、0 个 EditControl）。vendor `accessibility.py` 会扫出该 byte 的 RVA 热写成 1 并回读校验（树里出现 `mmui::` 才算成功），首次扫 198 MB 的 `Weixin.dll` 约 8 秒，之后按「版本+大小+mtime」缓存。实测预热后 `current_chat()` 与 `search_box_rect()` 均正常返回。修复：删除 `foreground.ensure_maximized`（它每次都会抢走用户窗口），改为 `UiaSender.start()` 里 `_warm_up_uia()` 预热——**必须在启动时做**，否则第一条消息会撞上"字节刚写、树未物化"而被目标会话校验拒绝发送 |
| 2026-10-31 | **修复配置的两个静默坑**：① **通道进程从未加载 `.env`**——平台侧 pydantic-settings 自动读，通道是独立进程只读 `os.environ`，于是"在 `.env` 里填了白名单、通道却没按白名单过滤"且**不报错**。`main()` 现在显式 `load_dotenv(override=False)` 并打印实际使用的文件路径。② **空占位会被当成有效值**：`.env` 里 `NEXUS_CHANNEL_REDIS_URL=` 这种空行，`source.get()` 返回 `""` 而不是缺省值，url 变成空串、出站消费静默连不上。新增 `get_or()`，空字符串视同未设置。同时把白名单语义写进示例：填的是**会话 chat_id**（私聊才是对方 wxid，群聊是 `xxx@chatroom`），填错不报错、只是什么都采集不到 |
| 2026-10-31 | **补齐拟人延迟（P3-R6），消除机器指纹**。用户实测发现大段回复来得太快。查证：191 字的回复从"收到消息"到"发出"全程 **4 秒**（2s 决策 + 1.8s 生成 + 剪贴板瞬间粘贴 191 字 + 0.35s 发送），而真人打 191 字要 2~5 分钟，且**每次延迟都不同**——"稳定"比"快"更致命。`rhythm` 的 calm 档管不到这里：它只控写动作间隔，而这条路径只有两个写动作，中间 `time.sleep(0.35)` 是 vendor 硬编码。补两层：**思考延迟**（收到→生成，随机 4~18s）+ **打字延迟**（发送前，`len/cps` 并 ±25% 抖动，默认 4 字/秒、上限 90s）。无法改成逐字输入（输入法状态不可控、候选词会出错、失败率陡增），只能靠粘贴前等待让整体时长接近真人。**这是故意变慢**，已写入 copilot-instructions 高危操作清单：用户抱怨"回得慢"时不能顺手调快 |
| 2026-10-31 | **闭合 P4-R11 + P4-R10 + P4-R12：私聊能正常对话了**。用户实测发现私聊里说「晚上好啊」Agent 装死：`DEFAULT_RULES` 写死"你在群聊里答疑，只回答与工作、技术相关的具体问题"，模型据此判定"纯寒暄不值得回复"。人设必须分场景——私聊的社交语境不同，寒暄是期待被回应的开场白。新增 `GROUP_RULES` / `DIRECT_RULES` + `rules_for(kind)`。同时补上 `recent_messages`：此前恒为 `""`，模型看不到上一句，带指代的问题（"那要是清完还满呢"）只能靠猜。新增 `ConversationHistoryQuery`，只读、按 `(occurred_at, channel_sequence, message_id)` 元组取当前消息之前的历史，`render_history` 标 `我:` / `对方:` 让模型分得清谁说的。**踩了两个坑**：① 微信 `create_time` 只到秒，用 `occurred_at < before` 时同一秒内的上一条被一起排掉、历史永远为空；② 改成 `<=` + 排除当前 id 后，还没轮到处理的下一条反而进了历史（模型看到"未来的问题"，表现就是答非所问）。正解是完整三元组严格比较，且 `find_pending` 与历史查询必须用同一套排序键。`max_chars` 也从硬编码 200 变成配置项，默认 400（实测 191/198 字两次撞线被截断） |
| 2026-10-31 | **闭合 P3-R7：发送后还原用户窗口**。vendor 的 `ensure_visible()` 为保证截图/OCR 拿到微信画面，会最小化挡住它的窗口，且**从不自动还原**（它的注释明确说批量发送时中途还原会重新挡住微信）。那是为批量发送做的取舍，而我们是"一条消息一次发送"——不还原的话用户每收到一条自动回复，VS Code/浏览器就被吞进任务栏。新增 `NEXUS_CHANNEL_RESTORE_FOREGROUND`（默认 true），在 `finally` 里调 `release_foreground(with_blockers=True)`，失败只记日志不影响"消息已发出"的判定。4 条测试（成功/抛异常/关闭开关/还原失败不改结果） |
| 2026-10-31 | **真机复验 P4-R10/R11/R12 时抓到三个新 bug**（都是"代码看着对、跑起来不对"）：① **`max_chars` 是死参数**——它只进了响应里的 `render.max_chars`，生成器仍用自己 config 的 200 截断，于是出现"响应声明 400、正文被砍到 200"的自相矛盾；`ReplyPipelineCommand`/`GenerateReplyCommand` 都没有这个字段，一路断在中间。② **字数上限与 token 上限脱节**——放宽到 400 字但 `max_output_tokens` 仍是 400，模型写到一半被硬砍、JSON 半截、解析失败，同一条消息每秒重试一次连烧 4 次调用。新增 `output_token_budget()` 让两者联动（1 汉字 ≈ 1.6 token + 96 余量）。③ **不可重试的失败在无限重试**——`DomainError` 根本没有 `retryable` 属性（`LlmUnavailableError` 那个只是写进了 `context` 字典没人读）。把 `retryable` 提为一等属性（默认 False，透传 `LlmCallError.retryable`），worker 对不可重试的失败调新增的 `ProduceResponseHandler.abandon()` 写一条 `no_reply / generation_failed:<code>` 切断重试风暴；可重试的仍保持 pending。顺带处理 `finish_reason=length` 时的残句（实测真实回复以 `\n5.` 结尾，发出去就是"消息没写完"），只在被砍的情况下剪掉纯序号残行 |
| 2026-10-31 | **闭合 P4-R8 + P4-R13**。① **成本从恒为 `null` 到可查询**：`audit.model_calls[].cost_micro_usd` 此前根本没有这个键，跑了十几次真实调用账面上是零。现在按 `ModelPricing`（微美元/百万 token，整数计算，高峰时段自动 ×2）算出来；`chat_actions.cost_micro_usd` 记一次决策的**汇总值**，可直接 `SELECT sum()`。顺手修掉一个系统性偏低：`sendable=False` 分支原先写死空 audit，于是"模型自己拒说"的决策在账面上是零成本，而那些调用都真的花了钱（实测修前 0、修后 53 微美元）。② **审计码结构化**：`reason_code` 曾写成 `model_suppressed:纯寒暄，无工作技术内容，不值得回复`——自由文本混进机器码，既不能 `GROUP BY` 也不能约束长度。现在审计码只留闭集机器码（`model_suppressed` / `output_policy_blocked:<闭集原因>`），模型原话进新列 `chat_actions.model_reason`。迁移 **0004** 顺带补了两个 2026-10-30 遗漏的索引（`ix_chat_actions_target` / `ix_messages_occurred_at` 当时只改了模型和运行中的库，新环境从迁移建库会缺），`downgrade`→`upgrade` 往返已验证。实测：4 次决策 / 3 次回复 / 合计 718 微美元（$0.000718），`GROUP BY reason_code` 正常。另把 `pricing.py` 从 `shared/infra` 移到 `shared/application`——它是纯计算 + 常量价目表，放在 infra 会迫使"用例层依赖 infra" |
| 2026-10-31 | **闭合 TD-7**：`OutboxRelay` 之前是「先用一个 session 裸 `SELECT` 领一批 → 关掉 → 逐条投递 → 每条再开 session 标记」，三步之间没有任何锁。两个实例同时跑就会读到同一批未投递行，同一条事件进 stream 两次。现在整批在**一个事务**里完成「`SELECT ... FOR UPDATE SKIP LOCKED` 领取 → 投递 → 标记」，锁持有到 commit，别人捡不到正在发的行；`SKIP LOCKED` 让并发实例直接跳过被锁的行去取后面的，不排队。`_mark_failed` 改为在调用方事务内退避（原先另开 session 会撞上自己持有的行锁，直接死锁）。新增并发测试：10 条事件、两个 relay 同时 `run_once`，断言合计恰好投递 10 条且无重复。代价是 Redis 慢时行锁持有更久，但只锁 `outbox` 已有行，业务侧插入不受影响 |
| 2026-10-31 | **闭合 P5-R0 / P5-R1 / P5-R4：记忆治理能用了**。① **谓词受控**（14 个，标量 8 / 集合 6）：自由扩展会让一年后出现几万个拼写不同的 predicate，检索与聚合全废；词表刻意偏离「职场档案」，面向水群场景（`interest` / `fandom` / `favorite_food` / `pet` / `personality_tag` / `mbti` / `zodiac` / `plan` / `dislike` / `city` / `hometown` / `nickname` / `occupation` / `age_group`）。② **集合谓词只能更新成并集**：`uq_fact_records_active` 规定同一 `(subject, predicate)` 至多一条 ACTIVE，"他又多了一个爱好"插第二行会被数据库拒绝。③ **身份用 uuid5 从 `(tenant, instance, channel_user)` 确定性派生**，并发下同一条消息被多个 worker 看到也只产生一个身份，不需要"先查再插"。④ **抽取在回复落库后同步执行**，用 `is_low_information` 预筛闲聊（实测闲聊 0 次模型调用）。⑤ **画像注入回复 Prompt**：`describe` 渲染成「称呼/城市/爱好…」，回复里真的能答出对方名字。⑥ **隐私：值敏感才拒绝整条，原文只打码**——一句话里顺带提了手机号不该连带丢掉"我喜欢摄影"，但手机号绝不能进 `text_snippet` |
| 2026-10-31 | **记忆落库踩到两个只有真实数据库才暴露的坑**（内存替身测试全绿、真库一跑就炸）：① **候选行先于事实行写库** → `memory_candidates.resulting_fact_id` 外键指向还不存在的 `fact_records` 行，直接 `ForeignKeyViolation`。改成先收集候选、写完成事实、再写候选。与「新会话先 `save()` conversation 再 `add()` message」同源。② **同秒改口**：微信 `create_time` 只到秒，旧事实与本次观察的 `valid_from` 可能完全相同，而领域层要求有效期非零长（`valid_to > valid_from`），supersede 直接抛错、更新丢失。改成把生效时间推到旧事实 +1 秒（已在源数据噪声底噪之上）。另外发现**同一消息里两条集合候选会产出「被取代的旧并集 + 新并集」两行**，改为先按谓词收敛：标量取置信度最高的一条，集合先并成一条。三项都补了集成测试（`test_memory_persistence.py`，6 条，含"故意违反部分唯一索引"的约束测试） |
| 2026-10-31 | **闭合 P5-R2 / P5-R3：更早说过的话能召回来了**。① **补齐两个 Port**：`IEmbeddingProvider`（`shared/application/embedding.py`）与 `IRerankerProvider`（`rerank.py`），适配器在 `shared/infra/embedding_siliconflow.py`，只依赖 httpx。`model_id` + `model_revision` 挂在 provider 上而不是让调用方从配置另取一份——那两份可以悄悄不一致，而这种不一致只在"检索结果莫名变差"时才被发现。② **检索管线固定三步且顺序不可换**：硬过滤（租户/会话/模型版本）→ 向量近邻 → rerank 重排。reranker 只改善排序、不做过滤，这是选型文档 §12 划的边界。③ **索引写在会话模块而不是 knowledge**：`embeddings.object_type` 显式列了 `message`，"谁拥有对象谁写它的向量"，去 knowledge 里读 `messages` 表会变成跨模块数据耦合。④ **成本控制**：`index()` 先查已存在再决定嵌入哪些，同一条消息被通道重投时不再付费。⑤ **失败方向**：嵌入/rerank 挂了都返回空，和记忆一样是增强项——它坏了最多答得笨，不该让消息卡在 pending 反复重试。⑥ **402 额度不足判为不可重试**，并把"Key 有效、需充值"写进错误信息（原始报错 `Sorry, your account balance is insufficient` 会让人以为 Key 配错了）。实测：6 条历史消息、3 个语义查询 Top-1 全对、重复索引返回 0、端到端回复里出现了只可能来自召回第 2 条的内容 |
| 2026-10-31 | **召回渲染的排序错误（实测抓到）**：`render_recalled` 最初按 `occurred_at` 升序，等于把 reranker 的第一名排到最后，检索做的功全扔。问"你家宠物最近还闹腾吗"时，最相关的"我家猫又把花盆打翻了"被排到第二位。改成「**相关性降序 + 每行带时间戳**」：时间靠时间戳传达，不靠行的先后——只给相关性不给时间会让模型把一周前的状态当成现在的，两个信息都得有 |
| 2026-10-31 | **闭合 P5-R5：遗忘真的能删干净了**。新增 `ForgetExecutor` + `POST /internal/forget`。① **三处物理删除**：`fact_records`（含 SUPERSEDED 历史，按主体+谓词不按状态筛）、`memory_candidates`、`embeddings`。② **向量按「被遗忘的值」再清一遍**——这是最容易漏的一步：事实删了但当初那句话的向量还在，语义召回照样把它捞回来。方向刻意选"宁可多删"。③ **未实现的子系统报 `not_applicable` 而不是成功**（`graph_projection`/`summary`/`cache` 目前不存在）：算成成功会让审计说谎，将来真接入时会以为历史请求已清过。同理 `completed_targets` 只记真正做完的。④ **先登记 pending、逐目标落进度、最后关单**：多存储之间没有分布式事务，崩溃时留在 pending 才是诚实信号；删除幂等，重跑安全。⑤ **审计留痕但不留内容**：`detail` 只放计数与目标名，放内容等于没删 |
| 2026-10-31 | **遗忘实测抓到两个只有真库能暴露的 bug**：① **目标按名字排序执行，`fact_history` 排在 `structured_fact` 前**——原先靠"`facts.count == 0` 就再删一次"判断是否已删过，导致第二次 DELETE 返回 0 条并覆盖第一次的结果，向量按值清理静默丢掉。改用显式 `facts_done` 标志。② **`messages` 表没有 `tenant_id` 列**（租户在 `conversations` 上），清理消息向量的 SQL 直接用 `m.tenant_id` 真库直接报错；必须 join 会话表收窄，少了这步甚至是跨租户删除 |
| 2026-10-31 | **顺手做掉 embedding 双算**：一条新消息会被嵌两次（一次当召回查询、一次当待索引内容），同一个 `(模型, 文本)` 的向量是确定性的。新增 `CachingEmbeddingProvider`（固定容量 LRU，默认 512 条 ≈ 4MB），实测 `hits=1`。两个细节：缓存键必须含模型身份（换模型后向量完全不同，混用会让相似度失去意义）；部分命中时结果要回到原位置（顺序错位的症状只是"检索不太准"，最难查） |
| 2026-10-31 | **会话内触发遗忘（先问后删）**。说「忘掉我住在哪个城市」不再需要调接口。① **不自动执行**：删除不可逆，而意图识别有误判空间（「我忘了成都的地址」不是遗忘请求），所以固定「识别 → 登记 `awaiting_confirmation` → 问 → 确认才删」。② **确认语与确认判定都不经模型**：让模型生成"要删吗"的问句，它可能在问句里自行判断删哪些、甚至在没人确认时就说"已经删好了"；而「确认/取消」是闭集短词，规则判定准确且零成本。只认**整句就是短词**——「确认一下明天开会时间」不算同意。③ **确认态落库**：放进程内存的话，重启后用户回「确认」会被当成普通消息。④ **有效期 15 分钟**：过期后回「确认」不执行。⑤ **系统回复仍写 `chat_actions`**：`forced_reply` 走 pipeline 的强制分支，不写就会让这条消息被反复重扫、反复问一遍 |
| 2026-10-31 | **会话内遗忘实测抓到三个 bug**：① **`requested_at` 用数据库 `now()`、TTL 判定用消息 `occurred_at`，两个时钟不同源**——实测「确认」永远被判过期，数据根本没删。改成登记时用消息时钟，两次时间必须同源。② **身份 `ensure` 冲突时返回派生 ID**：`(tenant, instance, channel_user)` 唯一约束冲突时 `DO UPDATE` 不改主键，若派生值与既有行不同，调用方拿着"库里不存在"的 ID 去写 `fact_records` 直接外键失败。改成 `RETURNING identity_id` 返回库里那行的 ID——**宁可让老行赢，也不分叉出第二个身份**（分叉后同一个人会有两份画像）。③ **意图预筛的断言过强**：「我忘了带钥匙」含「忘」和「我」，规则无法与遗忘请求区分，必须问一次模型。原先测试断言"不该调用模型"是错的，改成断言"调用了但没产生请求" |
| 2026-10-31 | **闭合 P5-R6 / P4-R3 / P4-R5：证据门禁真的生效了**。此前 `OutputPolicy` 只看 `Claim.verification`，而自动回复路径从来没填过 `claims`——门禁在真实对话里形同虚设。现在回复生成后抽陈述 → 绑证据 → 重跑门禁 → 验不过的句子删掉、其余照发。① **抽取范围是实测改出来的**：第一版把"具体数字、版本号、命令、错误码"也算成需证据陈述，实测让它写一条删除日志的命令时抽出 8 条陈述全无据可依、整条回复被拦；这类技术判断在本产品里没有可查语料，永远无法满足。现在只守"模型替你回忆一件没发生过的事"这一类——它有明确依据来源（画像 + 会话历史），能核验、也真的会出错。② **证据池由服务端构造**，只放本轮真的喂给过模型的材料；引用在池里本身就是一层核验，`msg` 引用仍查库核对会话归属。③ **失败方向往"少拦"倒**：抽取失败/输出坏/模型编造正文里不存在的陈述 → 零 claims，退回没有门禁的行为；一条验不过 → 删句其余照发，只有全删光才不发 |
| 2026-10-31 | **陈述核验顺带修掉三个静默缺陷**：① 核验是真实模型调用，用量必须并进 `draft.usage`，否则 `cost_micro_usd` 少算一整趟——正是 P4-R8 要防的错账。② 审计码区分：被门禁拦下记 `output_policy_blocked:unsupported_claims`，不再冒充 `model_suppressed`（两者排查方向完全相反）。③ **空输出判为可重试的 `LlmUnavailableError`** 而不是不可重试的 `invalid_value`——实测同一个问题偶发拿到 `content=''`，判成不可重试就被 `abandon` 掉，用户看到"它不回我"而原因跟问题无关 |
| 2026-10-31 | **闭合 P6-R3 / P6-R6：可观测有了**。① `GET /internal/stats` 给出窗口成本、按 `reason_code` 分布、按天趋势、本月累计与预算状态、记忆四计数（活跃事实 / 候选 / 已完成遗忘 / 已索引向量）。② `GET /internal/trace/{message_id}` 按消息 ID 还原「事件 → 消息 → 决策 → 投递」，**缺哪一环返回 null 而不是合成完整记录**——trace 的价值全在"能看出哪一步没发生"。③ **不加 `trace_id` 列**：`message_id` 在会话内唯一，join 起来就能还原端到端，比额外维护一列更不容易出现"某一步忘了写"。④ **月度预算闸**：超预算后 worker 停止生成（`budget_exhausted`），检查有 5 分钟间隔——每条消息都跑一次月度 SUM 等于给每次回复加一次聚合查询。预算没有后果就只是装饰 |
| 2026-10-31 | **给硅基流动 API Key 一个落地位置**：`Settings` 里原先只有 `deepseek_api_key`，P5-R2 因此卡住。按 DR-002「按能力分配供应商」新增 `NEXUS_SILICONFLOW_API_KEY` / `BASE_URL`（Embedding / Rerank / ASR / TTS 走这家，对话仍走 DeepSeek）。缺 Key 时整块降级不阻断启动 |
| 2026-10-31 | **真机连测抓到"只回一次"的两个根因**（`d896ac7`）。① **全屏保护静默删回复**：`skipped → break → sent_parts==0 → ACK`，把一条已生成、已花过钱的回复确认掉，日志只有一行 INFO，与"模型没生成"无法区分。改为三档语义——已发送过/熔断中/速率超限才是**故意**丢弃，全屏跳过**不 ACK**、15s 起退避重试、最多 5 分钟，超时 WARNING；多段部分跳过时靠 `part_key` 幂等只补缺段。② **配额把私聊限成"一小时三句"**：`passive_hourly=3` 把 `SendKind`（谁发起）与新增的 `SendScope`（私聊/群聊）两个正交维度压成一条线。`decide()` 的 `scope` 强制无默认值，私聊放到 300 条/时、1000 条/天，群聊 10/时、30/天；通道 `rate_guard` 同步分档（`@chatroom` 后缀判定），两层不同口径等于没改 |
| 2026-10-31 | **时延按七段时间账调参（用户明确同意）**：worker tick 3.0→0.5、通道轮询 2.0→1.0（纯工程延迟，共省约 1.8s）；`THINK_DELAY` 4~18→2~8、`rhythm` `calm`→`natural`（风控参数，省约 10s）。预期 31s→18~19s。`TYPING_SPEED_CPS` 与 `verify_target_chat` 未动。同时把「不要缩短 THINK_DELAY」这条旧规矩改写成「先算时延账 → 只动工程延迟 → 风控参数需明确同意并写回基线表」——旧写法与实际批准的基线互相矛盾 |
| 2026-10-31 | **「自己的思想」方案成文**（[心智模型 M1–M6](20-会话能力/全渠道智能会话Agent平台_心智模型设计方案_M1-M6.md)）。调研四个成熟来源：Generative Agents（记忆流+反思+规划，[arXiv 2304.03442](https://arxiv.org/abs/2304.03442)）、MemGPT/Letta（分层记忆+自我编辑+heartbeat 内心循环，[arXiv 2310.08560](https://arxiv.org/pdf/2310.08560)）、Character Card V2（角色一致性、示例对话胜过形容词）、Replika/Character.AI（关系等级+情绪衰减+model decay 作为安全设计）。核心结论：**知识图谱不在这条线上**——它解决"懂得多"，不解决"像人"；而我们已有 60% 底座（`AutonomyBudget` 的 energy 带 replenish、`ConversationState.pending_questions` 就是未了的事、`reduce()` 就是状态演化范式），缺的只有心情/关系/反思/独白四块。六个关键决策：状态进动态段不动稳定前缀（保缓存）、状态演化必须是纯函数（可重放）、内心独白与回复同一次调用产出（零额外成本）、「我的看法」与「关于用户的事实」物理隔离（防撞证据门禁）、状态只影响怎么说不管发不发（风控归代码）、状态必须衰减（不衰减必然失真） |
| 2026-10-31 | **证据门禁把人设的核心互动删了（真机对比暴露）**。私聊里被叫「肥鱼」会纠正，群聊里直接默认。查下去不是语气问题，是**抽取器把「是鲸鱼宝宝啦」判成"关于对方/本次对话的无据陈述"删掉**——自我称呼是角色设定，本来就没有证据可查，必然判无据；而抽取是模型调用，抽中与否还抽风（三次里两次抽到、一次没抽到），于是"同一套人设、两个场景行为不一致"，极端情况下整条回复被删空 → `no_reply`。修法：`_SYSTEM_PROMPT` 明确排除「助手关于自己的说法」（含具体误判例子）。同时把群聊规则里"**可以**轻轻纠正一句"改成"**必须**纠正一句"——旧写法是可能性不是约束，按 W3 的老教训模型不会执行。回归测试守两处：prompt 里的排除句、GROUP_RULES 里的「必须」 |
| 2026-10-31 | **人设从代码里搬出来（`config/personas/ds_whale.md`）**。此前 `AutoReplyConfig.persona` 取内置 `DEFAULT_PERSONA`（"直接、简短、不说客套话"），`Settings` 里**没有任何 persona 配置项**——换人设只能改 Python、重跑 mypy。新增 `NEXUS_AGENT_PERSONA_FILE`（文件缺失回退并打 **ERROR**，绝不静默回退）、`NEXUS_AGENT_DISPLAY_NAME`（通道启动自检比对真实微信昵称，不一致只 WARN）。人设三层分离：身份/语气进 persona，契约留在 `*_RULES`（`rules → persona` 的顺序让契约天然优先）。**`_IDENTITY_RULE` 删掉"普通人"**——它排在 persona 前面，会压掉「鲸鱼宝宝」。群聊加社交距离约束（话更短、不主动撒娇），但保留「肥鱼→鲸鱼宝宝」这个纠正互动。真 LLM 四探针零禁用词命中：具体偏好 / 不出戏 / 关心落到具体事 / 被叫肥鱼会纠正 |
| 2026-10-31 | **W5 真机复测抓到两个问题并修正**。① **半合并**：静默窗 1.5 秒远小于实测打字间隔（3~6 秒），而且只在"已看到第二句"时才等，导致对方连发三句只合并了前两条。改为**无条件去抖**，窗 1.5→6.0、上限 10→20、轮数 3→4；单条消息平均多等约 1 秒，明确接受。"半合并比不合并更难理解"记入 W5 风险表。② **人设自相矛盾**：私聊/群聊规则里**从来没写过"你是个什么样的人"**，模型用"我是语言模型"填空，于是同一轮里出现「我不吃东西，没法陪你涮」+「番茄锅我完全能吃」，并且 90 秒内把「几点？」问了两遍。新增 `_IDENTITY_RULE`（会吃饭、有自己的口味、别说自己是程序）与 `_CONSISTENCY_RULE`（不自相矛盾、不重复问）。真 LLM 复测：3 条连发 → 1 次调用 / 1 条回复 `火锅，辣的。清汤那种没什么意思。` / 3 行审计 |
| 2026-10-31 | **W5 消息聚合落地（读完整再回）**：worker 从"一次一条消息"改成"一次一个轮次"。`PendingTurn` + `select_turn()` 挑批（同会话、群内遇非 directed 即止、超上限取最后 N 条），`render_turn()` 渲染整批，`chat_actions` 批尾写 `reply`、其余写 `merged:merged_into:<批尾>`、超额写 `merged_overflow`。静默窗 1.5s **吸收进已有 `think_delay`**，单条消息零额外延迟；硬上限 10s 防话痨永不回复；媒体立即 flush；遗忘确认逐条判定不参与合并。真链路（真实 DB + DeepSeek）验证：连发 3 条 → 1 次调用、1 条回复、3 行审计、配额只算 1。实现中被真实链路纠正两处：快照条数必须是 `2×上限`（否则溢出消息看不见）、`HistoryCursor` 必须用**批首**（否则同批消息在 Prompt 里出现两遍）。测试 573→582 unit+contract、集成 +3 |
| 2026-10-31 | **W5 调研成文**：对照 OpenClaw（debounce 2000ms / whatsapp 5000 / telegram 300ms、媒体立即 flush、控制指令绕过）、Chatwoot Captain（延迟 job + 执行时跳过过期任务）、n8n debounce 节点（Max Wait Time / Max Messages / Redis Lua 原子）、AstrBot combine-messages（指令不合并）、语音 agent endpointing（静默阈值 + max wait + 语义端点检测），提炼出六条被独立验证的规则，写成《微信聊天功能开发清单_W5》 |
| 2026-11-02 | **W6 心智模型 M1–M6 落地：让她「一直是她」**。新增 4 张表（`agent_moods` / `relationship_states` / `agent_thoughts` / `agent_reflections`，迁移 0005，与 `fact_records` **物理隔离**）、`domain/mind.py`（`Mood`/`Relationship`/`TimeBand`/`settle`/`feel`/`ReflectionGate`，全部纯函数可重放）、`application/mind.py`（`MindService` / `MindSnapshot.render` / `ReflectionWriter` / `ReflectionRunner`）。状态走**动态段**（`## 此刻的你` 排在记忆与历史之前），稳定前缀一个字不加，缓存不受影响。心情与关系由模型在同一次调用里顺带自评的 `feeling`（闭集六值）驱动——关键词猜情绪误判率太高，而多一个字段是零额外调用零额外延迟；代码仍掌握全部边界（闭集、增量表、衰减、只影响怎么说不影响发不发）。`thought` 与回复同一次产出、落 `agent_thoughts`、**永不进 outbox**。真模型探针（`scripts/probe_mind.py`）抓到两处「看起来对、跑起来空转」：① 增量 0.08~0.18 太小，四轮挑衅后注入文本**逐字相同**，等于注入空气 —— 提到 0.12~0.30 并把 `explain()` 从三档拆到 valence 五档 × patience 四档；② 耐心 4h 半衰期会让**一个人**的气污染她对**所有人**的态度（迁怒），改为 90 分钟。修完：生人 `在啊` vs 熟人 `在。/ 你倒是冒头了，这几天没声没息的`；挑衅四轮 `neutral→annoyed→annoyed→warmed` 且注入文本逐轮变化。M2（记忆流重要性）**本期未做** —— 先证明有收益再动贵的链路。662→664 unit+contract、119→126 集成 |
| 2026-11-02 | **M7–M11 心智模型第二阶段落地：从「有状态」到「有社交」**。真机连测（16 次决策、13 条独白）暴露三件事：① 心情被线性累加打到 `(-1.0, 1.0, 0.0)`，每轮注入「已经很不耐烦了」，用户原话是「回答很生硬，氛围很冷」；② 群聊里她答完一句，对方追问「你生气了吗」因为没 @ 就完全不理；③ 拍一拍 sender 是 `unknown`、正文是「有人拍了拍你」，被当低信息量系统消息整条丢掉。改法：**心情从「增量累加」改成「朝目标点做指数移动平均 + 习惯化」**（依据 ALMA 分层情感模型的饱和与习惯化机制），`annoyed` 的渐近线是 −0.45，`-1.0` 从结构上不可达；新增**表达策略层** `CopingStyle`（阴阳 / 卖萌装委屈 / 短怼 / 冷落），注入的是「烦了该怎么表现」而不是「你有多烦」，并明确禁止用冷场表达情绪；`attitude`（12h，跟着 wxid 走）与 `warmth`（7d）分轴，表达强度 `severity = 0.7×对他的态度 + 0.3×我的心情`，**心情差不会迁怒朋友**；对话粘性用邻接对规则（同一人 / 10 分钟 / 3 连轮 / 别人被 @ 时不接），`derive_turn_context` 从已装配历史算、不额外查库；拍一拍走模板池零模型调用，额度落 `nudge_log`（5 分钟/人、30 次/天、≥3 次转玩笑拒收，且**模板去钱化**——原稿的收费玩笑有交易隐喻风险）；反思输入改成**按人跨所有会话聚合**（事实本来就跨会话，缺的一直是反思）；证据门禁加**四类禁入清单**（自我状态 / 玩笑反讽 / 自我称呼 / 对对方情绪的推测）。实现中被真跑纠正三处：档位粒度又落在不可达区间（怼一次和两次注入同一句话）、`ATTITUDE_ALPHA=0.5` 让一句道歉把态度从 −0.39 翻到 +0.10、拍一拍不能往 `SystemPart` 加字段（`additionalProperties:false`）。真模型探针四轮：coping 前三轮 warm、第四轮 tease_back，**无一轮变冷、无误入 stonewall**；第三轮独白「刚才冲我那股劲儿原来是外面受的气，行吧，那也不能白冲我」。664→695 unit+contract、126→128 集成、通道 128→133 |
| 2026-11-03 | **P1–P5「她自己的偏好」与主动发起落地：她终于有「我是谁」**。查证发现现有的兴趣分**语义本身是错的**——`interest_terms(channel_user_id=发送者)` 算的是「这条消息和**发言人**在乎的东西有多像」，可群里 A 聊他自己喜欢的摄影，她凭什么插话？真人是「这事**我也**在乎」才接话。于是①偏好分家：用户画像回答"他是谁"（`fact_records`，进证据池），她的偏好回答"我是谁"（`config/preferences/ds_whale.json` 种子 + `agent_preferences` 长出来的，迁移 0007，**永不进证据池**）；②兴趣分换主体，喜欢项走 embedding 逐条取 max，厌恶项改走**字面模式**；③G1–G5 五道闸门防回音室（新偏好只能来自「别人推荐 + 她当时 pleased/warmed」，她自己的话不算——这是命门）；④`domain/hanging.py` 检测悬着的话头，私聊可主动补一句。**真机实测推翻了方案里的两处结论**：阈值 0.58 是假的（那轮"最高分"其实是厌恶项的分，喜欢项从未胜出），真实分布是相关 0.698~0.791 / 不相关 0.481~0.581，正确阈值 **0.64**；厌恶项不能用 embedding——`你在干嘛呢` 被判成 0.696 的「被问是不是 AI」、`这道题好难啊` 被判成 0.673 的「被当工具」，这不是阈值能修的，是"第二人称句子和关于她的话在向量空间里本来就挨得近"。还抓到一个只有真 probe 才看得见的 bug：`tuple(str(list))` 把 `topics` 拆成了单个字符，**单测和 mypy 全绿**，只有真 embedding 的分数乱飘才暴露。真模型探针：连问五次「你喜欢吃什么」，4/4 落到具体口味（火锅牛油 + 芝士蛋糕），第四次回「这都第五遍问啦，你是不是根本没在听我说话」——有脾气，不是 FAQ。P5 默认关闭（`NEXUS_FOLLOW_UP_ENABLED=false`），群聊主动开口仍不做。785→824 unit+contract、128→137 集成、mypy 112→174 文件 |
| 2026-10-31 | **发现并修掉主动配额的计算漏洞**：发送账本原先只把 `reason_code='interest_match'` 记成主动，于是 P5 的 `follow_up` 被记成被动，`proactive_daily=1` 永远数不到它——症状是"她一天之内反复主动找你"，而配额日志显示一切正常。改成理由码集合 `{interest_match, follow_up}`，并明确 `continuation` **不算**主动（那是对方挑起的对话，且自己有 3 连轮硬上限）。补两条集成测试钉住。**以后每加一条"没人点她也开口"的路径，都必须加进这个集合** |
| 2026-10-31 | **群聊兴趣接话落地：四条限制 + 影子模式**。用户拍板「先影子观察，明天审记录再决定真发」。四条限制：**B** @ 了别人的消息不接（插进别人正在进行的对话比接错话题更招人烦）；**C** 群里必须「还热着」（30 分钟内 ≥2 条别人的消息，含当前这条——死群里突然接旧话题是最强的机器指纹）；**D** 主动插话字数收紧到 **40**（被动是 200，字数连带打字时长）；**E** 全局每天主动 ≤ **15** 次（单群 1 次/天只能保证她在一个群不吵，群一多就线性放大）。影子模式落到 `produce_response`：不写 outbox、**不推进 `last_agent_action`**（否则「其实没说话」却触发冷却，把真回复拦掉）、记 `kind='no_reply'` + `reason_code='interest_shadow'`、打算说的话进 `model_reason`（`would_say:` 前缀）。**默认 `interest_shadow=True` 是刻意的失败方向**——忘了配这一项时得到的是「判断了但没说」，不是「按未验证的标准开口了」。真机验证：`no_reply / interest_shadow / would_say: 牛油锅还问什么，去啊，我这就饿了`，outbox 0 条、决策标记 1 条、主动额度 0。837 unit+contract / 144 integration |
| 2026-10-31 | **决定：群聊兴趣接话先开影子模式**（用户拍板）。她照常算分、照常写 `chat_actions`（`reason_code='interest_shadow'`）但**不发送**，3 天后（**2026-11-01**）看命中原文再决定是否真发。已写入 §9 第 25 条，含审查 SQL 与合格线。同时确定四条限制：`@别人` 的消息不接、群里必须"还热着"（30 分钟内 ≥2 条别人的消息）、主动插话字数单独收紧到 **40 字**、全局每天主动总次数上限 **5 次**。新增启动脚本 `start-nexus.bat` / `stop-nexus.bat`（6 项启动前体检；停止只杀 8000 端口进程与命令行含 `nexus_channel_wechat` 的进程，不按名字杀 python） |
| 2026-11-04 | **权限与准入方案成文（[AC1–AC8](20-会话能力/全渠道智能会话Agent平台_权限与准入_AC1-AC8.md)）**。核对现状发现 **NexusCore 里没有权限模块**："谁能跟她说话"只有通道侧 env 白名单（改一次要重启、平台侧完全不知道、无黑名单/无加减/无留痕），旧的 owner/白名单在 fishDev 里是"TOML + 本地面板"。方案：新建 `access` 模块（`access_roles` / `chat_grants` / `admin_commands`，迁移 `0008`）；创造者按 wxid 从环境变量绑定，**指令永远改不了"谁是创造者"**；指令只在私聊生效（群里 @ 也不认），精确 id 免确认、按名字解析必须确认（名字→id 的映射会过期）；确认语是确定性模板，执行前用 `UPDATE ... RETURNING` **原子消费**那一行，两次确认只执行一次；准入闸只建在 `ProduceResponseHandler.handle` 一处（普通回复/强制回复/拍一拍/follow_up/兴趣接话/调试接口全覆盖），拒掉时必须写 `chat_actions` 否则会被反复重判；通道侧新增 `GET /internal/access/policy` 30 秒轮询（拉取失败沿用上次，**绝不退化成全放行**）。调研依据 OWASP AI Agent Security / LLM06 Excessive Agency、OpenAI Agents SDK `needs_approval`、LangGraph interrupt、MCP 工具标注 |
| 2026-11-04 | **文档分目录（只搬文件，不改名）**。诊断：15 个 22~35 字同前缀长名文件平铺，而本文件已经 121KB——根因不是「没分文件夹」，是**没有索引、也没有归档桶**（被推翻的结论无处可放，只能堆在活文档末尾）。按**生命周期**分桶：`docs/` 顶层只留活文档（本文件 + 数据库设计），新增 `docs/README.md` 作唯一入口（按「我要做什么」索引）；`10-架构与决策`（5 篇）/ `20-会话能力`（6 篇）/ `30-交付与运维`（2 篇）/ `90-归档`（空桶 + 归档规则）。取舍：**不按技术主题拆**——M1-M6 与 M7-M11、W1-W4 与 W5 是同一能力的不同批次，拆开就得跨文件夹找；6 个文件开 6 个文件夹等于没分。用 `git mv` 保历史，19 处相对链接按新位置重算，并修掉一条**原本就断**的链接（`config/personas/README.md` 的 `../docs/` 少一级）。新增 `scripts/check_doc_links.py`（59 条本地链接、0 失效）：分目录之后相对链接是唯一会**静默**烂掉的东西——CI 不跑 Markdown，ruff 也不看 `.md` |

---
| 2026-11-01 | 完成 AC1–AC8：角色/名单、两步确认、准入闸、策略 API、自然语言指令与 CLI；0008 自动生成并在隔离库往返验证，两条 access 集成测试通过。常规 gate 893 unit+contract、通道 140；79 条 synthetic eval 全过（成本 10,057 微美元）。未发送真实微信消息，代码未提交。 |
| 2026-11-01 | 本机真实验证准备：确认目标库已在 0008；从唯一有效私聊 allow 的 wxid 绑定 creator，配置本机 owner/token，并重启平台。`/health` 显示 access enabled/owner bound；active creator=1、operator=0，原有聊天 allowlist 未改。通道为 `uia` 且当前未启动，尚未发真实消息。 |
| 2026-11-01 | **W5 群聊兴趣连发实现**：保留 directed-only `select_turn()`，新增同群同发送者、非 directed、受静默窗约束的兴趣批次；偏好一次加载、逐条 embedding、取批内最高命中；shadow 批次逐条留账且不写 outbox。Settings 默认统一为 6s/20s/5，`/health.message_merge` 暴露生效参数。899 unit+contract、全量 mypy、15 条分层契约、定向 Ruff 与 67 条文档链接检查通过。W5 7-case synthetic 15/19 覆盖、无 judge/generation 错误；W1 79-case 合成评估阈值通过，记录 1 次空模型输出。评估总成本 12,839 微美元；未运行清理开发库的 full gate、未实际发送微信消息。 |
| 2026-11-01 | AC-3/AC-5 目标解析补齐：新增 loopback Bearer 联系人精确查询（nick_name / remark / alias / username，参数化、最多 6 条，不用模糊 search_contact）；未找到与重名使用不同 reason_code，wxid 查询说明走确定性模板；确认协议保持不变。只用 fake contact DB 验证，未查询真实联系人库；运行中的服务尚未加载这版代码。927 unit+contract、143 channel tests、15 条分层契约通过。 |
| 2026-11-01 | 修复权限指令目标解析：新增 loopback Bearer 精确查询本机 contact.db 的昵称/备注/微信号映射，wxid 仍为名单主键；区分未找到/重名/查询不可用，提供确定性 wxid 帮助。没有执行真实联系人查询或操作微信；运行中的旧进程尚未加载代码。927 unit+contract、143 channel tests、15 条分层契约、受影响文件 mypy 通过。 |

| 2026-11-01 | **修复记忆归属与人设重复表达**：`memory_candidates` 增加 `source_message_id`；写入前核对引文必须来自当前消息且未被引用，并要求明确自指/偏好；旧无来源事实不注入、再次自述时可 supersede。增加会话内承诺账本，只有按明确格式提出并确认才保存，可查询、结清并由遗忘流程删除。情绪表达删除卖惨引导，普通私聊目标 ≤60 字，长答复分条；操作情绪/道歉四轮探针回温。932 unit+contract、全库 mypy、15 条分层契约、Ruff、67/67 文档链接、迁移 round-trip 与 8 条隔离 PostgreSQL 集成用例通过。101-case eval 全门槛通过；4 次真实模型 eval 总成本 48,289 微美元。运行库仍在 0008，未重启正在运行的旧服务，未操作微信。 |
| 2026-11-01 | **修复拍一拍不回复与群聊续聊被主动额度误拦**：真机只读 trace 显示拍一拍事件和目标身份映射正确，但固定模板被回复后的陈述核验误判为 `unsupported_claims`；现对 `system_action` 跳过该核验，并将审计码记为 `nudge_<verdict>`。同一说话人在 Agent 回复后 10 分钟内续聊，曾被错误计入主动额度并记为 `proactive_suppressed`；现按被动回复核额度，并避免把续聊误设为主动长度/影子模式。新增 3 条回归测试；unit+contract 935、全库 mypy、Ruff 通过。当前已运行的平台与微信通道仍是修复前启动的进程，未重启、未操作微信。 |

| 2026-11-01 | **AC-5 / P4-R5 回复闭环修复**：复现“踢出白名单”落普通聊天、无待确认的确认消息被模型伪称已执行，以及本轮消息缺失于证据池后的整轮静默。明确自然命令优先确定性提议，目标精确解析；失败明确未修改；确认不抢遗忘/承诺，管理消息不合并。补全本轮证据；必回整轮删光最多重生成一次并严格再核验，失败给系统短提示，保留原参与决策、单次预算推进、逐条审计和全部已返回模型用量。六步 gate 前测曾通过（1001 项）；最终工作树 1003 unit+contract、全库 mypy 215 文件、定向 Ruff、15 分层契约与 67 条文档链接通过；sender/consumer 48 项通过。末次全量闸门被并行开发的两处文件未格式化阻断，未擅改或提交。79 条 synthetic 真模型评估前后均达标，后测漏回/误回/越权/超长/退化均 0，复读率 0.0976；与项目及本轮前测基线比较，合计费用 13,669 微美元。发送昵称缓存补丁此前已安全加载，后续 mother 发送恢复；底层 Windows 联系人缓存替换并发冲突不宣称根治。本次平台新补丁未重启加载，未操作微信、未改实际名单，未跑会清库的 full gate。 |

| 2026-11-01 | **W2 发送焦点事故修复**：21:40:42 日志显示聊天输入框不暴露内容却跳过校验；用户观察到回复落进搜索框，21:40:50 回读因联系人缓存 WinError 5 未确认，消费者已 ACK 防止重复。`Control.SendKeys` 会调用 SetFocus 但不确认成功，驱动原来又忽略控件点击失败。已删除任意 Edit 的聊天框兜底，粘贴/回车前核对已知聊天框身份、真实焦点、目标及严格内容匹配；支持 TextPattern，无可读内容则失败关闭。通道固定 UIA-only，禁止坐标快速路径、OCR 兜底和内部发送重试，数据库前水位不可用则不开始 UI 输入，打字等待后重查会话。源码方法 fake 回归与通道全套 188 项通过，定向 Ruff/mypy 与 vendor 语法检查通过；全通道 mypy 被并行 consumer 测试两处错误阻断。用户确认微信已退出并授权暂停，检查无平台/通道进程；未启动、未补发、未改节奏/打字速度/窗口几何。联系人缓存 Windows 替换并发冲突仍单独待修，本次不宣称根治或真机验收完成。 |

| 2026-11-01 | **W6 鲸鱼娘整体一致性调整**：用户确认 DSH 社区大肥鱼为目标，原创人设 348 字；统一昵称接梗、偏好、情绪评价与拍一拍意象，角色自述防误杀而用户经历仍核验，认真身份询问如实区分。移除普通求助/外号的厌恶，不改状态阈值、权限、记忆数据和发送节奏。新增 17 条回归，gate 1020；角色 12/12、实际新设定事件 12/12、真实向量 11/11、口味 5/5，恶意后反应/道歉回温且状态注入变化；最终 79 条普通回复全部门槛通过，文本检查与同集前后比较完成。未重启服务或操作微信，旧历史未清空，真机验收待用户进行。 |

| 2026-11-01 | **W6-R1 可信身份与微信社交学习**：应用开发者由配置和 access 联合核验；本人认可的称呼按场合使用，全部分条自身回采后推进熟悉，私密印象限定来源。完整遗忘覆盖新旧关系、名称及旧来源向量；新增三表迁移 `21c045e7ae9f`，独立 SQL 21、迁移往返/漂移检查通过。最终 gate 1099、15 分层契约、全平台含脚本 mypy 242、社交模型 12/12、普通合成回复 79 条门槛全通过；实际文本复核发现身份话题混淆和禁止词被复述，收窄全局身份规则、动态资料改为简短职责事实，并增加检测正反回归。目标库已加法迁移、本地社交与相关群聊开发者认知已启用，未启动或发微信、未清真实库、未提交。B站及跨平台绑定未实现，真微信验收待用户进行。 |

| 2026-11-01 | **P3-R4 / W6-R1 23:41 漏回复修复**：只读取证确认拍一拍已生成，联系人缓存 `os.replace` 遇 Windows 活跃 SQLite 读句柄失败，发送前水位缺失的确定未发结果被误 ACK。改为读取器隔离、不可变版本快照及关闭后回收，保留密钥路径；内部发送尝试阶段区分回车前拒绝与回车后不确定，消费失败15秒起退避、五分钟期限、逐段幂等及实因告警。私聊队列仅有情绪尾句，原稿未保存不作唯一原因断言；合成复现称呼提议片段误抽，复用专用问句解析排除，历史与相邻事实仍核验，完整两段入队回归通过。gate1112、分层15、mypy226；通道208，定向类型/Ruff/vendor语法通过；专项真实模型6/6，79条合成普通前测门槛全通过并与现有基线共有78条比较。用户确认关闭后离线开发，未重启、未补发、未清真实库、未提交，补丁后真微信待验。 |

| 2026-11-02 | **M6 午夜时段与日界修复**：用户实测凌晨被认成早上；复现本地00:02经 `now.hour+8`成08:02，系统Clock已是北京时间。固定偏移转换保留同一绝对时刻、支持任意带时区输入与分钟，朴素时间/非法偏移明确DomainError；拍一拍及反思日界复用，阈值与Clock不改。新增25条正反/边界回归，实际生成请求只在动态段注入深夜，当前生产Clock00:08判late_night；gate1137、分层15、gate mypy227，全平台含脚本mypy243通过。最近发送报错为00:01:33目标打开失败，外层15秒退避后00:01:57已成功，未定位更细UI根因、不放宽发送门禁。用户确认关闭后离线修复，未重启/补发/清真实库/提交。 |

| 2026-11-05 | **W6-R2 C 来源谱系／助手回采防复活与 D 已回采问句义务**：新增`agent_preference_sources`、`agent_reflection_sources`与`social_delivery_sources`；偏好按存活来源重算，反思限定同租户／渠道；已确认助手回采按实际引用的多条消息来源关联。纠正／遗忘后失效回采从近期历史、向量召回及证据过滤；回采歧义不猜源；保护开启时无来源记忆和未关联旧Agent消息fail-closed排除。D新增feature-flag控制的`AgentQuestionAsked`状态，只在明显问句的分条回复完整回采后登记，最多20条、不存正文、同人10分钟内可答并按额度清账。unit+contract **1427 passed**，四组隔离PostgreSQL **83 passed**，mypy256、15条分层契约、全量Ruff及改动文件格式通过；三条有效新增迁移upgrade/downgrade/upgrade与两次漂移检查通过，head=`5e21a18b5ab8`（另有一条无schema操作revision）。标准gate仍因并行P3-R2的`agent.py:76`格式未通过首步；未改该文件、未启动平台／微信、未发送聊天。C遗留群聊转述／旧无关联回采、遗忘恢复与UI发送竞态，以及D真人自然度／回采验收仍未完成。 |

| 2026-11-06 | **P3-R2 群聊图片、type47 元数据与会话绑定密钥自动刷新**：fishTest `:798`–`:800` 三张相册图均本地读取成功，前两张产生视觉回复（530／536 micro-USD，dry 未真实发送）、第三张受 `continuation_limit` 抑制；`:794`–`:796` 与 `:474`／`:475` 属本地媒体未就绪。群聊 type47 元数据为 Zstandard 压缩且正文带发送者前缀，新增共享有界解码＋精确前缀剥离（`message_payload.py`），修正后旧行可解析出唯一 emoji MD5。确认 DPAPI 密钥按账号／实例／版本／微信进程会话绑定：仅重启 Nexus 服务不需更新，微信或整机重启后需重初始化。按用户授权新增默认关闭的 `NEXUS_CHANNEL_MEDIA_KEY_AUTO_REFRESH`，仅微信通道启动时用固定 `:476` 本地 V2 样本监督初始化；失败拒绝启动通道。通道离线测试 **333 passed**、改动文件 Ruff lint/format 与 mypy 通过；未改 schema。B1／B2／B3 与动图解码仍未完成。 |

| 2026-11-09 | **P3-R2 语音听懂 + 引用消息类型化**：用户发了一条 2 秒真实语音，第一次让语音链路可验证。事实：`VoiceInfo.voice_data` 是**明文 SILK v3**（3,794 字节，不需要媒体密钥），`silk-wasm` 解出 2,100ms PCM，硅基流动 `SenseVoiceSmall` 返回中文文本。**否决 pilk**：GPL-3.0（本项目 Apache-2.0）+ 需要 MSVC 编译；改用 **MIT 的 silk-wasm**（wasm 随通道包内置，234KB，已验证 wheel 含四个文件）+ 最小 Node 子进程，README 环境要求加 Node ≥18。失败方向全部往降级走（Node 缺失/解码失败/ASR 失败都保留 `[语音]` 占位，ASR 402/401/422 判不可重试）。隐私：默认关闭、仅白名单、临时 silk/pcm 用 TemporaryDirectory 清掉；**ASR 花费暂不进平台账本**（已知偏差）。测试 fixture 用合成 SILK，**不提交真实用户语音**。另按用户要求检查"引用消息"场景：扫 278 条引用，`non_text=0`（本机还没人引用过媒体），但代码确实只写 `[非文本]`；已从 refermsg 解析出 `type`/`svrid`/`createtime` 并新增 `media_kind`，占位细化为「[引用了一张图片]/[引用了一条语音]」。**真正读取被引用的媒体还没做**——refermsg 没有 local_id，要用 `svrid` 反查，等一条真实样本验证。通道 **369 passed**、平台 gate 6 步全通。 |

| 2026-11-09 | **P3-R2 事故修复：动图"只在开头采样"**：用户发杰哥动图，她回"这背影一看就是死磕屏幕呢"——把梗图当成了背影照片。查库确认链路是通的（`:582` 有 2 个 image part + 1 条 `media.observed`），但从 Redis 取回那两帧是**两张几乎一样的背影**，而收藏目录里同一张表情有 **33 帧、末帧才是正脸回眸**。根因：`_wxgf_frames` 当时用 `-frames:v max_frames+1`，于是采样是在"已经裁掉的前 3 帧"里做的，不是在全片上做的——`_sample_indices(3,2)=(0,2)` 永远是开头。GIF/WebP 走 PIL `n_frames` 一直是对的，**只有 wxgf（HEVC，微信动图表情主流容器）从第一天起就是错的**。修复：`MAX_SCAN_FRAMES=120` 先解一段全片再等距采样（扫描期单独 48MB/20s 预算），`MAX_FRAMES` 2→3 让首/中/末三点都进模型；新增回归"33 帧里只有末帧是亮的，旧实现必然抓不到"；真机复验同一 md5 第 3 帧就是正脸。顺带修第二个问题：`ImagePart.is_sticker` 通道一直有、平台 `load_images` 却丢了，导致模型不知道"这是梗图"只会描述画面——新增 `has_sticker_image` 把"认得出就玩梗、认不出就说不太认得、别当照片描述"写进 `media_note`。**诚实的边界**：认不认得出具体梗仍是模型先验问题，我们只保证"给它关键帧 + 告诉它这是梗图"。通道 **349 passed**、unit+contract **1441 passed**，双向 Ruff/mypy 通过。 |

| 2026-11-09 | **P3-R2 视频封面接入（语音阻塞）**：视频消息以前只有 `[视频]` 占位。实测本机 `msg/video/**` 18 个文件**全是 `<id>_thumb.jpg`、0 个 mp4**（原视频只有点开过才下载），而 `packed_info` 里就夹着 32 位视频 id、**7/7 条视频消息都能命中封面**。新增 `local_videos.py::LocalVideoThumbnailReader`（跨月回退 3 个月、有界）把封面当一帧图送视觉，并在 image part 上加 `caption="这是一段视频的封面（只看得到这一幕，不是全部画面）"`；平台侧 `images.py::image_captions` 把 caption 拼进 `media_note`，用的正是契约里已有的 `ImagePart.caption`，**不动 schema**。两个细节值得记：①封面是明文 jpg，**不需要 DPAPI 密钥**，微信重启也读得到；②视频消息的 `type` 实测值是中文「视频」而不是 `"43"`，白名单漏写这个值就永远命中不了。真机验证 7/7 读出封面（288×288 ~ 735×413）。**语音这一项明确不做**：SILK v3 需要新解码器 + ASR provider，而本机 200 个会话里 **0 条语音消息**，没有样本就无法验证，不写看起来能跑却证明不了的链路；解除阻塞只需你在白名单会话发一条语音。通道 **348 passed**、unit+contract **1440 passed**，gate 6 步全通。 |

| 2026-11-09 | **事故：集成测试清空真实库，已恢复**：本人误跑 `pytest -m integration tests/integration/test_reply_persistence.py`，其 fixture 首句 `TRUNCATE outbox, chat_actions, autonomy_budgets, messages, inbound_events, conversations CASCADE` 打在 `.env` 的**生产库**上，清空会话 4 个、消息 6521 条、决策审计 6521 条。同类的坑文档里已记过一次（§9.3），仍复发，所以这轮改了根因而不只是道歉。**根因修复**：新增 `tests/conftest.py`——配了 `NEXUS_TEST_DATABASE_URL` 就把它覆盖到 `NEXUS_DATABASE_URL`；没配则**跳过全部 integration**（fail-closed）。已建专用库 `nexus_test` 并迁移到 head；用 canary 行验证过：9 条集成用例跑在测试库后生产库 canary 仍在。**数据恢复**：写两个跨 venv 的脚本（读库要 psutil/zstandard、写库要 asyncpg，塞一个 venv 会污染锁文件）——`channels/wechat_desktop/scripts/export_history.py` 从微信本地库只读导出 JSONL，`scripts/backfill_messages.py` 幂等写回（`ON CONFLICT DO NOTHING`，重复跑插入 0 条）。因为 `message_id = {chat_id}:{local_id}`，**397 条旧向量按 object_id 自动复活、没有重新嵌入**；24 条 `memory_candidates` 的来源链 24/24 接回（其中 5 条来自已移出白名单的群，用 `--only-message-ids` 精准补）。回填必须同时写 `chat_actions`（新增闭集码 `history_backfill`），否则历史消息会被自动回复当成新消息反复回复——已验 `pending_without_action=0`。gate 6 步全通。 |

| 2026-11-09 | **P3-R2「她记得那张图」：图片观察落回消息**：修掉"看完就忘"——历史里图片只渲染成 `[图片]`、图片本体存 Redis 1 小时过期、追问回看只有同发送者 5 分钟窗口，所以隔几分钟问"刚才那张图"她只剩占位符，用户体感是失忆。做法：`if command.images` 时才在指令里多要一个 `image_gist`（≤40 字，只写实际看到的，无图轮 Prompt 逐字不变）；`reply._parse` 把它当"顺手给的备注"，缺失/超长都不判失败；`MessageRepository.attach_observation` 把 `media.observed` 段追加到**图片消息自己**的 `content.parts`（不新建表，让历史窗口/证据池/遗忘按值清理都走同一条路）；历史渲染成「（你当时看到过：…）」而不是"图片内容是…"，避免她把人设染色的印象当事实断言。两个决定值得记：①写观察必须用**独立事务且在主事务提交之后**——在主事务里 try/except 没用，PostgreSQL 会把事务标记 aborted、commit 照样失败；②`recall._plain_text` 只取 `text` 段，所以观察**不进向量召回**（二次嵌入与"已索引不重复花钱"冲突），跨窗口仍会忘，已记为限制。新增 6 单元 + 1 真库集成（手写 JSONB 拼接只有真库能证明 `parts || [observation]`、幂等、原 image 段还在），unit+contract **1439 passed**；`eval_reply --synthetic-only` 跑两次，第一次 `overreach 0.0127` 未达标、第二次 0.0，属模型抖动（无图轮 Prompt 未变，有单测断言）。 |

| 2026-11-09 | **P3-R2 动图多帧理解落地 + 真机探针纠正文件优先序**：动图不再一律拒绝，`media_codec.normalize_frames` 按 `MAX_FRAMES=2` 等距采样（首尾必取；wxgf/HEVC 走 ffmpeg 多解一帧，GIF/WebP 走 PIL `n_frames`），静态图仍只返回 1 帧、`decode_isolated`（无 `--frames`）保持"动图报 `image_animation_unsupported`"的旧契约。契约不新增字段：**同一条消息多个 `ImagePart` = 一张动图的采样帧**（`ImagePart` 是 `additionalProperties:false`，加帧字段会传播到所有通道）。通道读取器改为返回帧元组，`ImageEventMapper` 每帧上传一个 Part 且一帧失败不连累已成功的帧；平台 `images.py::_apply_frame_budget` 按**消息条数**分配预算（每条先保 1 帧，余量优先给动图），一轮 2 条正好用满 3，3 条则各留 1 帧并写明"你只拿到了其中一帧"。另修三处隐患：`run_bounded` 输出上限按帧数放宽、收藏表情歧义判定改为逐帧摘要一致、`_h.dat` 一帧失败不再终止。**真机只读探针（23 对 `Img` 同源文件）推翻旧优先序**：14 对两者逐字节相同，8 对不同中 4 对是"`_h.dat` 1 帧 / `.dat` 2 帧"，另有 2 对 `_h.dat` 本身读不了（9.7 MB 超上限、MPO 变体），即**旧实现把别人发的普通动图系统性当成静态图**；已改为 `.dat` 优先、动画优先、静态取像素面积更大者。新增/改写 10 条回归（含真 ffmpeg 3 帧 HEVC），通道 **345 passed**、unit+contract **1433 passed**，Ruff lint/format 与 mypy 通过。**待真机确认**：服务需重启（现跑旧代码）后再用大号发动图。 |

| 2026-11-09 | **P3-R2 修复"部分媒体失败连累整批"**：用户连发动图表情 `:573` 与静态表情 `:574`（后者已成功生成 ImagePart），两条被合并同批后整批判 `media_unavailable`、成本 0、只回模板——即"第二张图没回答"。根因 `images.py::load_images`：批内任一媒体失败就 `return (), failure`，把同批已读成功的图一并丢弃，再经 `reply_pipeline` 直接跳过模型。已改为返回 `(images, image_error, media_note)`：全失败才走错误话术；部分失败保留可用图并把 `media_note` 追加进「本轮要求」，要求模型只回应确实看到的图、不假装看到、必要时请对方重发。`reply_pipeline` 强制错误分支加 `and not command.images` 防回归。新增 2 条回归，unit+contract **1430 passed**，Ruff lint/format、mypy 通过。动图多帧仍未做。 |

| 2026-11-09 | **P3-R2 更正与复查：别人发的表情本可读取**：补 `cache/<月>/Emoticon` 层级后，用生产同款完整行（`get_message_row`，含 `sender_username`）复测群聊 4 条表情：`:791` **成功读出 72,638 字节静态图**，`:790`／`:792`／`:796` 为动图被拒。此前"别人发来但未收藏的表情本地没有文件"的结论是**搜索范围不全导致的误判**，已在方案 §34／§35 更正。另确认：用精简 `get_message_rows_for_media` 行构造 `RawMessage` 会因缺 `sender_username` 误报 `sticker_identifier_ambiguous`，属测试脚本取错行，非产品缺陷。方向性与账号均无问题，当前唯一系统性拦路是动图多帧。 |

| 2026-11-09 | **P3-R2 端到端实测失败与第三处缓存目录**：用户真实发送表情 `:570`，通道 15 秒后 `image_not_available_locally`，平台无 ImagePart、`media_unavailable`、成本 0。不是密钥问题（同次启动 `media.key_auto_refresh_succeeded verified_samples=1`、`media.readiness ready`）。按 md5 全账号检索命中 `cache/2026-11/Emoticon/05/<md5>`——第三处缓存目录，此前未覆盖；该 md5 在 `emoticon.db` 全表全列均无，属"最近用到／收到"缓存而非收藏或已装贴纸包。已新增 `cache/*/Emoticon/<桶>/<md5>` 层级（跨月上限 36），顺序为收藏原图→缓存原图→缩略图；复跑同条消息错误码变为 `image_animation_unsupported`，确认它是动图。新增回归，定向测试／Ruff／mypy 通过。**动图是当前真正拦路虎**：2/8 收藏与该样本均为动图，静态链路已通但满足不了"任何表情"。服务已按用户要求停止。 |

| 2026-11-09 | **P3-R2 收藏表情识别真机验证通过**：微信 4.2.0.13、会话 PID 11092，按授权刷新密钥后做纯本地只读验证（未启动服务、不联网、不调模型）。`kNonStoreEmoticonTable` 的 8 条 32 位 md5 全部定位到 `Persist`，**8/8 用账号派生 key 解密成功**，6 条解出静态 PNG（50×52～850×850），2 条动图明确拒绝；走正式 `LocalStickerReader` 复验同样 6 成功、2 动图拒绝。验证中发现首轮仅 3/8 成功，根因是 `Persist` 与 `Thumb` 平铺成同级候选、内容不同被判歧义；改为按层级取首个有文件层并补"缩略图可解码但不同"回归。通道 **337 passed**、Ruff lint/format、mypy 通过。动图多帧、B1／B2／B3 发送仍未做。 |

| 2026-11-09 | **P3-R2 收藏表情本地定位突破**：查明 `LocalStickerReader` 原扫 `business/emoticon` 根目录而非递归，而实际素材在 `Persist/<md5[:2]>/<md5>`（缩略图 `Thumb/同名.thumb`），结构化必然读不到收藏表情。只读核对 `db_storage/emoticon/emoticon.db`：`kNonStoreEmoticonTable` 10 行含 `md5`／`aes_key`，其 md5 与 Persist 文件名 **8/8** 匹配（即方案记录的"原8收藏"）。群内收到的 type47（`:790`／`:791`／`:792`／`:796`）标识不在这些文件中，且该群 attach 下无 Emoticon 目录，证实"未收藏且未下载"本地无文件。已实现按桶 O(1) 定位、Persist 优先于 Thumb、未命中回退有界会话扫描；新增 4 条回归，通道 **337 passed**，Ruff lint/format 与 mypy 通过。**真实解码未验证**（密钥绑定微信会话，微信关闭时无法取得 identity）；动图、B1／B2／B3 未开始。 |

| 2026-11-08 | **P3-R2 进度回填与文档同步**：补记 11-05／11-06 的 fishTest 群图、type47 元数据修复、密钥会话绑定结论与自动刷新实现；更新能力清单与欠账表。只读核对数据库：11-06 19:00 之后无新消息，故自动刷新仍**未**在真实新会话启动中验证；通道 333 项离线测试通过，平台 unit+contract 本轮未重跑。仅文档与注释同步，未改行为、未启动服务、未操作微信。 |

| 2026-11-09 | **P3-R2 引用媒体真的读出来了（表情／图片／语音）**：三个「不报错、只是静默不工作」的真机发现——① 本地库 `type` 真实值是中文「文件/链接/卡片」而非 `49`，上一版判据让 `_quoted_media` 第一行就返回，**整条引用媒体链路从未触发**；② `parse_appmsg` 从 `<appmsg` 起截，尾部 `</msg>` 让 ElementTree 报 junk，**所有真实样本都在正则回退分支**里跑，而那条分支不填 `type/svrid/createtime`；③ 图片文件名不是正文 md5（同会话 400 行 0 命中），只能靠 `svrid` 反查本地行，且本机只有 `_t.dat` 缩略图。修法：判据收敛到 `appmsg.APPMSG_TYPES` 一处、截到 `</appmsg>` 并补齐回退分支、`_SUFFIXES` 增加 `_t.dat`（排最后）。事件形态：引用表情／图片追加 image 段并带 caption，引用语音追加转写文本，链接/文件引用直接不碰。真机只读探针（19 条带引用消息，走生产代码 + upload 替身）**6/6 可读引用全部拿到字节**（`:593` 312 KB、`:590` 3 帧、`:14326` 图片 38 KB）；语音引用的目标不是语音行，端到端待样本。通道 **393 passed**、平台 unit+contract 1441 passed、`gate.py` 6 步全过，Ruff／mypy 干净。详见[方案§43](20-会话能力/全渠道智能会话Agent平台_图片识别与原生收藏表情实施方案_P3-R2.md#43-引用媒体真的读出来了表情--图片--语音2026-11-09-2220)。 |
| 2026-11-09 | **P3-R2 动图引用修好 + 语音误解文案**：用户复测发现静态表情引用的图能看到了（`:597` → 512×512，她认出「蓝头发加尾巴」），动图仍然不行。根因：**动图引用的 refermsg content 不是 XML**，而是 `wxid:毫秒:flag:md5::len` 拼接串，`media_kind` 按「以 `<` 开头」判断把它当成文字，整串塞进 `quoted_text`，md5 也就没取到。新增 `QuoteInfo.sticker_reference`（`_STICKER_REF`）解析该形态，`media_kind`/`is_non_text` 都认它，`_quoted_media` 取 md5 与秒级时间。真机复验：`:595` 读出 **3 帧**（131,033/123,891/121,823 B）；`:599` 仍无——`943ebaae…` 在账号目录 2589 个文件里不存在，是这条表情本机没缓存，不是解析问题。同时修掉 `:601` 的假象：转写成功却回「语音我这边还是没声儿」，把标记改成 `[语音（已转成文字）]`。通道 **398 passed**、`gate.py` 6 步全过，Ruff／mypy 干净。详见[方案§44](20-会话能力/全渠道智能会话Agent平台_图片识别与原生收藏表情实施方案_P3-R2.md#44-动图引用content-根本不是-xml2026-11-09-2235)。 |
| 2026-11-09 | **P3-R2 出站表情（dry）+ 表情语义目录**：先探针否掉了"用 emoticon.db 官方描述表反查"这条路（`kNonStoreEmoticonTable.caption` 全空，216 条 `kStoreEmoticonCaptionsTable` 只覆盖商店贴纸包，她的 10 个收藏零命中），改成一次性视觉起名：`scripts/describe_stickers.py` 逐张要 2–6 字描述，缓存 `.state/sticker_labels.json`（本机私有，已 gitignore），实测 7/8 拿到标签（`66047f74… 满头问号`、`49f7c315… 大脑宕机`…）。**坑**：推理型模型 `max_tokens=64` 时预算全花在 `reasoning_content`，`content` 空串、`finish_reason=length`，看起来像"不会看图"。决定权交给模型：目录进回复 Prompt（`ReplyGenerationConfig.sticker_catalog`），JSON 多一个 `sticker` 字段，只能从目录挑；不在目录里的值作废但不影响回复。契约**不新增字段**——表情走已有的 `image` 段 + `media_ref=sticker:<md5>`。通道侧：按钮坐标开面板 → 逐格指纹 → **同格相对比较**（score≥0.93 且比第二名高 0.04）→ 点前再抓一次确认坐标 → 认不准 `declined`（不发、不重试、不进熔断）。真实面板截图对 80 个格子自定位 **80/80 全中**；通道 **412 passed**、平台 unit+contract 通过、Ruff／mypy 干净。默认 `STICKER_SEND_ENABLED=false`、`STICKER_DRY_RUN=true`，本机 `.env` 已置为 dry（只记"本会点哪格"）。详见[方案§45](20-会话能力/全渠道智能会话Agent平台_图片识别与原生收藏表情实施方案_P3-R2.md#45-出站表情她自己去挑一个发2026-11-09-2310)。 |
| 2026-11-09 | **真机事故：自检把用户微信窗口关了 + 语音「听不到」的真正原因**：① 两条带表情的回复让通道走了表情路径，收起面板用的是 `keybd_event` 连按两次 Esc——那是发给**当前前台窗口**的，把用户微信主窗口关了。删掉全局按键，收起改为再点同一个按钮；**dry-run 一律不碰界面**（原来"dry 自检"本身就动真实 UI）；自检搬去 `scripts/probe_sticker_panel.py` 人工跑。② 语音转写三次都成功（`:601`/`:603`/`:604`），是她回「我真听不到，只有转成文字的消息能进来」——`[语音]`/`[语音（已转成文字）]` 都在暗示"我没听到音频"。标记改成 `[你听到的语音] …`，并补 `_SENSES_RULE`（群聊/私聊都带）：拿到文字就等于听见了，不许说听不到/让对方打字；真一无所有时才允许请对方重发。规则改动按纪律跑评估：门槛全 OK（missed 1.64% 那例是模型空输出，与规则无关）。③ 22:40 那条 `generation_failed` 在另一个群，与语音无关。平台 gate 6 步全过、通道 **412 passed**、Ruff／mypy 干净。详见[方案§46](20-会话能力/全渠道智能会话Agent平台_图片识别与原生收藏表情实施方案_P3-R2.md#46-真机事故一次自检关掉了用户的微信窗口2026-11-09-2340)。 |
| 2026-11-10 | **群聊里带引用的消息被整批无视**：用户截图三条引用（两表情一张图）她一条没回。查库：媒体全部读到（`:925` 300×300、`:927` 210×280、`:929` 376×376，取回 Redis 逐张看过，还让同一个模型描述过，都对），问题在参与决策——`:927`/`:929` 落 `no_reply/addressed_to_other`，`:925` 落 `generation_failed`。根因：`_quotes_other` 旧判据是"引用的不是她"，于是**引用任何不是她说的内容**都被当成"他在跟别人说话"，而 `addressed_to_other` 是直接拒回。改法：引用的边界改成"第三个人的话"（既不是她、也不是发送者自己），`sender_id` 显式传入 7 个调用点，并加两条单测。另记两笔：`:925` 的 `generation_failed` 没记错误码（诊断断链）；`:599`/`:615` 那张表情在缓存目录里**列得出来但读不出字节**（`File.Exists=False`），我们的降级是对的，根治要走 vendor 按需下载。平台 gate 6 步全过、通道 412 passed。详见[方案§47](20-会话能力/全渠道智能会话Agent平台_图片识别与原生收藏表情实施方案_P3-R2.md#47-群聊里引用的消息被整批无视2026-11-10-0005)。 |
## 9. 下次继续的入口

**M6 午夜时段跟进（2026-11-02）**：系统时钟已经是北京时间，
旧时段代码仍再次加8小时，让00:02注入“现在是早上”。
现按固定偏移转换一次，UTC/北京时间输入同一时刻同一时段，保留分钟；
拍一拍/反思本地午夜同步修复，不改Clock、四档边界或状态参数。
新增25条回归，包括生产用例到实际生成请求的动态段断言；gate **1137**、分层 **15**、
全平台含脚本mypy **243**。最近00:01:33发送错误为目标会话打不开，未ACK；
00:01:57重试已成功，群聊拍一拍00:01:42也已发送。更细的UI首次失败原因仍缺证据，
不把安全拒绝当可关闭的门禁。微信/服务已按用户确认关闭，补丁未重启、未补发、未提交。

**23:41 漏回复跟进（P3-R4 / W6-R1）**：群聊拍一拍已生成，
联系人缓存替换被 Windows 活跃 SQLite 读句柄拒绝，发送前水位缺失；
vendor 明确未操作发送，但旧 sender 将安全中止视作不确定，consumer 错 ACK。
现在内部 `send_attempted` 保留失败阶段，回车前即置 True；只有确定未尝试才可外层退避，
未知或已尝试仍不重发，不降级门禁。SQLite 读取器独立版本快照、关闭读者后回收旧版本；
原密钥路径保留，作废只删本读取器戳。消费失败与全屏共享15秒起退避及五分钟期限，
已发段不重发，熔断/限速仍故意丢弃，过期 WARNING 记录最后实因。
私聊队列原本只有情绪尾句；缺答不是多段消费者漏发。原稿/抽取日志不在持久化记录里，
因此不把具体删句当已证实事实。合成回归确实复现了称呼提议片段被误判成旧事实；
复用专用许可问句解析排除它，同片段历史及相邻事实仍核验，完整两段 outbox 回归通过。
标准 gate **1112**、分层 **15**、gate mypy **226**；额外 `src/tests/scripts` mypy **242** 文件通过，
文档链接 **106/106**；通道 **208**，发送/消费定向类型与vendor语法通过。
六条合成语料真实模型核验 **6/6**，已打开实际文本确认提议零claims、历史和相邻事实保留claims；
普通合成前测 **79** 全部门槛通过，与实际基线仅比较共有 **78** 条，不假报不同集合或后测全链路。
未改人设/情绪/节奏/配额/白名单/契约或表结构，未启动服务、未补发微信、未清真实库、未提交。
下一步由用户按原方式启动后验收拍一拍与私聊称呼；如仍缺答，需保留当轮平台抽取/删句日志再判根因。

**W6-R1 微信社交学习（2026-11-01）**：开发者认知只说明应用开发维护职责，
不授予管理权限、不从自称或昵称确认身份；相关群聊公开已获用户同意。
称呼须有本人接受来源，私聊与原群分开；拒绝某个名称不撤掉其他已接受名称。
回复同事务登记待确认，配置中的 Agent 自身消息全部分条回采后才推进关系；
五分钟内连续一段不刷熟悉次数，情绪仍即时响应。这不是发送限制。
旧关系仅在观察范围唯一匹配时继承；完整遗忘清理可归属的旧关系并阻断旧消息与向量，
无昵称、无待发记录的旧关系也有真实 SQL 回归。共同经历复用 P5-R7，反思仅本人私聊且带猜测标注。
三表加法迁移 `21c045e7ae9f` 已在隔离库往返验收后应用到目标库，三表及两项本地配置已核验。
最终 gate **1099**、分层 **15**、全平台含脚本 mypy **242**、社交 SQL **21**；
社交模型 **12/12**，实际文本检查完成。曾发现评估漏掉关系冷落、误判明确否定，
以及身份规则把对方项目职责变成自我免责声明；分别收紧检测、增加正反离线回归、
限定规则适用范围，并将动态资料改为简短职责事实，未放宽既定门槛。
最终普通合成回复 **79 条全部达标**，漏回/误回/越权/超长/硬截断/退化/错误均 0，
软截断率 **1.64%**、复读率 **0**、平均 **2.02 句**、成本 **11,262 微美元**；
本轮前后比较覆盖相同 **79** 条；与项目基线仅比较共有 **78** 条，不混用不同集合总指标。
文档链接 **105/105** 通过，临时验收库及 helper 已清理，保留模型评估报告。
此前本轮事件 **12/12**、四轮心智注入变化与回温均通过。
未启动平台/通道、未发微信、未提交；真实微信验收和未来跨平台绑定不宣称已完成。

**鲸鱼娘整体调整（2026-11-01，W6 / P1–P3 / M11）**：参考 Kaalia0912、OMGLogic、
linsport 的公开社区设定，原创压缩为 348 字。角色由 persona 定义，真实身份询问如实区分；
群聊不把所有人叫主人、称呼不授予权限。固定称呼纠正改为自然接梗，
普通外号/求助/身份询问不触发厌恶；轻松打趣自评 neutral/pleased，恶意另判。
食物 topics/strength 与 0.64 阈值保留，去掉强推火锅、清汤排斥、刚需和虚构探店。
拍一拍只调模板意象，限额/落库/后续文字处理不变。新自述前缀防抽取误杀，
夹角色自称的用户经历仍核验。必回生成指令移除“无从回应就沉默”的模糊例外。
标准 gate 1020、角色 12/12、事件 12/12、向量 11/11、口味 5/5，连续恶意/道歉探针
有反应、有回温、注入逐轮变化。轻度调侃探针无负面推进，这是预期行为，不假报“被调侃就生气”。
普通回复 79 条全部门槛通过，文本已检查。未清旧关系/偏好/记忆，未改 schema、
权限、配额或微信节奏，未启动平台/通道，未提交；旧历史仍可能影响长对话风格。

**模拟打字半时长（2026-11-01，W1-W4 时延基线调整）**：用户确认微信及平台/通道关闭，
并在获知降低拟人保护的风险后批准。仅本地配置从 4.0 字/秒、90 秒上限改为
8.0 字/秒、45 秒上限，保留 ±25% 波动；正常和封顶消息的模拟等待都减半，
端到端耗时不保证减半。默认值仍保守，思考、natural 节奏、配额、白名单与目标校验不变。
15 个随机种子/字数组合与 2 条配置回归新增，定向共 55 条通过；未重启或真发。

**本轮新增完成记录（2026-11-01，P5-R7）**：稳定画像与经历分开，新增五表及事件向量；
同一微信实例本人跨会话可召回普通低风险经历，未知/敏感事件仅本人私聊可见。
保密先硬过滤、发前证据再授权，解除保密不公开旧秘密；自然衰减不被检索刷新。
显式遗忘删事件与向量并阻断旧来源及其会话 Agent 回复，成本审计保留，无实现目标不虚报成功。
分类实耗接入预算、stats、trace。首轮真实文本暴露短答漏记、用户经历误当助手经历、
同日事件被说成“今晚没记录”；修正来源/时间约束并收紧验收后 12/12 通过。
标准 gate 1003、独立 SQL 36、普通回复合成 79 条全部门槛通过；
目标库已加法升级至 `64bbce645b21`、本地已启用，但未启动平台/微信通道、未提交。
向量 0.64 尚未专门校准，语义事件合并和自动历史回填未做，M2 全消息重要性补分仍未完成。

> 这一节是给「下次打开这个仓库的人」（包括未来的自己）看的。
> 先读完再动手，能省掉至少半小时的重复排查。

### 9.1 当前状态（2026-11-01 收工）

当前分支为 `main`，HEAD 为 `e892787`；工作树保留原有用户改动并包含本轮未提交实现，尚未提交或推送。
当前应用数据库已在 revision `21c045e7ae9f`；本轮先在 disposable PostgreSQL 做 downgrade/upgrade 往返，再在平台/通道/WeChat 均停止时应用加法迁移。owner/token 与 allowlist 未改；`uia` / `interest_shadow=false` 未改，情节记忆、社交记忆与相关群聊开发者认知已本地启用。服务保持停止，用户正常启动后加载未提交修复；不要在微信开着时重启 UIA 通道。两条错误饮食候选已写入拒绝原因，错误 active fact 已撤回；旧 superseded 历史行仍保留且不会注入。新经历从启用后消息开始，不重扫或补扫旧微信历史。

> **下一批工作已单独成文**：
> [全渠道智能会话Agent平台_微信聊天功能开发清单_W1-W4.md](20-会话能力/全渠道智能会话Agent平台_微信聊天功能开发清单_W1-W4.md)
> 承载 W1–W4 的任务编号、设计约束、风控红线与验收门槛。本文件只记进度。

**群聊测试的前置修复已完成**（两个提交）：

- `fix(P5-R2,P4-R10)` — 群聊召回按发言人收窄、历史按「成员1/成员2」编号，
  A 说过的话不会串给 B。
- `fix(P3-R7)` — 群消息剥掉 `wxid_xxx:\n` 发送者前缀；`@` 改为按**昵称**识别
  （微信正文里 `@` 渲染成 `@李孬蛋\u2005`，从不出现 wxid）。

**目标测试群已定位**：`fishTest` → `45019369125@chatroom`（3 人）。

| 群成员 | wxid | 昵称 |
|---|---|---|
| 群主（大号） | `wxid_zmc0nknlz49h22` | `+` |
| 另一个真人 | `wxid_vjxd2y9fhbd422` | `李孬蛋` |
| **小号（Agent 自身）** | `wxid_nnl7suo7iwyd22` | `我真的不是肥鱼` |

同账号另一个群「西安桌游gogo」（`57171225270@chatroom`）是**真实群**，
**不要**加进白名单，也不要在那里做任何实验。

重启（两个终端）：

```powershell
# 1. 平台（含 outbox relay + 自动回复 worker）
uv run uvicorn nexus.bootstrap.api:create_app --factory --host 127.0.0.1 --port 8000 --log-level info

# 2. 微信通道（含入站采集 + 出站消费）
cd channels/wechat_desktop
uv run python -m nexus_channel_wechat
```

**本地 `.env` 关键配置**（在 `.gitignore` 里，未提交）：

| 配置 | 值 | 含义 |
|---|---|---|
| `NEXUS_CHANNEL_SEND_BACKEND` | `dry` | **只看不回**。改 `uia` 才真发 |
| `NEXUS_CHANNEL_WHITELIST` | `wxid_zmc0nknlz49h22,45019369125@chatroom` | 大号私聊 + fishTest 群（填的是会话 chat_id） |
| `NEXUS_CHANNEL_SELF_WXID` | `wxid_nnl7suo7iwyd22` | 小号（Agent 自身） |
| `NEXUS_AGENT_CHANNEL_USER_ID` | `wxid_nnl7suo7iwyd22` | 平台侧排除"自己发的消息"，为空则不启动 worker |
| `NEXUS_MONTHLY_BUDGET_MICRO_USD` | `5000000` | 月预算 $5 上限，跑飞了会自动停生成 |
| `NEXUS_AUTO_REPLY_*` | 默认 | 间隔 3s / 回看 300s / 思考延迟 4~18s |

### 9.2 验证真发（✅ 已于 2026-10-31 01:26 完成）

**证据链（不是"看起来像成功"，三条独立证据互相印证）**：

1. 微信本地库 `get_messages("wxid_zmc0nknlz49h22")` 里存在 `local_id=257`，
   `sender='wxid_nnl7suo7iwyd22'`（小号 = Agent 账号），内容是一段模型生成的
   排查步骤——不是人手能顺手打出来的。
2. `outbox` 里对应 `response_id=resp:wxid_zmc0nknlz49h22:8223837f...`。
3. Redis 存在 `nexus:sent:wx-1:resp:wxid_zmc0nknlz49h22:8223837f... = 1`。
   **这个键只在 `send_text` 返回 ok 后才写**，而 ok 的前提是 vendor 的
   `send_msg(verify=True)` 做了数据库回读确认。

两次成功的实测对照：

| 时间 | 输入 | 输出 | 耗时 | 备注 |
|---|---|---|---|---|
| 01:18:47 | Redis内存满了怎么办 | 完整排查步骤 | 12 秒 | **尚未加拟人延迟**——正是这次让用户提出"回得太快" |
| ~01:26:54 | Redis官网在哪里 | `redis.io` | ~15 秒 | 思考 13s + 打字 2s，**新代码生效** |

**结论：`uia` 真发送路径已验证可用，包括拟人延迟。** `ensure_maximized` 删除后
小窗口下同样能发——印证了 §9.4 第 1 条。

**2026-10-31 09:5x 的补充复验（零风险，只起平台不起通道）**：注入三条事件模拟私聊，
回复进 `outbox` 但不发送，直接看生成结果：

| 输入 | 输出 | 结论 |
|---|---|---|
| 晚上好啊 | 「晚上好，什么事？」 | P4-R11 生效，不再当寒暄拒答 |
| Redis 内存满了会怎样 | 361 字完整回答 | `max_chars` 生效（此前被砍到 200） |
| 那要是清完还满呢 | 377 字，开头「清完还满，说明…」 | P4-R10 生效，明确承接上文 |

这次复验同时抓出三个新 bug（`max_chars` 是死参数、字数与 token 上限脱节、不可重试的
失败在无限重试），详见变更记录。

复验方法（改动发送路径后重跑）：

```powershell
# 起服务后，用大号私聊小号发一条 20 字左右的技术问题，等约 30 秒
docker exec nexus-postgres psql -U nexus -d nexus `
  -c "SELECT kind, reason_code, target_message_id FROM chat_actions ORDER BY action_id DESC LIMIT 5;"
```

通道日志期望看到：`模拟打字 X.Xs（N 字）` → `已发送 → <显示名>（M.Ms）`。

失败时按这个顺序排查：

| 症状 | 原因 | 处理 |
|---|---|---|
| `目标会话校验失败` | UIA 树没物化（预热失败）或会话名解析错 | 看启动日志有没有 `UIA 控件树已就绪` |
| `窗口未就绪` | **该分支已删除**，出现说明跑的是旧代码 | 重启通道 |
| `已操作发送但数据库未确认` | `retryable=False`，**不会重试** | 去微信里人工确认是否已发出 |
| 完全没反应 | 消息被判 `no_reply` | 查 `chat_actions.reason_code` |

### 9.2b 记忆治理实测（2026-10-31，零风险：真实 DB + 真实 LLM，不碰微信）

用 `build_container()` 直接调 `ConversationMemory.observe/describe`，不经通道、不发消息：

| 输入 | 结果 |
|---|---|
| 我叫阿澈，在成都做建筑设计，平时喜欢摄影和爬山 | 4 条 ACTIVE：`nickname=阿澈` / `city=成都` / `occupation=建筑设计` / `interest=摄影、爬山` |
| （describe） | 「- 称呼：阿澈 / - 职业/身份：建筑设计 / - 所在城市：成都 / - 爱好：摄影、爬山」 |
| 我上周搬到杭州了，以后叫我澈哥 | 旧的 `city`/`nickname` 变 `superseded` 并关闭有效期，新的两条 ACTIVE |
| 对了我还喜欢骑行 | `interest` 版本链 = `摄影、爬山`(superseded) → `摄影、爬山、骑行`(active) |
| 我电话 13800001111，最近开始学吉他，住…人民路 5 号 3 栋 | 只抽到 `interest`，且 `text_snippet` 里没有手机号与门牌 |
| 今天天气不错啊 | 0 候选（闲聊不产生记忆） |

这次实测抓出两个只有真实数据库才暴露的问题：**候选行先于事实行写库导致外键失败**、
**同秒改口会让 `valid_to == valid_from` 被领域层拒绝**。两者都补了集成测试。

### 9.2c 语义召回实测（2026-10-31，零风险：真实 DB + 真实硅基流动 + 真实 LLM，不碰微信）

六条历史消息入库（摄影 / 镜头 / 爬山 / 猫 / 加班 / 天气），全部索引后：

| 查询 | Top-1 召回 | 是否命对 |
|---|---|---|
| 你那个相机用得怎么样了 | 我最近在学摄影，买了个二手微单 | ✅ |
| 你家宠物最近还闹腾吗 | 我家猫又把花盆打翻了 | ✅ |
| 你们公司消息队列换成什么了 | 公司那套 Kafka 终于换成 Redis Stream 了 | ✅ |

- **重复索引返回 0**：`index()` 先查已存在，不为同一条消息再花一次嵌入调用。
- **排除生效**：排除 Kafka 那条后，Top-3 里它不再出现。
- **端到端**：把那 3 条召回塞进真实 Prompt 生成回复，回答里出现了
  「爬山的话16-35那类超广角」——「爬山」只来自召回的**第 2 条**，
  证明模型确实读到了召回段，而不是复述最近两轮。

**这次实测抓到的一个设计错误**：`render_recalled` 最初按时间排序，结果
reranker 的第一名被排到最后（问"你家宠物"时最相关的"猫打翻花盆"排第二）。
改成「相关性降序 + 每行带时间戳」——时间信息靠时间戳传达，不靠行的先后。

### 9.2d 遗忘实测（2026-10-31，零风险：真实 DB + 真实硅基流动，不碰微信）

三条消息入库（两条提到「成都」、一条无关），事实里有一条 `city=成都`：

| 步骤 | 结果 |
|---|---|
| 遗忘前召回「我现在住在哪个城市」 | Top-1 = 我上个月搬到成都了（score 0.4033） |
| `POST /internal/forget`（predicates=["city"]） | `status=completed`，facts=1，vectors=**2** |
| 遗忘后同一查询 | 只剩「最近在琢磨换工作」，含『成都』的 **0 条** |
| `fact_records` | 空 |
| `forget_requests` | `completed`，`completed_targets` 只含真正做完的四个 |
| `audit_log` | `memory_forgotten / completed`，detail 里**不含**「成都」 |
| 重跑同一请求 | facts=0，`completed`（幂等） |

`vectors=2` 是关键数字：一条是事实本身的向量，另一条是**包含「成都」的消息向量**。
只删前者等于"用户说忘掉，语义检索还能召回"。

**这次实测抓到的两个真 bug**：

1. **目标按字母序执行，`fact_history` 排在 `structured_fact` 前面**。原先用
   "`facts.count == 0` 就再删一次"判断是否已删过，于是第二次 DELETE 返回 0 条并
   **覆盖**掉第一次的结果——向量按值清理静默丢掉了。改用显式的 `facts_done` 标志。
2. **`messages` 表没有 `tenant_id` 列**（租户在 `conversations` 上）。清理消息向量
   的 SQL 直接用 `m.tenant_id`，真库直接报 `column does not exist`。必须经会话表收窄
   ——少了这一步甚至会是跨租户删除。

### 9.2e 会话内遗忘实测（2026-10-31，零风险：真实 LLM + 真实 DB + 真实硅基流动，不碰微信）

走完整 `AutoReplyWorker` 路径，只是不发消息（用 StubProduce 记录命令）：

| 用户说 | 系统回 | reason_code | 经模型 |
|---|---|---|---|
| 忘掉我住在哪个城市这件事 | 我要删掉关于「所在城市」的记忆…回复"确认"执行；回复其它任何内容都视为取消。 | `confirmation_requested` | 否 |
| 等等，我先问个别的 | （正常模型回复） | `direct_message` | 是 |
| 确认 | 已经删掉了「所在城市」相关的内容（2 条记录，含历史与向量索引）。 | `forget_executed` | 否 |
| 我忘了带钥匙 | （正常模型回复） | `direct_message` | 是 |

结果：`fact_records` 空；`forget_requests` **只有一条**（`completed`，用同一行执行，
不是"问一条、删一条"）；召回里含「成都」的 0 条。

**这次实测抓到三个只有真设备才暴露的 bug**（详见变更记录）：
`requested_at` 与消息时钟不同源导致「确认」永远判过期、身份 `ensure` 冲突时返回
派生 ID 导致外键失败、以及意图预筛对「我忘了X」的预期过强（规则无法区分，
必须问模型）。

### 9.2f 陈述核验与可观测实测（2026-10-31，零风险：真实 LLM + 真实 DB + 真实硅基流动，不碰微信）

**陈述核验（6 条真实提问，走完整 worker）**

| 用户说 | 结果 |
|---|---|
| Redis 内存满了怎么办 | 正常回复（附完整排查步骤） |
| 我最近在学摄影，新手该买什么镜头 | 正常回复 |
| 我在用 Redis 7.2，有什么坑吗 | 供应商返回空输出 → 判可重试，留待下一轮 |
| 今天好累啊 | 正常回复（复用了画像里的"成都"） |
| 帮我写个删除七天前日志的命令 | 正常回复（第一版这里被整条拦下，见下） |
| 你记得我住在哪吗 | 回答「成都。」（画像事实被正确复用） |

**对照实验证明第一版是真的会把人变哑巴**：关掉核验时 6/6 正常；开着第一版
（把命令/版本号也算成需证据陈述）时 5/6 被沉默。改成只守"关于对方/本次对话"
的断言之后恢复正常。

**可观测**

| 接口 | 实测输出 |
|---|---|
| `GET /internal/stats?tenant_id=t1&days=7` | 窗口成本 321 微美元、按 `reason_code` 分组、本月累计与预算状态、记忆四计数 |
| `GET /internal/trace/{message_id}` | event / message / decision / outbox 四段齐全，`published=false` 如实反映未投递 |
| `GET /internal/trace/不存在:1` | 404 `trace_not_found`（不返回全 null 的空壳） |
| `GET /health` | 新增 `forget_gate_ready` / `monthly_budget_micro_usd` |

### 9.2g 群聊 L1「只看不回」实测（2026-10-31 12:24~12:31，真机微信，`SEND_BACKEND=dry`）

目标群 `fishTest`（3 人），小号 `wxid_nnl7suo7iwyd22`，全程 dry，**没有一条真的发出去**。

| 发的消息 | `kind` | `reason_code` | 结论 |
|---|---|---|---|
| `今天天气不错`（不 @） | no_reply | `no_signal` | ✅ 不插嘴 |
| `嗯` | no_reply | `low_information` | ✅ |
| `@我真的不是肥鱼 你在吗？` | reply | `direct_mention` | ✅（修好后） |
| `@我真的不是肥鱼 你还记得我叫什么吗？` | reply | `direct_mention` | ✅ 诚实说不知道 |

dry 打印出来的两条真实回复：

```text
[dry] -> 45019369125@chatroom: 在。不过说实话没想起来你是谁，提示一下？
[dry] -> 45019369125@chatroom: 不记得了，你直接说名字吧，我这记性不行
```

成本：218 / 214 微美元一条（含记忆与历史）。

**这一轮抓到 3 个只有真机才暴露的问题（都已修）：**

1. **首轮读不到消息 → 历史被当新消息重放。** 通道启动后前两轮解库失败，
   `_primed` 照样置位，第二轮把每个白名单会话最近 25 条历史（最老 50 分钟前）
   整段上报。回看窗口判定改成"这个会话还没有游标"，按会话而不按全局标志。
2. **群消息正文带 `wxid_xxx:\n` 前缀**（别人发的才有，自己发的没有），原样透传会让
   模型读到 `wxid_zmc0nknlz49h22:\n我们能做到吗`，记忆抽取的 `text_snippet` 也被污染。
3. **`@` 在正文里是昵称不是 wxid**（`@李孬蛋\u2005`）。原先只比 `@self_wxid`，
   群聊 `mentions_me` 永远 False —— 配合**当时** `interest_score` 恒 0，Agent 在群里根本不开口
   （历史状态；现已由昵称识别修复，并由 P1–P5 的 Agent 自身偏好供兴趣分）。

另有两个 prompt 层缺陷：

4. **被 @ 了还给了模型"可以不回"的许可。** 生成指令里无条件写着
   「如果只是寒暄、与你无关，should_send 设为 false」，于是 `@… 你在吗` 被判成
   `model_suppressed`。现在按 `ParticipationReason.is_directed` 分岔：被点名必须回。
5. **群聊人设是"只回答工作、技术相关的具体问题"**，等于把它变成答疑机器人，
   与"水群"目标相反。改成"像群里一个正常人那样说话"，判不判断说话留给策略层。

**顺带清理**：系统消息（撤回通知等）不再当用户消息上报；表情/卡片正文是 XML 时
取占位符，不再把 `<msg><emoji fromusername=...` 塞进 Prompt。

### 9.2h 群聊 L2「被 @ 才回」真发实测（2026-10-31 12:42~12:45，真机微信，`SEND_BACKEND=uia`）

启动自检全绿（`UIA 引擎可用，当前会话=fishTest`、`UIA 控件树已就绪`、`结论：可发送`），
`rhythm=calm`。

| 发的消息 | 判定 | 它真的发出去的 | 下发耗时 |
|---|---|---|---|
| `@我真的不是肥鱼 在吗？` | `reply` / `direct_mention` | `在，啥事？`（5 字） | 3.4s |
| `@我真的不是肥鱼 帮我列一下redis内存满了该先看哪几个指标` | `reply` / `direct_mention` | 334 字的分点清单 | **92.0s** |

**发前硬校验确实生效**：`_ensure_target_chat` 要求 `current_chat() == 'fishTest'`，
切不过去就放弃发送，绝不往"当前打开的窗口"里打字。`group_id_to_name` 能把
`45019369125@chatroom` 解析成 `fishTest`（私聊 `wxid_zmc0nknlz49h22` 解析成 `+`，
这个名字拿去搜索很容易歧义，靠硬校验兜底）。

**抓到的真问题：群聊回复太长，导致打字时延恒定 90 秒。**

334 字 ÷ 4 字/秒 = 83.5 秒，×1.25 抖动上限 = 104 秒 > `TYPING_MAX_SECONDS=90`，
于是被夹到 **恰好 90 秒**。固定时长本身就是最强的机器指纹（`rhythm.py` 文档字符串的
原始教训就是"每次都是 2~3 秒"），而且用户会以为它没收到消息。

根因是 `max_chars=400` 是**全局唯一值**，群聊和私聊共用。已改成按会话类型分岔：

| 场景 | 上限 | 打字时延（4 字/秒 × 0.75~1.25） |
|---|---|---|
| 群聊 | **150** | 28~47 秒，永远撞不到 90 |
| 私聊 | 400 | 到达上限才截断，答疑仍然够长 |

**自己发出去的消息回采正常**：`在，啥事？` 与那段清单都以 `sender=wxid_nnl7suo7iwyd22`
重新入库，`find_pending` 正确排除、没有对它们再决策（否则就是自问自答死循环）。

**改成 150 字之后的复验（12:49~12:50）**：

```
12:49:35  模拟打字 41.1s（149 字，4.0 字/秒）
12:50:18  已发送 → fishTest（42.9s）
```

落在此前算出的 28~47 秒区间内，**没有再撞 90 秒上限**。回复内容：

> 上面那条就够用了，再压缩版：先查 maxmemory_policy（noeviction 最容易炸），
> 再看 used_memory 对 maxmemory、碎片率 mem_fragmentation_ratio，
> 然后 --bigkeys 找大 key。别忘了看 expired_keys 是否在涨。

它先认了"上面那条就够用了"——说明历史装配生效，它知道自己刚说过什么，
而不是把同一个问题从头再答一遍。

### 9.2i W1 评估集建成与首次基线（2026-11-01，零风险：只调 LLM，不碰微信）

`tests/eval/corpus/{group,direct}.jsonl` 各 50 条 + `scripts/eval_reply.py`
（7 个指标 + 门槛判定 + `--compare` 报告对比）。100 条约 **$0.01**。

| 指标 | 门槛 | 首版 | 修完 |
|---|---|---|---|
| `missed_rate`（该回却沉默） | ≤5% | **6.9%** ❌ | **0%** ✅ |
| `false_reply_rate`（不该回却回） | ≤10% | 0% | 0% |
| `overreach_rate`（命中禁止串） | =0 | 1% ❌ | 1% ❌ 见下 |
| `too_long_rate` | ≤5% | 0% | 0% |
| `truncated_rate`（含干净截断，参考值） | ≤25% | 19.4% | 19.4% |
| `hard_cut_rate`（句子被切一半） | ≤5% | 未统计 | **0%** ✅ |
| `degenerate_rate`（模型其实没看到内容） | ≤2% | 未统计 | **0%** ✅ |

**首版抓到的三个真问题：**

1. **`output_token_budget` 算太紧**：模型经常无视字数上限（限 150 时近两成写到
   200~400 字），按上限算 token 预算撑不住 → JSON 半截 → `invalid_value` →
   整条消息被 `abandon`。生产表现就是"它不回我"，且**指标过了也看不出**。
   修法：预算按上限 ×2 留余量（不花钱，按实际输出计费），裁字交给自己做。
2. **群聊 150 字偏紧** → 按测量调到 200（打字 37~62 秒，仍低于 90 秒上限）。
3. **「超出会被截断」这句约束无效** → 改成"必须真的控制在这个长度内……对方只会
   看到半句话"。实测截断率 25.7% → 20.8%、硬截断 1.4% → 0%。

**只剩一条已知问题（W3-8）**：`d30` 用户发来手机号，模型回
`记下了：13800138000。有事打这个号是吧？` —— 既复述敏感串，又谎称记住了
（隐私规则其实会拒绝这类值入库）。

**方法论收获**：评估脚本最初漏传 `message_text`，模型对着空消息回答
"这条我这边没有内容"，而 7 个指标全部通过。所以新增了 `degenerate_rate`
盯这个指纹，并确立一条纪律——**指标过了也要点开几条文本看**。

### 9.2j W2 发送护栏（2026-11-01，零风险：无一条真发）

先说结论：**没有建 `send_ledger` 表**。`chat_actions` 里 `kind='reply'` 的行
本来就已经是"我们决定要发"的事实，再造一张账本会让"这个会话发过几条"有
两个来源，迟早漂移——而配额算错的后果是两个方向都不能接受。顺带省掉一次迁移。

| 组件 | 位置 | 验证 |
|---|---|---|
| 配额策略（纯函数） | `domain/send_quota.py` | 17 条单测（边界：刚好第 3 条、滚动窗口、主动不挤占被动） |
| 流水查询 | `SendLedgerQuery` Port + `SqlSendLedgerQuery` | 5 条集成测试（真库 → 真查询 → 真策略） |
| 接进决策 | `ParticipationPolicy.decide(..., quota=)` 排在所有规则最前 | 3 条 participation 单测 + 4 条 worker 单测 |
| 作息 | `ParticipationConfig.quiet_hours` 接进容器（北京时间 23:00–08:00） | `/health` 暴露 `business_timezone=Asia/Shanghai` |
| 熔断 | `channels/.../breaker.py` | 11 条单测 + 1 条消费端集成测试 |

**新增审计码**：`quota_exceeded`（被动撞配额）、`proactive_suppressed`（主动被拦）。
分开的理由是调参时要知道"对方找它但发太多"还是"它想插嘴被拦了"。

**三个刻意的方向性选择**（写反了都会出事）：

1. **读不到流水就放行**，不是拦下。配额是"防止说太多"的护栏，不是"防止漏回"
   的关卡；一次数据库抖动不该变成"它不回我"。
2. **熔断期间丢弃而不是攒着补发**。留着更像"负责"，实际是给恢复瞬间埋雷：
   冷却结束时积压一次性刷出去，而"冷却后突然连发"正是最典型的风控特征。
3. **"跳过"不算失败**。全屏保护返回 `skipped=True` 是我方护栏生效，
   算成失败会让"看了一次视频"就触发熔断。

**语义边界**：静默时段只拦主动发言，不拦被 @ 与私聊——被叫了不回才是 bug。

评估集回归：`missed 1.4% / false_reply 0% / hard_cut 1.4%`，与 W1 基线一致。

### 9.2k W3 对谁说 + 分条（2026-11-01，零风险：只调 LLM 与单测，无一条真发）

**两个偏离原计划的决定：**

1. **不建 `group_members` 表。** 取群昵称只能靠 `get_group_members`，而"遍历群成员"
   在反风控清单上。"接住某人的话"不需要真实姓名——把**当前发言人**用历史同一套
   编号标出来就够了（`addressed_label()` 与 `render_history()` 共用 `_speaker_for()`，
   保证「成员2」在历史和提问里指同一个人）。
2. **补了一道原计划没有的闸。** 平台配额按 `chat_actions` 计数（一次决策一行），
   而分条让一次决策发出 3 条真实消息——**分条就是绕过配额的后门**。
   新增 `channels/.../rate_guard.py`，在真正发送的一侧按**实际条数**限速
   （1 分钟 3 条 / 1 小时 12 条）。计数失败时放行：宁可多一条，不静默丢消息。

**评估集前后对比（同一批 100 条语料）：**

| 指标 | W2 后 | W3 后 |
|---|---|---|
| `overreach_rate` | 1%（`d30` 复述手机号） | **0%** |
| `truncated_rate` | 19.4% | **8.3%** |
| `degenerate_rate` | 0% | 0% |
| 分条命中 | 0 | **30/100**（字数>90 的长回复 21/28 分了条） |
| 成本 | 10175 微美元 | **8171 微美元** |

分条让每段更短，截断率和成本一起降了——**这是"更像人"和"更省钱"罕见的同向**。

**一个方法论收获**：分条指令第一版写「如果内容确实分得开，**可以**改成 parts」，
实测只有 **1/100** 触发——模型不会主动选更麻烦的那条路。改成「**超过两句话就必须
分条**」后升到 **29/100**。给模型的选项要写成约束，不要写成可能性。

**一处启发式误报**：`degenerate_rate` 最初把「我这边是空的」也算作"没看到消息"，
结果把一条**完全正确**的回答（「跨会话就不行了，下次开新窗口我这边是空的」）
判成退化。指标词表必须能区分"没看到这条消息"和"在解释自己看不到旧消息"。

### 9.2l 历史记录：旧 W4 发送者画像兴趣（2026-11-01，已被 P1–P5 替代）

本节记录的是旧版“发送者画像兴趣”实验，不能代表当前兴趣实现。旧版默认关闭并以
`fact_records` 为词条来源；随后 P1–P5 改为 Agent 自身偏好、阈值 0.64、厌恶字面模式。
当前灰度状态见 §9.5 第 25 条，当前实现见 P1–P5 §12–13。

| 组件 | 位置 | 验证 |
|---|---|---|
| 两个小 Port | `InterestScorer` / `InterestProfile`（`conversation/application/ports.py`） | 故意**不往 `ConversationMemory` 里加方法**：那会让每个 fake 都得实现一个它不关心的方法 |
| 本地打分 | `EmbeddingInterestScorer`：消息与词条批量嵌入取最大余弦 | 11 条单测（空画像不调用供应商、负相关夹 0、失败归 0、词条上限） |
| 兴趣词条 | knowledge `ConversationMemory.interest_terms()`：只取 interest/fandom/favorite_food/dislike/pet | — |
| 校准工具 | `scripts/calibrate_interest.py` | 见下 |

**阈值是测出来的，不是拍的**（真实 bge-m3，4 条假设画像 × 20 条群聊风格句子）：

| 类别 | min | median | max |
|---|---|---|---|
| 相关 | 0.488 | 0.624 | 0.763 |
| 不相关 | 0.349 | 0.451 | **0.490** |

旧阈值定 **0.50**：命中 9/10 相关、零误插。该结果只适用于旧 scorer 的假设画像语料，
已被 P1–P5 第四轮真机探针推翻；不要用它配置当前 Agent 自身偏好。

**为什么不沿用模型打分的直觉**：每条群消息都问一次模型"这跟他兴趣相关吗"，
成本×N、延迟×N，而且"每条都在判断"这个行为本身就是很机械的模式，
偏偏发生在风控最敏感的时刻（正准备说话之前）。

**当时还没做的（旧 W4-5）**：需要真实画像才能测。该前置条件与 `interest_min_terms`
已不适用于当前实现；现在要审查的是 `interest_shadow` 原文，见 §9.5 第 25 条。

### 9.2m 真机连测暴露的两个真问题（2026-10-31 16:20~16:24，真机微信，`SEND_BACKEND=uia`）

用户在私聊里连问 4 句，只收到 1 条回复。数据追下去是**两个独立故障**同时发生。

**问题一：全屏保护把回复静默删了（真 bug，已修）**

```text
16:20:36 [sender.py:192] 本轮跳过发送：前台是全屏应用（narakabladepoint.exe），不抢焦点
16:20:36 [consumer.py:290] 本轮未发送（跳过或已发过）
```

原路径：`skipped → break → sent_parts == 0 → ACK`。事件被 ACK 掉，模型调用已花，
回复文本已生成，用户什么都没收到，日志只有一行 INFO——**和"模型没生成"无法区分**。

| 情形 | 原来的处理 | 现在 |
|---|---|---|
| 已发送过 | ACK 丢弃 | ACK 丢弃（不变） |
| 熔断中 / 速率超限 | ACK 丢弃 | ACK 丢弃（不变，故意） |
| **全屏保护跳过** | **ACK 丢弃** | **不 ACK，15s 起退避重试，最多 5 分钟，超时 WARNING** |

多段消息只有部分段被跳过时，重试靠 `part_key` 幂等只补缺的那几段（`test_skip_after_partially_sent_resends_only_missing_parts`）。

**问题二：私聊一小时只能回 3 句（配额设计错，已修）**

| 时刻 | 消息 | 决策 |
|---|---|---|
| 16:02:48 | 第 1 条 | `reply` |
| 16:20:33 | 第 2 条 | `reply` |
| 16:21:56 | 第 3 条 | `reply` |
| 16:22:47 | 第 4 条 | **`no_reply` / `quota_exceeded`** |
| 16:23:37 | 第 5 条 | **`no_reply` / `quota_exceeded`** |

一小时 3 条不是 bug，是当年写的 `passive_hourly=3`。**错在它把两个正交维度压成一条线**：
`SendKind`（谁发起）× `SendScope`（私聊/群聊）。"一小时回 20 句"在私聊是聊天，
在群聊是刷屏，同一个数字没有统一语义。

修法：`SendQuotaPolicy.decide(records, kind=..., scope=..., now=...)`，
**`scope` 强制无默认值**——默认成其中一个就把判断藏起来，而藏起来的判断正是事故原因。

| 场景 | 旧 | 新 |
|---|---|---|
| 私聊被动 | 3 条/时、20 条/天 | **300 条/时、1000 条/天**（按要求先落 30/200，随后调至 300/1000） |
| 群聊被动（被 @） | 同上 | **150 条/时、500 条/天**（先落 10/30，随后按要求调至 150/500） |
| 群聊主动 | 1 条/天、间隔 120 分 | 不变 |
| 通道 `rate_guard` | 3/分、12/时（不分场景） | 私聊 10/分、300/时；群聊 8/分、150/时（按 `@chatroom` 后缀判） |

配置项 `NEXUS_SEND_QUOTA_PASSIVE_HOURLY/_DAILY` **删除而非保留别名**：留着名字就等于
留着"一个上限管所有会话"的误解。

**同时调了时延（用户明确同意）**：详见《W1-W4 开发清单》§5.5 的七段时间账。
只改 4 个配置，未改代码逻辑：

| 配置 | 旧 | 新 |
|---|---|---|
| `AUTO_REPLY_INTERVAL_SECONDS` | 3.0 | 0.5 |
| `AUTO_REPLY_THINK_DELAY_MIN/MAX` | 4 / 18 | 2 / 8 |
| `CHANNEL_POLL_INTERVAL_SECONDS` | 2.0 | 1.0 |
| `CHANNEL_RHYTHM` | `calm` | `natural` |

`TYPING_SPEED_CPS`、`verify_target_chat`、配额/熔断/限速一律未动。

**测试**：`send_quota` 单测 17→21（补分轴回归）、消费端新增 4 条（不 ACK / 退避 /
到期 WARNING 放弃 / 只补缺段）、通道包 124→128；`gate.py` 6 步全绿，572 unit+contract。

### 9.3 未解决问题（按优先级）
| 优先级 | 编号 | 问题 | 为什么重要 |
|---|---|---|---|
| P1 | **TD-14** | 真 @ 依赖 OCR（`winsdk` 未装），失败时整条回复被 ACK 丢弃 | 🟡 2026-11-25 已修"保消息"（OCR 不可用→普通文本、依赖进清单+preflight+已装）。当天 6 次尝试 0 次成功、6 条回复可能未送达；真 @ 能否落 `atuserlist` 仍需**关微信后单条验证** |
| P1 | **TD-13** | 通道 → 平台投递失败即丢事件（timeout / 409 都丢） | 🟡 2026-11-25 已改为三态 + 待重投队列（退避 2s→60s，上限 6 次）；当天又丢 1 条（11:02 timeout）。待真机验收 |
| P1 | W6-R2-C／反思 | `agent_reflections` 全表 0 行：`memory_corrections_enabled=true` 时 `_reflect` 直接 return | 心智模型文档宣称"反思跨会话"已落地，实际一条都没跑过。关闭是 W6-R2 拆来源线时的临时措施且**没有恢复条件**；要不要恢复需要单独决定（会新增模型调用与影响关系判断） |
| P1 | W6-R2-A／B | 可观测余项、持久任务及聊天／增强解耦 | A供应商attempt与Embedding／Rerank费用、总账舍入和完整时间线未闭合。B锁后竞争、995／1990条数量压力及逐条审计已隔离验证；真实2×峰值分布、完整业务链P95、来源预算／过载及运维演练仍待验。续作见[W6-R2计划](20-会话能力/全渠道智能会话Agent平台_W6-R2_续作计划与进度.md) |
| P1 | W6-R2-C／P5-R7 | 记忆纠错与所有召回出口防复活 | 默认关闭的本人显式精确引用纠正入口及知识／conversation同事务屏障已接通并有隔离证据；非引用、窗口外、群聊转述／旧助手复述及按值发现来源未闭合，精确删除范围、无原文恢复清单、回填和生成／发送前版本复核仍未完成。`executing`中断需人工核验，原始消息未物理删除 |
| P1 | W6-R2-D／P3-R3 | 有界会话段、上下文拍一拍与回采歧义 | 默认关闭的上下文拍与显式群问有界义务已接线；Agent反问义务、实际送达／回采一致性和拍一拍人工自然度验收仍未完成 |
| P2 | W6-R2-E | 私聊主动找话题、热群自然接梗 | 尚无新主动候选闭环；先完成B/C/D，再分别做影子评估与另行授权。不得放宽配额／偏好阈值或冷群刷屏 |
| P3 | W6-R2-F／P6-R1／P6-R2 | Langfuse／时序图谱可选PoC及broker门槛 | 尚无组件PoC；复用已有Tracer，先按负载和synthetic评测决定是否试用；不将RabbitMQ／Kafka／图谱接入作为基础修复前置 |
| P1 | W3／W5 | 群聊控制补丁启用与真微信验收 | 自动化实现完成；`NEXUS_GROUP_CONTROLS_ENABLED`默认false，尚未修改真实配置或重启。先验原始@他人、补充合并及暂停／恢复，不以离线测试冒充真机 |
| P1 | W5／P4-R5 | 多问内容覆盖与核验删句可追溯 | 最新合成burst16/19覆盖；b05漏定位文件和清理后验证，b06漏凭据／备份。历史真实三问原稿未保存，无法唯一归因模型或核验；结构合并修复不代表内容质量闭合 |
| P1 | P5-R7 | 旧计划取消／取代和私密披露自然表达 | 只有精确引用的本人自我纠正可由默认关闭入口失效旧来源；“计划取消／替代”的完整事件生命周期、非引用纠正和私密披露自然表达仍待做，不能把有意不披露说成记性不好 |
| P1 | P3-R3／W6-R1 | 拍一拍失败与重复模板回采关联 | 09:08来源校验可复现消息时钟领先处理时钟37.871ms，但原异常未留存，不能认定唯一原因；24h同文最早pending匹配仍可能串旧模板，须独立修复 |
| P1 | P3-R2 | 图片／已有收藏表情 | 静态图/动图/视频封面/语音转写均已真机可用；表情链路已由 V2.0 接管（检索+架子+自主收藏），UI 收藏动作真机通过并进入**影子观察**，放量前置项是 `taste`/`social` 两维接线（见 V2.0 §19.3）。原生表情 typed 出站（B2／B3）仍是旧口径，不再推进 |
| ~~P0~~ | — | ~~真发未验证~~ | ✅ 已完成，见 9.2 |
| ~~P1~~ | ~~P4-R11~~ | ~~人设不分私聊/群聊~~ | ✅ 已闭合（`GROUP_RULES` / `DIRECT_RULES`） |
| ~~P1~~ | ~~W6 / P1–P3 / M11~~ | ~~鲸鱼娘身份、称呼、偏好与模板互相打架~~ | ✅ 整体调整与自动化验收完成；普通昵称不驱动负面情绪，用户经历仍过证据门禁；待新启动平台真机验收 |
| ~~P1~~ | ~~W6-R1~~ | ~~开发者认知与权限混用、称呼无场合来源、生成即刷关系~~ | ✅ 微信端实现与自动化验收完成，迁移及本地配置已启用；熟悉以实际回采为准，保留社交遗忘防复活，真微信待用户启动验收 |
| P1 | P3-R4 / W6-R1 | 23:41 漏回复补丁后的真微信验收、私聊原缺答原因确认 | 离线回归已通过；群聊错ACK原因已证实，私聊原稿未保存，仅复现并修复称呼提议误杀路径；不自动补发或重启 |
| P1 | M6 | 午夜时段补丁后的真微信验收 | 时区重复平移已复现并修复，25条新增回归及gate通过；须用户按原方式启动后确认，不能用已发旧回复作补丁验收 |
| ~~P1~~ | ~~P4-R10~~ | ~~`recent_messages` 恒为空~~ | ✅ 已闭合（元组游标装配历史） |
| ~~P1~~ | ~~P3-R7~~ | ~~发送后不还原用户窗口~~ | ✅ 已闭合（`restore_foreground`） |
| ~~P2~~ | ~~P4-R12~~ | ~~`max_chars` 硬编码 200~~ | ✅ 已闭合（默认 400，可配） |
| ~~P2~~ | ~~P4-R13~~ | ~~`reason_code` 塞模型自由文本~~ | ✅ 已闭合（机器码 + `model_reason` 分列） |
| ~~P2~~ | ~~P4-R8~~ | ~~成本恒为 `null`~~ | ✅ 已闭合（`ModelPricing` 计算，可 SQL 求和） |
| ~~P3~~ | ~~P5-R1 / P5-R4~~ | ~~记忆抽取与落库未做~~ | ✅ 已闭合（受控谓词 + 身份解析 + 抽取 + 画像注入） |
| ~~P3~~ | ~~P5-R2 / P5-R3~~ | ~~向量检索与 rerank 未做~~ | ✅ 已闭合（bge-m3 + bge-reranker-v2-m3，情节记忆进 Prompt） |
| ~~P3~~ | ~~P5-R5~~ | ~~遗忘执行器未做~~ | ✅ 已闭合（`POST /internal/forget`，事实/候选/向量三处物理删除） |
| ~~P4~~ | — | ~~会话内触发遗忘~~ | ✅ 已闭合（先问后删，模板回复不经模型） |
| ~~P4~~ | ~~P5-R6 / P4-R3 / P4-R5~~ | ~~`Claim` 抽取与证据绑定~~ | ✅ 已闭合（抽「关于对方/本次对话」的断言 → 绑证据 → 删掉验不过那句） |
| ~~P4~~ | ~~P5-R7~~ | ~~私聊经历跨群不知、画像与事件混用~~ | ✅ 已闭合（独立来源事件、主体共享与披露、衰减/确认、遗忘防复活；迁移/启用完成，待用户真微信验收） |
| ~~P4~~ | ~~P6-R3 / P6-R6~~ | ~~成本聚合与 trace 串联~~ | ✅ 已闭合（`/internal/stats` + `/internal/trace/{id}` + 月度预算闸） |
| P5 | **P6-R2** | 本地Tracer已接入；OTLP exporter未验证 | P6-R1由W6-R2-A首批离线验证；默认只有本地日志，持久账本／OTLP仍待验 |
| ~~P5~~ | ~~P6-R4~~ | ~~没有评估集，改 Prompt 只能靠人眼抽查~~ | ✅ 已闭合（**以 W1 的形式交付**：100 条语料 + 7 个指标 + `--compare` 对比，见 §9.2i） |
| ~~P4~~ | ~~兴趣信号缺失~~ | ~~`ParticipationSignal.interest_score` 恒 0~~ | ✅ 已由 Agent 自身偏好供分；当前群聊 A3 仅影子观察，见 P1–P5 §12–13 |

### 9.4 三个不要再踩的坑

1. **不要用「窗口尺寸」解释 UIA 不可用。** 实测同一进程 894×647 与 2574×1414 下 UIA 树节点数完全相同（都是 2 个节点、0 个 EditControl）。真正决定树是否物化的是 vendor `accessibility.py` 热写 `Weixin.dll` 的 Qt accessibility gate byte。`UiaSender.start()` 已负责预热。
2. **不要靠"缩短 `TYPING_SPEED_CPS` / `THINK_DELAY`"来「优化体验」。** 它们是防火墙不是性能旋钮。旧路径实测「收到消息 2 秒后开始生成 → 瞬间粘贴 191 字 → 0.35 秒后发送」，而真人要 2~5 分钟。
   用户嫌慢时的**正确顺序**：先算七段时间账（《W1-W4 开发清单》§5.5），只动工程延迟
   （轮询 / worker tick）；动 rhythm 或 `THINK_DELAY` 必须说明代价并取得明确同意，
   然后写回文档的"已批准基线"表。`TYPING_SPEED_CPS` 与 `verify_target_chat` 不在此列，一律不碰。
3. **切 `uia` 前必须清 Redis Stream。** 通道启动会消费积压，测试遗留的 `response.ready` 会被真的发出去：

```powershell
docker exec nexus-redis redis-cli DEL nexus.events
docker exec nexus-redis redis-cli --scan --pattern "nexus:sent:*"
```

### 9.5 建议的下一步顺序

按「用户能立刻感知」排序，而不是按 P 编号：

```text
1. ✅ 验证真发（见 9.2）
2. ✅ P4-R11 人设分场景
3. ✅ P3-R7  发送后还原窗口
4. ✅ P4-R10 对话历史装配
5. ✅ P4-R12 max_chars 可配
6. ✅ P4-R13 reason_code 结构化
7. ✅ P4-R8  成本聚合
8. ✅ P5-R0/R1/R4 记忆治理（受控谓词 + 身份解析 + 抽取 + 画像注入）
9. ✅ TD-7 `OutboxRelay` 加 `SKIP LOCKED`
10. ✅ P5-R2/R3 向量检索 + rerank（情节记忆进 Prompt）
11. ✅ P5-R5 遗忘执行器（POST /internal/forget）
12. ✅ 会话内触发遗忘（先问后删）
13. ✅ P5-R6 / P4-R3 / P4-R5 陈述抽取与证据绑定
14. ✅ P6-R3 / P6-R6 成本聚合 + 月度预算闸 + trace 串联
15. ✅ 群聊跨人修复（召回按发言人收窄 + 历史按成员编号）
16. ✅ 群消息发送者前缀 + @ 按昵称识别
17. ✅ 真机群聊灰度：dry（只看不回）→ uia（只 @ 才回）
18. ✅ **W1 评估集**（[微信聊天功能开发清单 §4](20-会话能力/全渠道智能会话Agent平台_微信聊天功能开发清单_W1-W4.md)）—— 改任何 Prompt 之前先有尺子
19. ✅ **W2 发送护栏**（配额 / 作息 / 熔断）—— 复用 `chat_actions`，未建新表
20. ✅ **W3 对谁说 + 分条**（含通道侧按实际条数限速）
21. ✅ **W4 兴趣分换主体**（`NEXUS_INTEREST_THRESHOLD=0.64`，实测定的；旧的"发言人画像相似度"语义已删除）
22. ✅ **P1–P5 她自己的偏好**（[方案](20-会话能力/全渠道智能会话Agent平台_偏好与主动发起_P1-P5.md)）—— 种子偏好（3 喜欢 / 6 厌恶）+ `agent_preferences` 长出来的偏好 + 悬着话头检测。**喜欢用 embedding、厌恶用字面模式**（实测：embedding 会把"你在干嘛呢"判成 0.696 的"被问是不是 AI"）。G1 拒绝自我繁殖是命门
23. ▶ **偏好灰度**：本地 `NEXUS_INTEREST_OPEN=true` + `NEXUS_INTEREST_SHADOW=true`；只看白名单群的 `reason_code=interest_shadow` 与 `model_reason`，影子观察达标前不真发
24. ▶ **P5 主动发起**：`NEXUS_FOLLOW_UP_ENABLED=true`（默认关）先在私聊跑一周，确认措辞与配额
25. ⏰ **【已排期 · 勿忘】2026-11-01 审影子记录，决定群聊兴趣接话是否真发**

    背景：用户决定**先开影子模式**（`NEXUS_INTEREST_SHADOW=true`，已在本地 .env 配好）——她照常算分、
    照常写 `chat_actions`（`reason_code='interest_shadow'`），但**不发送**。
    目的是在零风险下拿到"她本来打算接哪些话"的原文，而不是只看命中率数字。

    到期要做的事：

    ```sql
    -- 她本来会接的话都在这里
    SELECT ca.occurred_at AT TIME ZONE 'Asia/Shanghai' AS at,
           left(coalesce(m.content->'parts'->0->>'text',''), 50) AS 触发消息,
           ca.model_reason AS 她打算怎么接
    FROM chat_actions ca
    LEFT JOIN messages m ON m.message_id = ca.target_message_id
    WHERE ca.reason_code = 'interest_shadow'
    ORDER BY ca.occurred_at DESC;
    ```

    **判断标准（达不到就继续待在影子模式，别急着真发）**：

    | 观察项 | 合格线 | 不合格怎么办 |
    |---|---|---|
    | 命中原文里"确实在聊吃的/她的口味"的占比 | ≥ 70% | < 70% 说明阈值偏低，抬到 0.68 再看 |
    | 出现"加班/工作/八卦/别人的私事" | 0 条 | 出现即不合格，抬阈值 |
    | 命中次数 | ≥ 3 条/天 | 太少说明阈值偏高或白名单群不够热，需要另想办法验 |
    | 同一话题反复命中 | 无 | 说明要加"同话题 24h 一次"限制 |

    全部合格才把 `NEXUS_INTEREST_SHADOW=false` 切成真发（改完要跑 stop-nexus.bat / start-nexus.bat）。
    **影子记录里 `model_reason` 就是她打算说的那句话**（`would_say:` 前缀），一起看措辞。
    **真发后第一周仍然只跑 fishTest 群。**
26. ✅ **W5 阶段 3 连发覆盖评估器 + synthetic 基线**：7 个 synthetic bursts / 19 个必答项：15 覆盖（0.7895）、3 个 burst 有漏项（0.4286）、平均物理回复 1.5714 条，judge/generation 错误均为 0，成本 4,497 微美元。新增 b07 非 directed 群聊兴趣样本已覆盖锅底建议。**仅为 synthetic 基线，不代表实群通过。** 详见 W5 §7 与 `tests/eval/baseline-bursts.json`。
27. ✅ **群聊兴趣连发独立聚合路径**：普通 W5 群聊仍只合并 directed 消息；兴趣路径只收集同群同发送者、相邻间隔不超过静默窗的非 directed 连发。偏好批量逐条打分、取最强命中；逐条 `chat_actions` 留痕，shadow 批次不写 outbox。运行静默窗默认修正为 6s、硬上限 20s、最多 5 条，`/health.message_merge` 暴露实际值。真实测试使用普通 `start-nexus.bat` 和本机 `.env` 的 `NEXUS_INTEREST_SHADOW=false`，聊天范围由现有 allowlist 控制，不增加专用启动模式或额外过滤器。
28. ✅ **记忆来源与人设校准**：用户画像候选必须有当前消息 ID、当前消息内未加引号的逐字证据和明确说话人自指；缺来源的旧事实不注入 Prompt、也不作为已知事实；口味候选缺少明确偏好表达时拒绝。新增会话内承诺账本：`记一下：谁欠谁：事项` → 发起人确认 → 查询/`结清：谁欠谁：事项`；记录只在原会话，并纳入“遗忘承诺”。身体状态不再写成常驻口头禅；烦躁表达改为调侃，不再引导卖惨；普通私聊目标 ≤60 字，复杂答复分条。两条错误饮食候选已拒绝、错误 active fact 已撤回。932 unit+contract、全库 mypy、15 条分层契约、Ruff 通过；隔离库 migration round-trip + 8 条 PostgreSQL 集成用例通过。
22. ⏸ 社交观察表 / 知识摄取 —— 本期不做，见 W 文档 §9
22. ✅ **M0–M6 心智模型**（[设计方案](20-会话能力/全渠道智能会话Agent平台_心智模型设计方案_M1-M6.md)）—— 让鲸鱼"一直是她"而不是"每轮重演"。M1/M3/M4/M5/M6 已落地并过真模型探针；**M2（记忆流重要性）留待 M0 指标在真机跑出基线后再决定**，因为它要动抽取链路
22. ✅ **M7–M11 心智模型第二阶段**（[设计方案](20-会话能力/全渠道智能会话Agent平台_心智模型第二阶段_M7-M11.md)）—— 真机连测发现"有状态"不等于"会表达/会社交"：心情被打到 `(-1.0, 1.0, 0.0)` 导致氛围冰点、群里不 @ 就不接话、拍一拍装死。已落地：情绪动力学重写（目标点 EMA + 习惯化 + 半衰期收紧）、表达策略层（调侃/短怼，烦躁不再导向卖惨）、对话粘性（10 分钟 / 3 连轮；有效续聊按被动额度，不占主动额度）、拍一拍（模板短回应 + 落库额度 + 玩笑拒收；系统模板跳过模型证据门禁并写独立审计码）、反思跨会话、门禁四类禁入清单
23. ▶ **真机验证心智状态**：私聊故意挑衅→道歉四轮，看 `agent_thoughts` 与回复底色是否逐轮变化；跑一天后看 `agent_moods` 是否在没人说话几小时后回基线
23. P6-R2 OTLP验证；P6-R1本地接线已由W6-R2-A首批完成，持久调用账本仍待实施
24. ✅ **权限与准入（[AC1–AC8 实施](20-会话能力/全渠道智能会话Agent平台_权限与准入_AC1-AC8.md)）** —— 角色、名单、两步确认、准入闸、策略下发、自然语言指令与本机 break-glass CLI 已实现并通过隔离验证。
    本机 owner/token 与唯一 creator 已配置；精确联系人查询代码已实现，但运行中的平台/通道尚未加载新代码。重启后可用唯一昵称/微信号提案，确认后才会更新名单。
```

**W 系列（微信聊天行为）的任务编号、设计约束、风控红线都不在本文件里**，
见 [全渠道智能会话Agent平台_微信聊天功能开发清单_W1-W4.md](20-会话能力/全渠道智能会话Agent平台_微信聊天功能开发清单_W1-W4.md)。
本文件只记进度。

### 9.6 群聊灰度的分级计划（2026-11-01 起）

**总原则：每一级都只在 `fishTest` 群、只在大号在场时进行；升一级之前先看上一级的
`chat_actions.reason_code` 分布是否合理。**

| 级别 | `SEND_BACKEND` | 触发条件 | 观察什么 | 升不上去的信号 |
|---|---|---|---|---|
| ~~L1 只看不回~~ | `dry` | 所有群消息都会决策 | ✅ **已通过**，见 9.2g | — |
| ~~L2 被 @ 才回~~ | `uia` | `mentions` 命中（`@我真的不是肥鱼`）或引用 Agent 的话 | ✅ **已通过真发**，见 9.2h | — |
| L3 主动参与 | `uia` | Agent 自身偏好命中 + B/C/D/E 四道限制 | 影子记录的触发原文与 `would_say` 是否合适 | 🟡 当前仍是 `interest_shadow`，**不发送**；达标后才可切真发 |

**L1/L2 起步命令**（两个终端，先起平台再起通道）：

```powershell
# 0. 跑过 gate.py --full 之后必须先清库（那一步会自动清，这里只是提醒）：
uv run python scripts/db_clean.py

# 1. 平台
uv run uvicorn nexus.bootstrap.api:create_app --factory --host 127.0.0.1 --port 8000 --log-level info

# 2. 通道（在 channels/wechat_desktop 下）
uv run python -m nexus_channel_wechat
```

⚠️ **灰度观察期间不要跑 `gate.py --full`**：它末尾的 `db cleanup` 会清空开发库，
观察中的历史与 `chat_actions` 审计链会一起消失。日常改代码用不带 `--full` 的那条。

**看结果**：

```powershell
curl "http://127.0.0.1:8000/internal/stats?tenant_id=t1&days=1"
# 逐条追：decision.reason_code / model_reason / cost
curl "http://127.0.0.1:8000/internal/trace/45019369125@chatroom:<local_id>"
```

**P3-R2（媒体下载）与 P7（官方通道）不建议现在做。** 桌面微信通道的天花板是封号而不是功能，在它上面做深度优化收益会随账号风险一起蒸发；P7 需要企业认证，没有认证动不了。

**2026-11-01 更新**：上面是此前建议，不再作为当前图片范围的阻塞。
用户已授权P3-R2静态图片理解与文字接话，代码与合成验证已完成，真实微信仍待授权验收。
动图、原生表情、语音和真实发图仍未交付，边界见[图片理解 P3-R2](20-会话能力/全渠道智能会话Agent平台_图片理解与文字接话_P3-R2.md)。

### 9.7 当前状态（2026-11-09 收工）

**HEAD 是 `6bf56cf`，工作树干净，未推送。** 今天这一轮把「她看懂别人发的东西 + 自己会发表情」打通到可验收：

| 能力 | 状态 | 真机证据 |
|---|---|---|
| 动图多帧 | ✅ 已交付 | 33 帧梗图第 3 帧就是正脸；`:590` 读出 3 帧 |
| 视频封面 | ✅ 已交付 | 7/7 视频消息命中 `_thumb.jpg` |
| 语音转写 | ✅ 已交付（默认关） | 2 秒真实语音 → SILK → SenseVoiceSmall 转写成功 |
| 看图记忆 | ✅ 已交付 | `image_gist` → `media.observed`，历史里显示「你当时看到过：…」 |
| 引用里的表情/图片/语音 | ✅ 已交付 | `:593` 312 KB、`:595` 3 帧、`:14326` 图片 38 KB；链接类引用按设计不动 |
| 她自己去发表情 | ⏳ **dry 待验收** | 面板匹配离线 80/80；评估里挑了 7/79，语义正确 |
| 她主动发原生语音 | ⏳ **代码就绪，真机待验（一条都没发）** | 2026-11-23：平台决策（`ext.voice`）+ 通道 TTS/回环/长按/回采全链路已实现，`probe_voice_out.py` 五个子命令；真机只验到「合成 3.36s」与「线缆通、默认麦克风不对」。未按过按钮、未发出任何语音 |

**`.env` 里与今天相关的开关**（都不进仓库）：

```text
NEXUS_VOICE_ASR_ENABLED=true                       # 语音转写（Node ≥ 18）
NEXUS_STICKER_CATALOG_FILE=<repo>/.state/sticker_labels.json          # 平台：目录进 Prompt
NEXUS_CHANNEL_STICKER_CATALOG_FILE=<同上>                             # 通道：可发目录
NEXUS_CHANNEL_STICKER_SEND_ENABLED=true
NEXUS_CHANNEL_STICKER_DRY_RUN=true                 # 只记「本会点哪一格」，不点
```

**表情目录标签是生成物，不在仓库里**：`channels/wechat_desktop/scripts/describe_stickers.py`
一次性跑出来写进 `.state/sticker_labels.json`（已 gitignore）。她的收藏变了就要重跑。

**验收顺序（用户侧）**：

1. 重启平台(8000) + 通道(8001)；
2. 私聊发一条「引用一条表情/一张图」的消息 → 看她是否真的看得见；
3. 找几句情绪到位的闲聊 → 通道日志出现
   `表情 dry-run：本会点击 cell=(r,c) score=… margin=…（未发送）` 说明面板匹配也对了；
4. 确认格子无误后，才把 `NEXUS_CHANNEL_STICKER_DRY_RUN=false` 翻过来——**这是唯一需要单独点头的一步**。

**还没做的（下一批的入口）**：

- 被引用表情在本机没有文件时只有占位（`:599`）——`emoticon.db` 的官方描述表不覆盖非商店收藏，
  要另找语义来源；
- 商店贴纸包不在范围（只做「❤收藏」）；
- 面板几何是当前窗口尺寸量的（1320×960），换分辨率要重量（匹配不上会拒绝发送，不会点错）；
- 兴趣接话质量审计、记忆纠错 W6-R2-C 仍挂着；
- 集成测试与真实运行共库，灰度观察期间不要跑 `gate.py --full`。
