# 第三方代码说明

## wechatauto

| 项 | 内容 |
|---|---|
| 上游 | [wechatauto-replica](https://github.com/fanyuantaier/wechatauto-replica) `1.2.7.0` |
| 许可 | Apache-2.0（全文见同目录 `LICENSE`） |
| 本副本版本 | `1.2.7.0+fishbot`（见 `__init__.py`） |
| 引入日期 | 2026-10-30 |
| 源码来源 | fishDev 项目的 `fishbot/vendor/wechatauto`（其自述为上游的裁剪版） |

### 为什么复制进本仓库而不是引用外部目录

此前通过 `NEXUS_CHANNEL_WECHATAUTO_PATH` 指向 fishDev 的工作目录，属于**活耦合**：

- fishDev 改动 vendor，本仓库静默受影响；
- fishDev 移动或删除目录，本通道直接启动失败；
- 两边共享同一份代码，没有版本边界。

复制进仓库后，**本副本由本仓库维护**，与 fishDev 不再有运行时依赖。
需要升级时手工对比上游并记录差异。

### 相对上游的裁剪与定制（继承自 fishDev，非本仓库改动）

`__init__.py` 中已声明，此处转录以便追溯：

- **移除** `guia`：依赖 `winsdk`，Python 3.14 无 wheel；
- **移除** `moment` / `moment_observer`：朋友圈抓取，依赖 cv2 / pyautogui；
- **移除** `accessibility`：顶层 import numpy，本方案用不到；
- **fishbot 增量**（以 `+fishbot` 标记）：`db._msg_row_to_dict` 额外返回 `source`（群 @ 名单）；
  `uia_driver.quote_message` / `guia.quote_msg_uia` 支持 UIA 引用回复。

> 注意：`guia.py` 仍在目录内且被 `__init__.py` 导入。上游的"移除 guia"指的是
> 移除其 OCR 依赖（`winsdk`），不是删除该模块——`WeChatGUI` 是发送主路径，不可删。

### 运行期第三方依赖

见 `channels/wechat_desktop/pyproject.toml`，来源为 `fishDev/requirements.txt`：
`pillow`、`numpy`、`pyperclip`、`pywin32`、`comtypes`、`uiautomation`，
以及已有的 `cryptography`、`psutil`、`zstandard`。

### 合规提醒

- Apache-2.0 要求保留版权声明与许可证副本：本目录已含 `LICENSE`；
- 该实现通过逆向与 UI 自动化操作微信客户端，**违反《微信软件许可及服务协议》**，
  存在封号风险。定位见主仓库 DR-006：仅用于自用与效果验证，
  不得作为对外商业产品的正式渠道，不得对外承诺可用性。
