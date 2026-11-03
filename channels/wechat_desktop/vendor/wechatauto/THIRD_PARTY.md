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

### 本仓库安全修订（2026-11-01）

- `uia_driver.py`：删除“任意非搜索 Edit”聊天框兜底，改用可见的已知 AutomationId；
  清空/粘贴/回车前检查真实键盘焦点，按键不依赖 `Control.SendKeys` 内未验证的 SetFocus。
  Value / Legacy / TextPattern 回读不可用时失败关闭；普通文本归一化后严格匹配，
  保留引用发送的 contains 校验。剪贴板失败必须显式返回失败。
- `guia.py`：新增关键字参数 `uia_only`（默认 False 保留其他 vendor 调用方式）。
  本通道显式传 True，禁止快速坐标路径、OCR 兜底及内部发送重试；
  开启数据库核验但缺发送前水位时，不开始 UI 输入。未修改上游许可证或节奏参数。
- 回归用例直接从源码编译选定方法，使用 fake 控件/键盘/数据库回执，
  不导入 vendor 启动代码、不加载 Windows 驱动或操作真实微信。
- `media.py`：新增 `local_only`（默认False保留旧行为）。本通道图片接入显式True，
  只用显式／已缓存密钥，不访问进程配置或扫描内存；密钥校验只读本次图片，
  单文件解密前限制字节数，XOR反推只读取同图副本。仍禁止自动调用原图下载UI路径。

### 运行期第三方依赖

见 `channels/wechat_desktop/pyproject.toml`，来源为 `fishDev/requirements.txt`：
`pillow`、`numpy`、`pyperclip`、`pywin32`、`comtypes`、`uiautomation`，
以及已有的 `cryptography`、`psutil`、`zstandard`。

### 合规提醒

- Apache-2.0 要求保留版权声明与许可证副本：本目录已含 `LICENSE`；
- 该实现通过逆向与 UI 自动化操作微信客户端，**违反《微信软件许可及服务协议》**，
  存在封号风险。定位见主仓库 DR-006：仅用于自用与效果验证，
  不得作为对外商业产品的正式渠道，不得对外承诺可用性。

## imageio-ffmpeg / FFmpeg（2026-11-02）

- 通道正式依赖 `imageio-ffmpeg==0.6.0`，包与哈希见通道 `uv.lock`；
  包装器元数据及随包LICENSE为 **BSD-2-Clause**。
- 本机Windows wheel内实际二进制自报 `7.1-essentials_build-www.gyan.dev`；
  `-L`实测含 **GNU GPL version 3 or later**，构建含 `--enable-gpl`，
  不含 `--enable-nonfree`。**不得用包装器BSD许可代替二进制许可**。
- 二进制由独立进程通过管道调用，不把FFmpeg代码复制或链接进平台Python模块；
  此处不是对整个平台许可证兼容性的法律结论。若打包／再分发二进制，必须保留适用声明、
  许可证并满足对应源码等GPL分发义务；不同平台wheel需重新核对，部署前另做合规验收。
- 来源：[imageio-ffmpeg](https://github.com/imageio/imageio-ffmpeg)、
  [Gyan FFmpeg builds](https://www.gyan.dev/ffmpeg/builds/)、
  [FFmpeg法律说明](https://ffmpeg.org/legal.html)。
- 自研通道不调用vendor的wxgf首帧JPEG兜底；独立解码完成后才准入静态PNG，
  不影响vendor既有第三方许可证与上游行为。
