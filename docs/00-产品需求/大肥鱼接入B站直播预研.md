# 大肥鱼接入 B 站直播预研

2026-12-03 留档，供未来立项与复查。用户喜欢 luckui 的直播大肥鱼在彩排里接话的语气。微信声音可先按[语音迭代开发计划](../20-会话能力/微信语音模块迭代开发计划.md)独立验证。直播面对公开观众，还需解决多人同时发言、音画同步及人工控场。

## 1. 值得复看的现场与源码

先看作者的[实机彩排](https://www.bilibili.com/video/BV1xpn66GExn/)。可以留意弹幕到开口隔了多久、连续来弹幕时她挑了哪条，以及换表情时声音是否连贯。作者在视频简介里说明画面、语音和弹幕互动均由插件实际运行产生。观众端还会叠加推流和播放缓冲，测 TTS 耗时需要合成端的时间记录。

**复查版本**为 [luckui/dsh-livestream 提交 6c2f405](https://github.com/luckui/dsh-livestream/commit/6c2f405b5520bea932808c224ba9ca6d65f41756)。README 描述作者采用的 DSH、OBS 和豆包组合。仓库后续更新时，可先与这个提交对比，再判断经验是否仍适用。[固定版本 README](https://github.com/luckui/dsh-livestream/blob/6c2f405b5520bea932808c224ba9ca6d65f41756/README.md)

| 想弄明白的事 | 从哪段代码看 | 对我们的启发 |
|---|---|---|
| 主角究竟用什么声音 | [角色包](https://github.com/luckui/dsh-livestream/blob/6c2f405b5520bea932808c224ba9ca6d65f41756/packages/dsh-livestream/assets/characters/dafeiyu/character.json) · [运行时](https://github.com/luckui/dsh-livestream/blob/6c2f405b5520bea932808c224ba9ca6d65f41756/packages/dsh-livestream/src/dsh/runtime.ts) | 默认主角为豆包「萌丫头 2.0」，设置可覆盖。它是优先试听的公版声线，视频未披露当场的音色设置。 |
| 人多时她听谁 | [弹幕来源](https://github.com/luckui/dsh-livestream/blob/6c2f405b5520bea932808c224ba9ca6d65f41756/packages/dsh-livestream/src/core/platforms/bilibili/biliSource.ts) · [注意力选择](https://github.com/luckui/dsh-livestream/blob/6c2f405b5520bea932808c224ba9ca6d65f41756/packages/dsh-livestream/src/core/attention/attention.ts) | 把收到的事件与要说的台词分开。先挑值得回的弹幕，再决定用什么口气。 |
| 表情标签会不会被念出来 | [表情分段](https://github.com/luckui/dsh-livestream/blob/6c2f405b5520bea932808c224ba9ca6d65f41756/packages/dsh-livestream/src/core/moodText.ts) · [朗读正文清理](https://github.com/luckui/dsh-livestream/blob/6c2f405b5520bea932808c224ba9ca6d65f41756/packages/dsh-livestream/src/core/speakable.ts) | 把合法的场景提示送舞台，剩余的自然语言交给合成器。微信一条短回复尽量一口气说完，直播才需要与动作对时。 |
| 字幕为什么跟得上声音 | [豆包音频与逐字时间](https://github.com/luckui/dsh-livestream/blob/6c2f405b5520bea932808c224ba9ca6d65f41756/packages/dsh-livestream/src/body/tts.ts) · [演出调度](https://github.com/luckui/dsh-livestream/blob/6c2f405b5520bea932808c224ba9ca6d65f41756/packages/dsh-livestream/src/body/show.ts) | 字幕读取合成结果的时间信息，以实际播放时钟驱动。预览和 OBS 同时打开时，现场只留一个出声端。 |
| 谁负责把画面送出去 | [OBS 对接](https://github.com/luckui/dsh-livestream/blob/6c2f405b5520bea932808c224ba9ca6d65f41756/packages/dsh-livestream/src/body/obs.ts) · [开播编排](https://github.com/luckui/dsh-livestream/blob/6c2f405b5520bea932808c224ba9ca6d65f41756/packages/dsh-livestream/src/body/broadcast.ts) | 将本地舞台、OBS 录制／推流和观众端播放分别观察。复用舞台思路时，可用一张自有静态立绘先完成彩排。 |

## 2. 如果立项，第一场要证明什么

建议第一版做「有人值守的大肥鱼聊天直播」。观众发一条普通弹幕，大肥鱼能接住当下话题，说一句符合人设的短话。主播可随时让她安静。首场以聊天为主，点播第三方视频、给观众发私信、跨场长期记忆及礼物触发的复杂表演另行评估。需要先明确首场账号、受众、素材权利、谁控场以及可接受的每场云调用费用。

| 模块 | 建议起步做法 | 可以复用的现有能力 |
|---|---|---|
| 事件接入 | 优先核对 B 站官方直播开放平台的项目类型、授权、可订阅事件、会话开启／心跳／关闭流程。将弹幕标准化为场次、房间、事件标识、时间、观众标识和正文。礼物等作为独立事件。 | 参考 Nexus 的 [CanonicalEvent](../../src/nexus/contracts/canonical_event.py)。直播会话按平台和房间隔离，以独立实例声明能力，避免误路由到私人微信。 |
| 接话决策 | 同一时间只让她说一句。待答队列有上限，过时弹幕可放弃，同一事件只消费一次。观众密集时合并同一话题。主持人的静音或下播指令优先。 | 复用角色设定、会话生成及[渠道能力模型](../../src/nexus/shared/domain/channel_capability.py)。公开直播仅使用允许公开的信息，私聊记忆、真实账号和内部提示与公开台词隔离。 |
| 合成与舞台 | 输入为已确认可公开的台词，输出含音频、时长及可选字幕时间。舞台以同一时钟调度音频、字幕和表情，OBS 捕获一个指定音源。 | 复用微信阶段验证过的 speaker、台词集和评测方法。直播若需字幕，为直播显式请求时间信息。虚拟麦克风、录制与聊天回执留在微信适配器中。 |
| 开播与控制 | 操作员分别拥有预览、开始推流、清队列／静音、结束直播。房间连接中断时暂停生成并重连，恢复后丢弃过期弹幕。OBS 恢复连接只恢复控制能力。 | 参考原项目的场景控制，OBS WebSocket 负责控制 OBS，公开播出结果另由观众端核实。[OBS 官方 WebSocket 项目](https://github.com/obsproject/obs-websocket) |

~~~mermaid
flowchart LR
    A[弹幕或本地回放] --> B[房间事件去重与排队]
    B --> C[选择要回应的弹幕]
    C --> D[生成公开台词]
    D --> E[语音合成与字幕时间]
    E --> F[本地舞台]
    F --> G[OBS 录制或推流]
    G --> H[观众端核听]
    I[人工控场] --> B
    I --> F
    I --> G
~~~

## 3. 分段验证与退出条件

| 阶段 | 怎么试 | 留下什么证据 |
|---|---|---|
| A · 本地彩排 | 用虚构弹幕分别回放冷场后第一条、多人同时提问、说到一半要求静音三种情况。先用自有静态图、单音轨和本地录制。再模拟 TTS 超时、重复事件和舞台刷新。 | 保存一段可回放录像和事件时间线。确认选中了哪条、字幕是否跟随、是否叠音、刷新是否重播、静音后队列是否仍会自动开口。 |
| B · 平台联调 | 取得项目相应权限后，使用官方支持的测试条件核对房间授权、长连、心跳、断线和清理。事件仍输出到本地舞台。若平台必须处于开播状态才能取得某些事件，在可用测试条件下单列验证。 | 记录实际可用事件、标识和时间字段，验证同一事件重放及重连后的顺序。分别证明平台接收、角色回复与本地录制成功。 |
| C · 有人值守的公开试播 | 产品决定首场范围后，播前检查声音、素材、账号与规则。操作员手动开播，用独立观众设备核听。遇到私人信息、重复播报、异常消费或失去控场时静音并停止推流。 | 单独记录从弹幕到首声、OBS 输出到观众听见的延迟，统计实际弹幕／接话数、过期丢弃、合成失败和云用量。保存脱敏复盘、异常及结束直播确认。 |

**开播前仍要查清的事项。** 当前只核实了公开文档与项目代码。未来负责人需核对当时 B 站的开发者和应用资格、房间方授权、可用事件、推流方式、内容及 AI 标识要求，分别记录账号能接收弹幕和账号能公开推流的证据。当前工程没有 B 站专用的渠道类型，立项时决定是否新增适配器与契约测试。单场成本按实际回复字数和合成次数估算，另计模型、设备与带宽。[B 站官方接入说明](https://open-live.bilibili.com/document/eba8e2e1-847d-e908-2e5c-7a1ec7d9266f) · [开放平台文档中心](https://open.bilibili.com/doc) · [火山引擎计费](https://docs.volcengine.com/docs/doubao-voice/billing-instructions?lang=zh)

**复用与追溯。** 作者代码采用 MIT，直接复制代码时保留版权和许可声明。仓库里的角色动画是 CC BY-NC-SA 4.0，未来商业或带货场景应另取适用授权或使用自有素材。云端公版音色通过自有账号按服务条款调用。后续每次实验建议记日期、上游提交、本地提交、实际 speaker、房间模式（回放／联调／公开）、录制或录像位置、观众端反馈。只将可共享的证据索引放入仓库，凭据和私人观众信息留在运行环境。[代码授权](https://github.com/luckui/dsh-livestream/blob/6c2f405b5520bea932808c224ba9ca6d65f41756/LICENSE) · [动画素材说明](https://github.com/luckui/dsh-livestream/blob/6c2f405b5520bea932808c224ba9ca6d65f41756/packages/dsh-livestream/assets/characters/dafeiyu/LICENSE.md) · [跨平台案例调研](大肥鱼跨平台语音案例调研.md)
