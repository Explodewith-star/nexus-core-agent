# 项目约束

全渠道智能会话 Agent 平台。Python 单栈（锁 3.12），PostgreSQL + pgvector + Redis，
分层由工具强制而非口头约定。

**动手前先读：**

| 要了解 | 看这里 |
|---|---|
| 进度、欠账编号、技术债、已完成能力 | [开发进度追踪](docs/全渠道智能会话Agent平台_开发进度追踪.md) —— **唯一进度事实来源** |
| 人设怎么写、怎么验（三层分离 / 探针） | [config/personas/README.md](config/personas/README.md) —— 改人设前先读 |
| 「有自己的思想」（心情/关系/反思/独白 M1–M6） | [心智模型设计方案](docs/全渠道智能会话Agent平台_心智模型设计方案_M1-M6.md) |
| **微信聊天行为（拟人 / 风控 / W1–W4 任务）** | [微信聊天功能开发清单](docs/全渠道智能会话Agent平台_微信聊天功能开发清单_W1-W4.md) —— 改动前先读约束与红线 |
| **多条消息的聚合（W5「读完整再回」）** | [W5 消息聚合](docs/全渠道智能会话Agent平台_微信聊天功能开发清单_W5.md) —— 含调研对比、六条边界规则、账本语义 |
| 环境要求、目录结构、环境变量 | [README.md](README.md) |
| 分层规则（9 条契约） | [.importlinter](.importlinter) |
| 表结构与删除语义 | [数据库设计 v1](docs/全渠道智能会话Agent平台_数据库设计_v1.md) |
| 技术选型理由（DR-001~006） | [技术栈决策记录](docs/全渠道智能会话Agent平台_技术栈决策记录.md) |

## 命令

```powershell
uv run python scripts/gate.py --full          # 全量闸门 7 步，含需要 Docker 的集成测试
uv run python scripts/gate.py                 # 同上但不含集成测试
uv run pytest tests/unit tests/contract -q    # 零外部依赖，改代码时先跑这个
uv run pytest -m live tests/integration/test_live_llm.py -v   # 真实 LLM（花钱，不进闸门）
```

一律 `uv run`。系统默认 Python 是 3.14，项目锁 3.12，直接 `python` 会用到错的解释器。

## 架构不变量

- **领域层（`*/domain/`）是纯函数**：不读时钟（`now` 显式传入）、不查库、只抛 `DomainError`。
  需要 IO 的判断放到用例层（例：证据核验在 `application/evidence.py`，不在 `domain/output_policy.py`）。
  这条不是洁癖——领域层可重放是灰度对比和故障回放的前提。
- **生成物禁止手改**：`src/nexus/contracts/`、`alembic/versions/`。改 schema 后跑
  `uv run python scripts/gen_contracts.py`；漂移检查会失败。
- **模块间只经 `modules.X.api` 通信**，不得引用对方 domain/application/infrastructure。
- **`infrastructure` 只能被 `bootstrap` 引用**；`interface` 层需要前置动作（如建会话）时，
  由组合根注入可调用对象，不要 import 仓储。

## 改代码时容易错的地方

- **新增 Port 方法或属性 → 同步更新所有 fake**。单元测试用 `cast(ConversationUnitOfWork, fake)`
  绕过类型检查，mypy 抓不到，只有运行时才 `AttributeError`。加完 Port 先跑一遍
  `pytest tests/unit`，别等集成测试。
- **`chat_actions` 兼作「这条消息决策过没有」的标记**。自动回复桥接靠
  `NOT EXISTS (chat_actions WHERE target_message_id = ...)` 判断，所以**新增任何决策路径都必须写它**，
  包括「决定不回复」。漏写会让同一条消息被反复决策、反复烧模型调用。
- **`NEXUS_AGENT_CHANNEL_USER_ID` 为空时自动回复不启动**。这不是可选优化：没有自身渠道身份就
  分不清「别人说的」和「Agent 刚说的」，会自问自答无限循环。改这块代码不要把它降级成有默认值。
- **不要再用「窗口尺寸」解释微信 UIA 的可用性**。这个归因已经被实测推翻：同一进程里
  894×647 与 2574×1414 的 UIA 树节点数完全相同（都是 2 个、0 个 EditControl）。真正决定
  树是否物化的是 vendor `accessibility.py` 热写 `Weixin.dll` 里的 Qt accessibility gate byte。
  改发送路径时不要再去动窗口几何，那只会平白抢走用户的窗口。
- **后台任务有两个（outbox relay + auto reply），共享一个 `stop` Event**。加第三个任务时沿用
  同一模式：`asyncio.create_task` + `stop.wait()` 可提前唤醒 + `finally` 里 cancel 并 await。
- **微信群聊的 `@` 在正文里是昵称，不是 wxid**（实测 `@李孬蛋\u2005`）。只比 `@<self_wxid>`
  永远命中不了，`mentions_me` 恒 False。别名的来源是 `get_self_info()` 的昵称/备注，
  边界用 U+2005 或空白。同理**别人发的群消息正文带 `wxid_xxx:\n` 前缀**（自己发的不带），
  不剥掉会让模型和记忆抽取都吃到 wxid。
- **`ParticipationSignal.interest_score` 全库恒 0（阈值 0.6），所以 Agent 在群里只会在被 @ /
  被引用时开口**。"群里怎么不理人"不要往阈值或策略上找原因——先确认这条消息有没有真的
  带上 `mentions`。要在群里主动水群，必须先给 interest 一个真实来源。
- **被点名时不要给模型"可以不回"的许可**。生成指令按 `ParticipationReason.is_directed` 分岔：
  直接对 Agent 说的消息必须回，沉默许可只留给"它自己判断要不要插话"的那种。早先无条件写
  「不值得回就 `should_send=false`」，实测把「@小号 你在吗」判成了 `model_suppressed`。
- **给模型的选项要写成约束，不是写成可能性**。分条指令第一版是「如果分得开**可以**用 parts」，
  实测只有 1/100 触发；改成「**超过两句话就必须分条**」后升到 29/100。模型不会主动选更麻烦的路。
- **分条会绕过平台配额**。配额按 `chat_actions` 计数（一次决策一行），而一次决策可能真的发 3 条。
  最后一道闸必须建在**真正发送的一侧**按实际条数数（`channels/.../rate_guard.py`）。
  任何新的"一决策多条消息"路径都要先问一句：谁在数真实条数？
- **"跳过"和"放弃"是两件事，混在一起就是静默丢消息**。全屏保护返回 `skipped=True` 只代表
  "现在不方便抢焦点"，事件**绝不能 ACK**——ACK 掉等于把一条已生成、已花过钱的回复删掉，
  而且日志里只剩一行 INFO，和"模型没生成"无法区分（真实事故：用户开着游戏问的话永远没有回复）。
  只有"已发送过""熔断中""速率超限"这三种才是**故意**丢弃。到期放弃必须 WARNING。
- **多条消息的轮次要当成一个整体处理**（W5）。孩子连发 3 句，一次生成、一条回复；
  每条消息都必须有一行 `chat_actions`（批尾 `reply`、其余 `merged`），
  漏一条就会被反复重判。**溢出也必须留痕**（`merged_overflow`），
  否则它们下一轮各自成批，绕回"连着答采访"。
  快照条数要取 `2 × 上限`：只取上限的话溢出消息根本看不见，写不进审计。
- **合并时「最近对话」的游标必须用批首**。用批尾会让同批消息先在历史里出现一遍、
  又在「本轮要求」里出现一遍，模型当成对方在重复强调。这个 bug 不报错、不影响单测，
  只有真链路把 Prompt 打出来才看得见。
- **证据门禁只守"替你回忆一件没发生过的事"，不守"助手自己是谁"**。人设接入后
  「是鲸鱼宝宝啦」被抽取器判成无据陈述删掉——自我称呼是角色设定，永远查不到证据。
  抽取还是模型调用，抽中与否带随机性，症状是"同一套人设、两个场景行为不一致"，
  极难联想到门禁。`claim_extraction._SYSTEM_PROMPT` 里那段排除**别删**。
- **同一条要求，在 rules 里写成「可以」就等于没写**。群聊里"可以轻轻纠正一句"实测
  直接默认不纠正；改成"必须纠正一句"立刻生效。这是第二次踩（第一次是分条指令
  "可以用 parts" 只触发 1/100）。**给模型的选项一律写成约束。**
- **「拟人」不只是节奏和分条，还包括有身体、有偏好、前后一致**。人设里只写
  「直接、简短、不说客套话」等于给了一个没有生活的人，模型会用"我是助手我没有身体"
  填空——实测同一轮里出现「我不吃东西，没法陪你涮」+「番茄锅我完全能吃」，
  90 秒内把「几点？」问了两遍。`prompt.py` 的 `_IDENTITY_RULE` / `_CONSISTENCY_RULE`
  就是为这个加的，**别删**。判断标准：把回复念出来，像不像一个真人在说话。
- **`_IDENTITY_RULE` 里不许断言"是什么人"**。它曾经写着「你是个普通人」，
  与后来接入的「鲸鱼宝宝」人设直接冲突——而 rules 排在 persona 前面，会压掉人设。
  身份由 persona 定义，rules 只负责"有身体、有偏好、别说自己是程序"。
- **人设是内容不是代码**：放 `config/personas/*.md`，用 `NEXUS_AGENT_PERSONA_FILE`
  指过去，改完重启生效。写法和验证探针见 [config/personas/README.md](config/personas/README.md)。
  两条硬约束：**≤400 字**（再长模型只记住前半段，而"底线"通常写在最后）、
  **不许出现时间戳/UUID**（会让缓存永不命中，`StableBlocks` 有保险丝会报错）。
- **聚合的去抖窗口要按实测打字间隔定，不能按直觉定**。第一版取 1.5 秒（所有参考实现里
  最小的），结果对方按 3~6 秒节奏连发三句时**半合并**——第一句被单独回、后两句各自成批。
  半合并比完全不合并更难理解。而且去抖必须**无条件**对每条消息生效：只在"已看到第二句"
  时才等，等于把决定权交给 think_delay 抽到几秒。
- **一组上限不能同时服务私聊和群聊**。配额是 `SendKind`（谁发起）× `SendScope`（私聊/群聊）
  两个正交维度，`passive_hourly=3` 把私聊限成"一小时只能说三句"，实测第 4 句就被判
  `quota_exceeded`，用户看到的却是"我问了好几句它只回一次"。`decide()` 的 `scope` 是
  **强制关键字参数、无默认值**：默认成其中一个就等于把判断藏起来。
- **阈值要测，不要拍**。`interest_threshold` 最初沿用 0.6，实测相关消息的中位数才 0.624——
  那个"看起来保守"的数字实际会让近三成相关消息变成沉默。用
  `scripts/calibrate_interest.py` 量分布再定（当前 0.50：命中 9/10、零误插）。
- **给模型/给指标加"更聪明"的启发式之前，先想清楚它的误报长什么样**。`degenerate_rate`
  一度把「下次开新窗口我这边是空的」判成"模型没看到消息"——启发式必须能区分
  "没看到这条消息"和"在解释自己看不到旧消息"。
- **集成测试与真实运行共用同一个库**，用例只在开头 `TRUNCATE`，跑完留下 `outbox` 里的
  `response.ready`。实测残留的 `conv-p4r1` 被 relay 发布、通道消费，`uia` 后端会去"打开会话打字"。
  `gate.py --full` 末尾有 `db cleanup` 兜底，**灰度观察期间不要跑 `--full`**（会清空观察数据）。
- **改 Prompt / 参与策略 / 字数上限之前必须跑 `uv run python scripts/eval_reply.py`**，
  并与 `reports/eval-baseline.json` 对比。评估集第一版就跑出 3 个真问题，其中
  `output_token_budget` 太紧会让 5% 的消息被静默丢弃（表现为"它不回我"）。
  指标过了也要**点开几条文本看**——曾经指标全绿而模型在回答"这条我这边没有内容"。
- **消息定序必须用 `(occurred_at, channel_sequence, message_id)` 三元组**。微信 `create_time`
  只到秒，同一秒内多条消息只靠时间无法定序：用 `<` 会把上一条一起排掉（历史永远为空），
  用 `<=` + 排除当前 id 会把**还没轮到**的下一条算进来（模型看到"未来的问题"就会答非所问）。
  `find_pending` 与 `recent_messages` 必须用同一套排序键，否则"历史上界"与实际处理顺序错位。
- **Agent 自己的回复不进 `messages` 表**，它靠通道**回采**微信本地库作为普通事件报上来。
  所以对话历史依赖通道回采；换掉通道时要确认它也会上报自己发出的消息，否则模型看不到自己说过什么。
- **`max_chars` 与 `max_output_tokens` 必须联动**。只放宽字数上限会让模型写到一半被
  token 上限硬砍，JSON 半截 → 解析失败 → `invalid_value` 反复重试烧调用。用
  `application/reply.py::output_token_budget(max_chars, configured)`，不要直接传 `max_output_tokens`。
- **`DomainError.retryable` 是失败语义的唯一开关**。默认 `False`：模型输出不合协议重试一万次
  也一样。只有 `LlmUnavailableError(..., retryable=True)`（网络/429/5xx）才保持 pending 重试；
  其余由 worker 调 `ProduceResponseHandler.abandon()` 写 `no_reply / generation_failed:<code>` 收尾。
  新增错误类型时想清楚它该落在哪一侧。
- **`chat_actions.reason_code` 只能是闭集机器码**。模型给的理由进 `model_reason` 列。
  塞进同一个字段会让审计码无法 `GROUP BY`，也无法约束长度。
- **改表结构必须同时改迁移**。2026-10-30 加的两个索引只改了模型和运行中的库、漏了迁移，
  于是"新环境从迁移建库"会缺索引，症状是"消息一多就慢"，很难查到缺索引上去。
  改完跑 `alembic downgrade -1` → `upgrade head` 往返验证。
- **自引用外键必须 `deferrable=True, initially="DEFERRED"`**。否则 supersede/版本链无法在
  同一事务内完成（`fact_records.superseded_by` 就是因此改的）。
- **新会话首次写消息：先 `conversations.save()` 再 `messages.add()`**。顺序反了直接
  `ForeignKeyViolation`（P1-R2 抓到过）。
- **同源外键顺序坑：先写 `fact_records` 再写 `memory_candidates`**。候选表的
  `resulting_fact_id` 外键指向事实表，反过来就是 `ForeignKeyViolation`（P5 抓到过）。
  这两个坑内存替身测试都抓不到，只有真库会炸——**加落库逻辑必须配一条集成测试**。
- **`fact_records` 同一 `(subject, predicate)` 至多一条 ACTIVE**（`uq_fact_records_active`
  部分唯一索引）。所以集合型谓词（爱好这类）只能"更新成并集"再 supersede，不能插第二行；
  一次观察里同一谓词的候选要先收敛（标量取置信度最高、集合先并集），否则同一条消息会产出
  "被取代的旧值 + 新值"两行。
- **supersede 的生效时间必须严格晚于旧事实的 `valid_from`**，否则 `valid_to <= valid_from`
  被领域层拒绝、更新直接丢失。微信 `create_time` 只到秒，同秒改口很常见，所以抽取侧会把
  生效时间推到旧事实 +1 秒。**不要删掉这个保护**。
- **隐私只打码原文、不进事实值**。`contains_forbidden(value)` 命中才拒绝整条候选；
  消息原文命中时只 `redact()` 掉敏感片段，因为 `text_snippet` 要落库、同时又是"事实来源"
  的唯一线索。整条丢弃会让"一句话里顺带提了手机号"连带丢掉这句话里所有正常信息。
- **召回段按相关性排序，不按时间排序**。`render_recalled` 里这两件事必须同时成立：
  只按时间排会把 reranker 的第一名排到最后（检索做的功全扔），只给相关性不给时间
  会让模型把一周前的状态当成现在的。所以是"**相关性降序 + 每行带时间戳**"。
  实测踩过：改成时间排序后，问"你家宠物"时最相关的"猫打翻花盆"被排到了最后。
- **`embeddings` 是共享向量索引，谁拥有对象谁写它的向量**（`object_type` 显式列了
  `message`）。消息属于会话模块，所以索引与召回都在 `conversation/infrastructure/recall.py`；
  不要去 knowledge 里读 `messages` 表，那是跨模块数据耦合。
- **已索引过的消息不能再花钱嵌入一次**。`uq_embeddings_object` 能兜住重复行、兜不住成本，
  所以 `index()` 先查已存在再决定嵌入哪些。
- **硅基流动 402（额度不足）必须判为不可重试**。它属于"重试一万次也不会变好"那一类，
  归到可重试会让日志刷满、链路变慢，还掩盖真正原因。`_describe_failure` 会把
  "Key 有效、需充值"这句话直接写进错误信息——原始报错是
  `Sorry, your account balance is insufficient`，看到它的人第一反应是"Key 配错了"。
- **遗忘必须按「被遗忘的值」清消息向量**。只删 `fact_records` 等于"用户说忘掉、
  语义检索还能召回"。`purge_containing_text` 会去查 `messages`——注意**它没有
  `tenant_id` 列**，租户在 `conversations` 上，必须 join 收窄，否则是跨租户删除。
- **遗忘里未实现的子系统报 `not_applicable`，不能算成功**。`graph_projection` /
  `summary` / `cache` 目前不存在；算成成功会让审计说谎，将来真接入时以为历史请求
  已清过。同理 `completed_targets` 只记真正做完的目标。
- **遗忘里事实只删一次，不要用"删到 0 条就说明删过了"来判断**。目标按名字排序执行，
  `fact_history` 排在 `structured_fact` 前，第二次 DELETE 返回 0 条并会**覆盖**第一次
  的结果（`ForgotFacts.values`），按值清理向量就静默丢了。用显式标志。
- **`embeddings` 缓存键必须含模型身份**。换模型后同一段文本的向量完全不同，
  混用会让相似度彻底失去意义；部分命中时结果还要回到原位置（顺序错位的症状
  只是"检索不太准"，最难查）。
- **会话内遗忘必须是「先问后删」，且确认语不经模型**。删除不可逆、意图识别有
  误判空间（「我忘了成都的地址」不是遗忘请求）。让模型生成"要删吗"的问句，它可能
  在问句里自行判断删哪些、甚至在没人确认时就说"已经删好了"。
- **确认判定的时间必须与登记时同源**。`forget_requests.requested_at` 若用数据库
  `now()`、而 TTL 拿消息的 `occurred_at` 去减，两个时钟不同源会把「确认」永远判成
  过期（实测踩到）。登记时显式传消息时钟。
- **`ChannelIdentityRepository.ensure` 必须返回库里那行的 ID**，不能返回本次派生值。
  唯一约束冲突时 `DO UPDATE` 不改主键，返回派生值会让调用方拿着"库里不存在"的 ID
  去写 `fact_records`，直接外键失败；分叉之后同一个人还会有两份画像。
- **系统模板回复（遗忘确认这类）也要写 `chat_actions`**。它走 pipeline 的
  `forced_reply` 分支，仍然过 `ProduceResponseHandler`——绕过它就会让这条消息被
  反复重扫、反复问一遍。
- **陈述核验只守「关于对方 / 本次对话」的断言，不要扩到技术判断**。第一版把
  "具体数字、版本号、命令、错误码"也算成需要证据的陈述，实测让它写一条删除日志的
  命令时抽出 8 条全无据可依、整条回复被拦。这类判断在本产品里没有可查语料
  （没有文档库），永远无法满足——把闸门架在永远满足不了的地方等于把 Agent 变哑巴。
- **核验用完的 token 要并进 `draft.usage`**。它是一次真实模型调用，不并进去
  `cost_micro_usd` 会系统性少算一整趟，正是 P4-R8 要防的错账。
- **空模型输出判可重试，不要判 `invalid_value`**。实测同一问题偶发拿到
  `content=''`，判成不可重试就被 `abandon` 掉，用户看到"它不回我"而原因跟问题无关。
- **可观测查询放在 `bootstrap/observability.py`**，不要塞进某个模块的 interface：
  它天然跨 `chat_actions` / `fact_records` / `audit_log`，硬塞进任一模块都会让那个
  模块知道别人的表。trace 用 `message_id` join 还原端到端，**不需要加 trace_id 列**。
- **测试文件名不能跨目录重名**。`tests/unit/x.py` 与 `tests/integration/x.py` 同时存在会让
  mypy 报 "Duplicate module"，且 `pytest` 收集行为不确定。
- **跑集成测试前必须停掉本地平台服务**。服务的 outbox relay 每秒扫 `outbox` 表，与测试的
  `TRUNCATE outbox` 抢同一张表；自动回复 worker 还会消费测试插入的 `messages`。症状是
  "单独跑全过、`gate.py` 连跑偶发 1 failed"，很难查。
- **`.importlinter` 必须是纯 ASCII**。import-linter 用系统编码读配置，中文会导致 GBK 解码失败。

## 心智状态（M1-M6）的坑

- **状态注入"看起来对、跑起来空转"是最常见的失败**。第一版心情增量 0.08~0.18，
  四轮挑衅（起哄→冒犯→冒犯→道歉）跑完，注入给模型的 `## 此刻的你` **四轮逐字相同**
  ——四轮回复的差异全部来自对话内容本身，"她有情绪"这件事在 prompt 里根本不存在。
  单轮测试全绿也发现不了。**改任何状态参数都必须连着跑 `scripts/probe_mind.py`
  并 diff 每轮的注入文本**，不能只看单轮回复像不像人。
- **描述的档位决定状态能不能被表达出来**。`Mood.explain()` 从三档拆到
  valence 五档 × patience 四档之后，"明显更糟"才落得进不同措辞。加了新维度就顺手
  问一句：这个维度的两档之间差多少？差得比单轮增量还大，它就永远动不了。
- **全局状态的衰减速度要按"最坏污染范围"设计**。心情是全局一份，而挑衅是某个人给的：
  耐心若能挂 4 小时，群里被某人连怼两句后她对所有人都凶——外部看是"莫名变凶"，本质是迁怒。
  `PATIENCE_HALF_LIFE` 因此是 90 分钟，明显短于 valence（6h）。
- **情绪只能影响"怎么说"，绝不能影响"发不发"**（D5）。让模型决定要不要主动找人说话，
  等于把风控交给模型。
- **`thought` 绝不进 outbox**，`agent_reflections` 绝不进 `fact_records`、
  绝不进证据池。反思注入时必须带"这是你的猜测"那句标注——少了它，模型会把
  "我觉得他最近很累"当记忆事实复述给用户，而对方从没说过。
- **反思只在私聊跑**。群里一段记录七八个人，从混在一起的文本里总结"这个人"必然张冠李戴，
  而错的关系判断会进 prompt 影响**所有**回复。
- **"她读了"不等于"聊上了"**：`MindService.observe(spoke=False)` 时只动心情不动关系。
  否则群里每条被忽略的消息都算一次互动，一周后每个群友都"很熟"——另一种形式的"对谁都一样"。

## Windows 环境坑

- **中文 stdout 会乱码**，别靠肉眼读 PowerShell 里 Python 的输出做判断。要验中文内容就写文件再读，
  或断言用 `==` 比较而不是打印。
- **不要用 `Get-Content -Raw` + `Set-Content` 批量改源码**。PowerShell 5.1 用系统编码（GBK）读写，
  会把 UTF-8 文件里的中文毁成乱码，并且 `-Encoding utf8` 还会加 BOM（Python 能读，ruff 会报错）。
  批量改文件用编辑工具，或 .NET 的 `WriteAllText` + `UTF8Encoding($false)`。
- **`git commit` 多行信息用 `-F <文件>`**。`-m` 传多行在 PowerShell 下会被折叠，`Out-File -Encoding utf8`
  还会带 BOM（提交信息首字符变成 `﻿`）。写文件时用无 BOM 的 UTF-8。
- **判断工具是否成功看退出码，不要看 stderr 是否为空**。git 把正常信息（`remote: ...`）也输出到
  stderr，PowerShell 会包装成 `NativeCommandError`。

## 真实微信操作纪律（最高优先级）

**微信可能一直开着，而且登录的是真人账号。** 任何可能被微信风控判定为机器行为的操作，
执行前必须先确认微信已关闭——不是"问一句就好"，而是**停下来告知用户需要关闭微信，等确认后再动**。

高风险操作清单（做到任何一项之前都要先关微信）：

| 操作 | 为什么危险 |
|---|---|
| 批量发送 / 连发多条 | 固定间隔连发是最典型的风控触发信号 |
| 遍历大量会话或大量读取历史消息 | 非人类浏览节奏 |
| 修改窗口状态（最大化 / 最小化 / 置顶） | 会干扰用户正在做的事；`ensure_visible` 还会最小化其他所有窗口 |
| 反复重试发送 | UIA 是往当前窗口打字，重试可能让用户收到两条相同消息 |
| 调整 `rhythm` 到 `fast` / `off` | 关掉节流等于把最外层的保护拆了 |
| 缩短 `TYPING_SPEED_CPS` 或 `THINK_DELAY` | 这两项是防火墙，不是性能旋钮。用户抱怨"回得慢"时**不能**顺手调快 |
| 改成逐字输入 | vendor 的粘贴路径虽然瞬间填充、但稳定；逐字输入会被输入法状态打断，失败率陡增 |

**当前已批准的基线（2026-10-31 用户明确同意，改之前先读这张表）**：

| 项 | 值 | 相对最初 |
|---|---|---|
| `TYPING_SPEED_CPS` | 4.0 字/秒 | 未动 |
| `NEXUS_CHANNEL_RHYTHM` | `natural` | 原 `calm`（`burst` 3→6 条 / 300→120 秒） |
| `THINK_DELAY` | 2–8 秒 | 原 4–18 秒 |
| `verify_target_chat` | `true` | 未动 |

用户嫌慢时的正确顺序：先算七段时间账（《W1-W4 开发清单》§5.5），只动**工程延迟**
（通道轮询、worker tick）；动 `rhythm` / `THINK_DELAY` 必须单独说明代价、取得同意、
并写回这张表。

**为什么延迟是必需品而不是洁癖**：实测一条 191 字的回复，旧路径是「收到消息 2 秒后
开始生成 → 1.8 秒生成完 → 剪贴板瞬间填满 191 字 → 0.35 秒后发送」。真人打 191 字
要 2~5 分钟。这个差异在客户端侧极其显眼，而且「每次都是 2~3 秒」比「快」更致命——
稳定本身就是最强的机器指纹。

已知事故：2026-09-21 本机账号触发风控被要求重新登录，诱因就是固定间隔 + 光标瞬移 + 命中同一像素
（详见 `channels/wechat_desktop/vendor/wechatauto/rhythm.py` 的文档字符串）。

**白名单陷阱**：`NEXUS_CHANNEL_WHITELIST` 填的是**会话 chat_id**，不是发送者 wxid。
私聊的 chat_id 才是对方 wxid，群聊是 `xxx@chatroom`。填错不会报错，只是什么都采集不到。

## 提交与文档纪律

- 提交信息带欠账编号：`fix(P4-R4): 证据引用可以伪造` / `feat(P4-R1): ...`。编号来自进度文档。
- 完成一项就更新进度文档：能力清单 + 欠账表格状态 + 变更记录 + 测试基线数字。
- 不要用 `--no-verify` 绕过钩子，不要在 `gate.py` 未通过时提交。
- 没有托管 CI（TD-6：Gitee Go 的 Python 上限 3.9、无 Docker），`gate.py` 是唯一全量防线。

## 不要做

- 不要为了通过测试而改断言或放宽校验——先确认是代码错了还是断言错了。
- 不要把 API Key 写进代码、文档或提交信息（`.env` 已在 `.gitignore`）。
- 不要在**没有明确需求**时改动 `contracts/*.schema.json`，那是跨语言契约，改动会传播到通道适配器。
