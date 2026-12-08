"""应用配置。

所有配置通过环境变量注入（前缀 ``NEXUS_``），禁止在业务代码中硬编码。
"""

from __future__ import annotations

from functools import lru_cache

from pydantic import AwareDatetime, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """进程级配置。"""

    model_config = SettingsConfigDict(
        env_prefix="NEXUS_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: str = Field(default="local", description="local / test / staging / prod")
    log_level: str = Field(default="INFO")
    log_json: bool = Field(default=True, description="本地调试可关闭以获得彩色输出")
    log_span_events: bool = Field(
        default=False,
        description=(
            "把 span.started/span.finished 也写进日志。默认关：实测它们占日志体积 96%"
            "（3 小时 15.9MB/16.5MB），排查时全在噪声里翻。要用就设 NEXUS_LOG_SPAN_EVENTS=true。"
        ),
    )
    person_summary_projection: bool = Field(
        default=True,
        description=(
            "熟人册读按人聚合的投影表（person_summaries）而不是现算事件表。"
            "关掉即回到引入投影前的现算路径——用于灰度对比与回滚。"
        ),
    )

    database_url: str = Field(
        default="postgresql+asyncpg://nexus:nexus@localhost:5432/nexus",
        description="必须使用 asyncpg 驱动",
    )
    redis_url: str = Field(default="redis://localhost:6379/0")
    owner_channel_user_id: str = Field(
        default="",
        description="唯一通过环境配置绑定的创造者 wxid；空值时管理命令不可用。",
    )
    internal_api_token: str = Field(
        default="",
        description="平台与本机通道共享的 Bearer token；启用创造者管理命令时必填。",
    )
    channel_tenant_id: str = Field(default="t1")
    channel_instance_id: str = Field(default="wx-1")
    channel_whitelist: str = Field(
        default="",
        description="兼容迁移用的一次性旧通道白名单导入源；逗号分隔 chat_id。",
    )
    admin_nl_enabled: bool = Field(
        default=True,
        description="是否允许授权私聊中的关键词命中后使用 JSON 模式抽取管理意图。",
    )
    admin_confirmation_ttl_seconds: int = Field(
        default=600, gt=0, description="名单/角色写操作的确认有效期（秒）。"
    )

    deepseek_api_key: str = Field(
        default="", description="DeepSeek 官方 API Key，禁止写入代码或提交"
    )
    deepseek_base_url: str = Field(default="https://api.deepseek.com")
    llm_model: str = Field(
        default="deepseek-flash", description="必须支持 Vision 时用 deepseek-flash"
    )
    vision_enabled: bool = Field(
        default=False, description="图片理解；启用即允许授权范围图片传给已配置的模型服务"
    )
    vision_media_ttl_seconds: int = Field(default=3600, ge=300, le=86400)
    vision_max_images: int = Field(default=3, ge=1, le=3)

    siliconflow_api_key: str = Field(
        default="",
        description="硅基流动 API Key。Embedding / Rerank / ASR / TTS 走这家（DR-002），"
        "对话仍走 DeepSeek。留空时这些能力不可用，但对话与记忆抽取不受影响。",
    )
    siliconflow_base_url: str = Field(default="https://api.siliconflow.cn/v1")

    outbox_poll_interval_seconds: float = Field(default=1.0, gt=0)
    outbox_batch_size: int = Field(default=100, gt=0)

    agent_channel_user_id: str = Field(
        default="",
        description="Agent 在渠道侧的身份（微信通道填 self_wxid）。"
        "留空时自动回复不启动——无法把自己发的消息排除掉，会自问自答。",
    )
    agent_persona_file: str = Field(
        default="config/personas/ds_whale.md",
        description="人设文件路径（相对仓库根或绝对路径）。人设是**内容**不是代码："
        "它会被反复改，改它不该改 Python、不该重跑类型检查，所以放可 diff 的 markdown。"
        "文件缺失时回退到内置默认人设并打 ERROR——不阻断启动，但绝不允许静默回退",
    )
    agent_display_name: str = Field(
        default="我真的不是肥鱼",
        description="账号昵称。人设里自称这个名字，通道启动自检拿它和真实微信昵称比对；"
        "不一致只 WARN（昵称是账号事实，人设要绕着它写，而不是反过来）",
    )
    auto_reply_enabled: bool = Field(
        default=True, description="入站消息是否自动触发回复生成（仍受参与策略与预算约束）"
    )
    contextual_nudge_enabled: bool = Field(
        default=False,
        description="W6 bounded contextual nudge expression; requires separate rollout",
    )
    llm_call_ledger_enabled: bool = Field(
        default=False, description="Durable content-free LLM calls; migrate before enabling"
    )
    conversation_segments_enabled: bool = Field(
        default=False,
        description="W6 bounded reply obligations beyond non-directed soft turn limit",
    )
    conversation_tasks_enabled: bool = Field(
        default=False,
        description="Use PostgreSQL task scheduling instead of legacy auto-reply polling",
    )
    conversation_task_concurrency: int = Field(default=2, ge=1, le=16)
    conversation_task_lease_seconds: int = Field(default=90, gt=0)
    conversation_task_heartbeat_seconds: float = Field(default=20, gt=0)
    conversation_task_deadline_seconds: int = Field(default=1800, gt=0)
    conversation_task_max_attempts: int = Field(default=3, ge=1, le=10)
    persona_roles_enabled: bool = Field(
        default=False,
        description="在已许可的微信本人私聊中按发件人加载大肥鱼角色关系。",
    )
    social_memory_enabled: bool = Field(
        default=False, description="Source-backed names and delivery-confirmed social relationships"
    )
    developer_public: bool = Field(
        default=False,
        description="Allow verified application developer identity in relevant group replies",
    )
    mind_enabled: bool = Field(
        default=True,
        description="心智状态（心情 / 关系 / 内心独白 / 反思）总开关。"
        "关掉后回复与引入这套机制之前逐字节一致——留这个开关不是「以后可能关」，"
        "而是让「回复变差」时能一次变量定位到是不是它",
    )
    mind_utc_offset_hours: float = Field(
        default=8.0,
        description="判定「现在是深夜还是下午」用的本地时区偏移。"
        "领域层只接受朴素算术，时区在这里算好传进去",
    )
    empathy_enabled: bool = Field(
        default=True,
        description="回复前是否先读一次对方情绪（多一次模型调用）。"
        "它只影响「怎么说」，不参与「发不发」。关掉之后与引入之前逐字一致，"
        "留这个开关是为了「回复变怪」时能一次变量隔离。",
    )
    auto_reply_interval_seconds: float = Field(
        default=3.0,
        gt=0,
        description=(
            "worker 扫描间隔：多久查一次有没有待回复消息。这是纯工程延迟，**不承担限流**"
            "——发送频率由通道侧 rhythm 节流与平台发送配额分别把关，调小只让它更早"
            "开始处理，不会让它发得更快。"
        ),
    )
    auto_reply_lookback_seconds: int = Field(
        default=300,
        gt=0,
        description="只处理这么久以内到达的消息。启动时不补历史积压，"
        "否则一次启动会对着一堆旧消息连发生成。",
    )
    auto_reply_think_delay_min_seconds: float = Field(
        default=4.0, ge=0, description="看到消息到开始生成之间的最小随机等待（拟人）"
    )
    auto_reply_think_delay_max_seconds: float = Field(
        default=18.0,
        ge=0,
        description="同上，最大值。固定短延迟是最强的机器指纹，必须随机且不同。",
    )
    auto_reply_history_limit: int = Field(
        default=12,
        ge=0,
        description="Prompt 里装配多少条历史消息。0 关闭（模型看不到上文）。",
    )
    reconcile_shadow: bool = Field(
        default=True,
        description="会话级合并（level-triggered + conflation）的影子模式：只记录"
        "「按新规则会回哪条、会作废哪些」，不改变实际发送。切真跑前要看"
        "硬指向漏回率与 supersede 清单。",
    )
    auto_reply_merge_quiet_seconds: float = Field(
        default=6.0,
        ge=0,
        description="消息聚合静默窗（W5）：这个会话安静这么久才算「这一批说完了」。"
        "按实测连发间隔设定；think_delay 会吸收大部分等待。0 表示关闭聚合",
    )
    auto_reply_merge_max_wait_seconds: float = Field(
        default=20.0,
        ge=0,
        description="消息聚合硬上限（W5）：对方一直不停发，到这个时间也必须先回一次。"
        "没有它，一个连续刷屏的用户能让它永远不开口",
    )
    auto_reply_merge_max_messages: int = Field(
        default=5,
        ge=1,
        description="单批最多合并几条（W5），超了取最后 N 条。"
        "一个人刷 20 句时人也只回最后几句的要点",
    )
    auto_reply_max_chars: int = Field(default=400, gt=0, description="单条回复字数上限（私聊）")
    voice_out_enabled: bool = Field(
        default=False,
        description="她**用语音回**（原生语音气泡）。默认关：通道侧要走虚拟声卡 +"
        "长按录音，且必须由人把默认麦克风设成 CABLE Output。关掉时行为不变",
    )
    voice_out_fast_reply_enabled: bool = Field(
        default=False,
        description="Shorter WeChat merge window and reserved chat capacity for voice",
    )
    voice_out_quiet_hours_enabled: bool = Field(
        default=True, description="Restrict voice replies during the configured quiet hours"
    )
    voice_out_probability_percent: int = Field(
        default=35,
        ge=0,
        le=100,
        description="私聊回复里大约多少比例用语音。**语音是「有时候」才有的语气**，"
        "每句都发语音会变成播报。采样用消息 id 稳定哈希，同一条消息判定固定",
    )
    voice_out_min_chars: int = Field(
        default=2, ge=0, description="低于这个字数不用语音（一个「嗯」不值得占一条语音条）"
    )
    voice_out_max_chars: int = Field(
        default=60,
        gt=0,
        description="用语音的字数上限。太长像念稿，而且 TTS 按字计费；超过就发文字",
    )
    voice_out_test_chat_id: str = ""
    voice_out_test_until: AwareDatetime | None = None
    voice_out_owner_unlimited: bool = False
    auto_reply_group_max_chars: int = Field(
        default=200,
        gt=0,
        description="群聊单条回复字数上限。必须比私聊短：群里的长段落在字数和打字时延上都露馅",
    )
    cross_session_memory_enabled: bool = Field(
        default=True,
        description="跨会话记忆（C1 熟人册 / C2 情节跨会话 / C3 消息跨会话）。"
        "关掉后与引入前逐字一致：不登记接触、不跨会话召回",
    )
    cross_session_days: int = Field(default=30, gt=0, description="「最近认识谁」回看多少天")
    cross_session_limit: int = Field(
        default=8, ge=1, description="熟人册一次最多渲染几个人（多了会把当前对话挤掉）"
    )
    agent_knowledge_enabled: bool = Field(
        default=True,
        description="授知链路（D1/D2）：把「教她的话」存成跨会话知识，并按分寸上锁。"
        "关掉后她只认得当前上下文，与引入前逐字一致",
    )
    agent_knowledge_render_limit: int = Field(
        default=3, ge=1, description="一次最多渲染几条知识进 Prompt（多了会把当前对话挤掉）"
    )
    agent_knowledge_match_limit: int = Field(
        default=5, ge=1, description="召回候选上限，先多取再由可见性过滤"
    )
    quiet_hours_start: int = Field(
        default=23, ge=0, le=23, description="静默时段起点（整点）。深夜不主动搭话"
    )
    quiet_hours_end: int = Field(
        default=8,
        ge=0,
        le=23,
        description="静默时段终点（整点，左闭右开）。跨零点用 start > end 表示",
    )
    send_quota_direct_hourly: int = Field(
        default=300,
        ge=0,
        description="**私聊**单会话每小时最多回几条。私聊每句都是对方挑起的来回，"
        "收紧到个位数会让它变成哑巴。300 已高于 rhythm 档位能给出的持续速率"
        "（natural 约 100~180 条/小时），即实际不再由它约束。0 表示永不发送，不是不限",
    )
    send_quota_direct_daily: int = Field(
        default=1000,
        ge=0,
        description="**私聊**单会话每 24 小时上限（滚动窗口）。必须大于每小时上限，"
        "否则日上限会先把小时上限架空",
    )
    send_quota_group_hourly: int = Field(
        default=150,
        ge=0,
        description="**群聊**单会话每小时最多回几条（被 @ 的被动回复）。"
        "已高于 rhythm 档位能给出的持续速率（natural 约 100~180 条/时），"
        "即实际不再由它约束——群聊的刷屏风险改由 rhythm 节流与主动配额兜",
    )
    send_quota_group_daily: int = Field(
        default=500,
        ge=0,
        description="**群聊**单会话每 24 小时上限（滚动窗口）。必须大于每小时上限，"
        "否则日上限会先把小时上限架空",
    )
    send_quota_proactive_daily: int = Field(
        default=1, ge=0, description="主动发言每天每群上限。比对被动回复严一个量级"
    )
    send_quota_proactive_gap_minutes: int = Field(
        default=120, ge=0, description="两次主动发言之间的最小间隔（分钟）"
    )
    mention_enabled: bool = Field(
        default=False,
        description="允许她在群里**真 @ 到人**（微信里带 atuserlist 的真提及）。"
        "默认 False：这条路径要驱动发送侧的 '@ → 成员弹层 → 选中'，比纯粘贴风险高，"
        "必须真机单条验证过再开；关着时提示词禁止她声称自己 @ 了谁",
    )
    interest_shadow: bool = Field(
        default=True,
        description="影子模式：命中只记账不发送（reason_code=interest_shadow）。"
        "默认 True 是刻意的失败方向——打开了 interest_open 却忘了配这一项时，"
        "得到的是「她判断了但没说」（可回滚、可审查），而不是"
        "「她按未验证的标准在群里开口了」（不可撤回）",
    )
    interest_alive_minutes: int = Field(
        default=30,
        ge=0,
        description="群聊判「还热着」的时间窗（分钟）。群里 6 小时没人说话时"
        "她突然接一句旧话题，是最强的机器指纹",
    )
    interest_alive_min_messages: int = Field(
        default=2,
        ge=1,
        description="上述窗口内至少几条别人发的消息才算「有人在聊」（含当前这条）",
    )
    proactive_group_max_chars: int = Field(
        default=40,
        gt=0,
        description="主动插话的字数上限，比群聊被动回复（200）严得多。"
        "字数直接影响打字时长：4 字/秒下 40 字约 20 秒，180 字要 60 秒以上",
    )
    send_quota_proactive_global_daily: int = Field(
        default=15,
        ge=0,
        description="跨所有会话每天主动发言总次数上限。单群 1 次/天之外的兜底："
        "防止「多拉几个群」把主动发言总量线性放大——那是风控重点看的维度",
    )
    interest_open: bool = Field(
        default=False,
        description="是否允许「主动接话」（W4）。默认关：阈值未校准前放开等于让它在群里乱插嘴",
    )
    memory_tools_enabled: bool = Field(
        default=False,
        description="G1：开放只读记忆查询工具（见 memory_tools）。"
        "默认关：关掉时回复与引入前逐字一致，且不产生额外模型调用",
    )
    group_controls_enabled: bool = Field(
        default=False,
        description="启用当前群30分钟潜水／恢复控制；明确@或引用仍回复，不影响私聊及其他群",
    )
    interest_min_terms: int = Field(
        default=3,
        ge=1,
        description="画像里至少要有几条兴趣词条才计算兴趣分。太少等于用一个标签决定要不要说话",
    )
    interest_threshold: float = Field(
        default=0.64,
        ge=0.0,
        le=1.0,
        description="**她自己的偏好**与这条消息的相似度阈值。0.64 是 bge-m3 实测的"
        "空档中点：相关 5/5 落在 0.698~0.791，不相关 6/6 落在 0.481~0.581。"
        "**注意这个模型的底噪很高**（完全不相关的两句中文也有 0.4~0.55），"
        "所以阈值不能凭直觉往低处调。**不要退回 0.50**：那是旧「相似度合并重心」"
        "打法校准出来的，词一多重心就糊，0.50 会把一半不相关的话判成命中",
    )
    follow_up_enabled: bool = Field(
        default=False,
        description="是否允许她主动接起悬着的话头（P5）。**默认关**：主动开口是最容易"
        "被判机器的行为，先在私聊灰度确认措辞与配额，再考虑放开。群聊主动开口本期不做",
    )
    preference_enabled: bool = Field(
        default=True,
        description="她的偏好系统总开关（打分 + 注入）。关掉等于她没有口味，"
        "但仍会读种子文件——只是不注入也不用于主动接话",
    )
    preference_file: str = Field(
        default="config/preferences/ds_whale.json",
        description="种子偏好文件路径。改完不需要重启就能生效的是它的**内容**，"
        "路径本身要重启。文件缺失会打 ERROR 并降级为「没有偏好」，不会崩",
    )
    preference_weight_threshold: float = Field(
        default=0.30,
        ge=0.0,
        le=1.0,
        description="命中强度 × 偏好强度的二阶门槛。挡住「擦边相关但她其实不太在乎」的",
    )
    preference_learn_enabled: bool = Field(
        default=True,
        description="是否允许她「长出新爱好」。关掉则只用种子文件里的口味",
    )

    memory_enabled: bool = Field(
        default=True,
        description="是否从对话中抽取「关于对方的稳定事实」。关闭则只读已有画像不写。",
    )
    memory_privacy_controls_enabled: bool = Field(
        default=False,
        description="本轮记忆停读/停写与群聊长期学习资格。启用前先验证现有部署的记忆策略。",
    )
    memory_corrections_enabled: bool = Field(
        default=False,
        description="仅对明确自我纠正且唯一匹配的本人引用，封锁旧记忆来源并学习纠正内容。",
    )
    memory_history_limit: int = Field(
        default=8,
        ge=0,
        description="抽取时附带的最近对话条数。太多会稀释提示词，太少看不出上下文。",
    )
    episode_memory_enabled: bool = Field(
        default=False,
        description="跨会话情节记忆：独立来源、日常低风险自动公开、自然衰减。迁移后启用。",
    )

    recall_enabled: bool = Field(
        default=True,
        description="语义召回「更早的相关对话」。关闭时向量索引与检索都不工作，"
        "对话与记忆抽取不受影响。",
    )
    recall_limit: int = Field(
        default=5,
        ge=0,
        description="每次召回多少条更早的消息。0 关闭。",
    )
    embedding_model: str = Field(default="BAAI/bge-m3", description="硅基流动上的 embedding 模型")
    embedding_dimension: int = Field(
        default=1024,
        gt=0,
        description="向量维度，必须与 embeddings 表的固定列宽一致（1024）。",
    )
    embedding_cache_entries: int = Field(
        default=512,
        gt=0,
        description="进程内 embedding 缓存条数上限。一条消息会被嵌两次（查询 + 索引），"
        "缓存让第二次不花钱。无界缓存就是内存泄漏，所以必须有上限。",
    )
    claim_check_enabled: bool = Field(
        default=True,
        description="从回复正文里抽陈述并绑证据（P4-R3）。关掉则证据门禁只看调用方"
        "显式传入的 claims——自动回复路径上等于没有门禁。",
    )
    claim_allow_partial: bool = Field(
        default=True,
        description="部分证据的陈述是否放行。默认放行：聊天场景里因为一句半有依据的话"
        "就整条不发，体验上等于突然不理人。",
    )
    sticker_catalog_file: str = Field(
        default="",
        description="收藏表情目录（JSON：md5 -> 两到八个字的描述）。"
        "留空 = 她不知道自己有哪些表情，也就不会发表情。",
    )
    sticker_retrieval_topk: int = Field(
        default=8,
        ge=0,
        description="表情检索候选数（V2.0）。0 = 关闭检索，退回「全目录标签清单」"
        "（回滚开关；也是向量服务不可用时的降级目标）。",
    )
    sticker_same_global_per_day: int = Field(
        default=4,
        ge=0,
        description="同一张表情跨会话 24 小时的上限。0 = 不限。"
        "单会话的「1 小时 2 次」看不出「她今天在四个群里各发了一遍同一张」。",
    )
    sticker_text_max_chars: int = Field(
        default=15,
        ge=0,
        description="配了表情的那条回复正文上限。真人甩图时不会同时写 30 字小作文。",
    )
    sticker_autolabel_enabled: bool = Field(
        default=True,
        description="通道启动时自动给新收藏的表情打标。关掉就回到「手动跑脚本」。",
    )
    sticker_favorite_enabled: bool = Field(
        default=False,
        description="允许她自己收藏别人的表情（会在真账号上写 UI）。默认关："
        "收藏是永久性账号改动，默认方向必须是「判断了但没动」。",
    )
    sticker_favorite_shadow: bool = Field(
        default=True,
        description="收藏影子模式：只记 would_favorite 不点面板。先观察分布再开真收。",
    )
    sticker_favorite_daily: int = Field(
        default=5,
        ge=0,
        description="评分自动收藏的每日上限（在真正写进面板那一侧计数）。",
    )
    sticker_favorite_score: float = Field(
        default=0.6,
        ge=0.0,
        le=1.0,
        description="收藏阈值。改之前先看 score_parts 是哪一维在给分。",
    )
    sticker_cool_hours: int = Field(
        default=2,
        ge=0,
        description="自发收藏的冷静期（小时）。刚收完立刻用是最强的机器指纹；"
        "管理员明确要求时不受它约束。",
    )
    monthly_budget_micro_usd: int = Field(
        default=0,
        ge=0,
        description="月度模型成本上限（微美元）。0 = 不限制。超限后自动回复停止生成，"
        "并在 /internal/stats 里标记 exceeded——预算没有后果就只是装饰。",
    )
    budget_check_interval_seconds: float = Field(
        default=300.0,
        gt=0,
        description="多久查一次月度成本。每条消息都查一次等于给每次回复加一次聚合查询。",
    )
    forget_gate_enabled: bool = Field(
        default=True,
        description="识别会话里的「忘掉我的某某」并先问确认。关闭后只能走 POST /internal/forget。",
    )
    forget_confirmation_ttl_seconds: int = Field(
        default=900,
        gt=0,
        description="确认有效期。过期后回「确认」不会执行——避免三天后随口一句确认就把数据删掉。",
    )
    rerank_enabled: bool = Field(
        default=True,
        description="用 reranker 重排召回候选。关闭则直接按向量距离排序，少一次调用、少一点延迟。",
    )
    rerank_model: str = Field(
        default="BAAI/bge-reranker-v2-m3", description="硅基流动上的 rerank 模型"
    )

    @model_validator(mode="after")
    def validate_access_setup(self) -> Settings:
        if self.internal_api_token and len(self.internal_api_token) < 32:
            raise ValueError("NEXUS_INTERNAL_API_TOKEN 至少需要 32 个字符")
        if self.owner_channel_user_id and not self.internal_api_token:
            raise ValueError(
                "设置 NEXUS_OWNER_CHANNEL_USER_ID 时必须同时设置 NEXUS_INTERNAL_API_TOKEN"
            )
        if self.memory_corrections_enabled and not self.internal_api_token:
            raise ValueError(
                "启用 NEXUS_MEMORY_CORRECTIONS_ENABLED 时必须配置 NEXUS_INTERNAL_API_TOKEN"
            )
        if self.persona_roles_enabled and not (
            self.internal_api_token and self.agent_channel_user_id and self.owner_channel_user_id
        ):
            raise ValueError("启用 NEXUS_PERSONA_ROLES_ENABLED 时必须配置 Agent、创造者和内部令牌")
        if self.conversation_tasks_enabled and (
            not self.auto_reply_enabled or not self.agent_channel_user_id
        ):
            raise ValueError(
                "启用 NEXUS_CONVERSATION_TASKS_ENABLED 时必须启用自动回复并配置 Agent 渠道身份"
            )
        if self.conversation_task_heartbeat_seconds >= self.conversation_task_lease_seconds:
            raise ValueError("任务心跳间隔必须小于租约时长")
        return self

    @property
    def legacy_channel_whitelist(self) -> tuple[str, ...]:
        return tuple(item.strip() for item in self.channel_whitelist.split(",") if item.strip())


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """进程内单例。测试中可调用 ``get_settings.cache_clear()`` 重置。"""
    return Settings()
