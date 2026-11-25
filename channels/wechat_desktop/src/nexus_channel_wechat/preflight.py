"""启动前自检（DR-006 第 4 条：版本自检，失败即拒启）。

个人微信桌面通道依赖三件容易失效的东西：客户端版本、进程内存里的密钥、
UIA 锚点。任何一件失效，症状都是"发送静默失败"或"发到别人的会话里"，
因此**必须在动界面前先证明它们可用**。

这个模块只做只读检查，不发送任何消息。用途有两个：

* 命令行诊断：``python -m nexus_channel_wechat.preflight``；
* 启动前门禁：``__main__`` 在 ``SEND_BACKEND=uia`` 时先跑一遍，有阻断项就拒启。

设计要点：
* 每项独立，一项失败不影响其余检查（否则第一项挂了就看不到全局）；
* 区分**阻断**（blocker，不能发送）与**告警**（warning，能发送但要注意）；
* 不静默降级：读不到就是读不到，不返回"大概可用"。
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from typing import Any

from nexus_channel_wechat.source import resolve_vendor_path

BLOCKER = "blocker"
WARNING = "warning"
INFO = "info"


@dataclass(frozen=True)
class CheckResult:
    name: str
    ok: bool
    level: str = INFO
    detail: str = ""

    @property
    def blocks_sending(self) -> bool:
        return not self.ok and self.level == BLOCKER


@dataclass(frozen=True)
class PreflightReport:
    results: tuple[CheckResult, ...] = ()
    facts: dict[str, Any] = field(default_factory=dict)

    @property
    def blockers(self) -> tuple[CheckResult, ...]:
        return tuple(item for item in self.results if item.blocks_sending)

    @property
    def ok(self) -> bool:
        return not self.blockers

    def render(self) -> str:
        marks = {True: "OK  ", False: "FAIL"}
        lines = []
        for item in self.results:
            tag = marks[item.ok]
            level = "" if item.level == INFO else f"[{item.level}] "
            lines.append(f"{tag} {level}{item.name}: {item.detail}")
        if self.facts:
            lines.append("")
            lines.append("采集到的事实：")
            for key, value in self.facts.items():
                lines.append(f"  {key} = {value}")
        lines.append("")
        lines.append(
            "结论：可发送" if self.ok else f"结论：存在 {len(self.blockers)} 个阻断项，不能发送"
        )
        return "\n".join(lines)


def _vendor_import(vendor_path: str) -> tuple[Any | None, CheckResult]:
    path = resolve_vendor_path(vendor_path)
    if not (path / "wechatauto").is_dir():
        return None, CheckResult("vendor 路径", False, BLOCKER, f"目录下没有 wechatauto 包：{path}")
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))
    try:
        import wechatauto
    except Exception as exc:
        return None, CheckResult("导入 wechatauto", False, BLOCKER, f"{type(exc).__name__}: {exc}")
    version = getattr(wechatauto, "__version__", "unknown")
    source = "配置指定" if vendor_path else "包内副本"
    return wechatauto, CheckResult(
        "导入 wechatauto", True, INFO, f"版本 {version}（{source}：{path}）"
    )


def _check_db_dir(wx: Any) -> tuple[str, CheckResult]:
    try:
        found = wx.auto_detect_db_dir()
    except Exception as exc:
        return "", CheckResult("定位微信数据目录", False, BLOCKER, f"{type(exc).__name__}: {exc}")
    if not found:
        return "", CheckResult(
            "定位微信数据目录",
            False,
            BLOCKER,
            "未找到。确认微信 4.x 已登录，或手工指定数据目录",
        )
    return str(found), CheckResult("定位微信数据目录", True, INFO, str(found))


def _check_db(wx: Any) -> tuple[Any | None, list[CheckResult]]:
    """连库 + 读自身信息。密钥在进程内存里，微信未登录或版本不匹配都会失败。"""
    results: list[CheckResult] = []
    try:
        db = wx.WeChatDB()
    except Exception as exc:
        return None, [
            CheckResult(
                "连接微信数据库", False, BLOCKER, f"密钥提取失败（{type(exc).__name__}: {exc}）"
            )
        ]
    results.append(
        CheckResult("连接微信数据库", True, INFO, f"account={getattr(db, 'account', '?')}")
    )

    try:
        info = db.get_self_info() or {}
        username = str(info.get("username") or getattr(db, "wxid", "") or "")
        nick = str(info.get("nick_name") or "")
    except Exception as exc:
        results.append(CheckResult("读取自身账号", False, BLOCKER, f"{type(exc).__name__}: {exc}"))
        return db, results

    if username:
        results.append(
            CheckResult("读取自身账号", True, INFO, f"wxid={username} nick={nick or '(空)'}")
        )
        results.append(_check_nickname(nick))
    else:
        results.append(
            CheckResult("读取自身账号", False, BLOCKER, "拿不到 wxid，无法识别 @ 与自身消息")
        )
    return db, results


def _check_nickname(nick: str) -> CheckResult:
    """人设里自称的名字必须和真实昵称对得上。

    昵称是**账号事实**（在微信客户端里设的），人设得绕着它写。对不上的症状是
    群里有人叫他名字、它却应另一个名字——不报错、不影响发送，只是当场穿帮。

    只 WARN：改名要走微信客户端，不该因此拒绝启动。
    """
    expected = _expected_display_name()
    if not expected or not nick:
        return CheckResult("昵称与人设一致", True, INFO, "未配置期望昵称，跳过")
    if nick == expected:
        return CheckResult("昵称与人设一致", True, INFO, nick)
    return CheckResult(
        "昵称与人设一致",
        False,
        WARNING,
        f"配置期望「{expected}」，实际「{nick}」——人设里的自称会对不上",
    )


def _expected_display_name() -> str:
    """读 ``NEXUS_AGENT_DISPLAY_NAME``。

    通道不读平台的 ``Settings``（它是独立进程、独立依赖），这里只按同名
    环境变量取值；取不到就不检查，而不是自己编一个默认值去比对。
    """
    for key in ("NEXUS_AGENT_DISPLAY_NAME",):
        value = os.environ.get(key, "").strip()
        if value:
            return value
    env_file = os.environ.get("NEXUS_ENV_FILE", ".env")
    try:
        with open(env_file, encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("NEXUS_AGENT_DISPLAY_NAME="):
                    return line.split("=", 1)[1].strip()
    except OSError:
        return ""
    return ""


def _check_read(db: Any) -> CheckResult:
    """验证采集通路：能列会话 + 能读消息。

    用与 ``source.WechatDbSource`` 相同的接口（``get_sessions`` /
    ``get_messages``）——"连上了库"和"能取到消息"是两回事。
    """
    try:
        sessions = list(db.get_sessions(limit=5) or [])
    except Exception as exc:
        return CheckResult("读取会话列表", False, BLOCKER, f"{type(exc).__name__}: {exc}")
    if not sessions:
        return CheckResult("读取会话列表", True, WARNING, "会话列表为空（刚登录或数据未就绪）")

    chat_id = str((sessions[0] or {}).get("username") or "")
    if not chat_id:
        return CheckResult("读取会话列表", False, BLOCKER, "会话条目缺少 username 字段")
    try:
        messages = list(db.get_messages(chat_id, limit=3) or [])
    except Exception as exc:
        return CheckResult("读取消息", False, BLOCKER, f"{type(exc).__name__}: {exc}")
    return CheckResult(
        "读取会话与消息",
        True,
        INFO,
        f"{len(sessions)} 个会话；首会话 {chat_id} 取到 {len(messages)} 条",
    )


def _check_window(wx: Any) -> CheckResult:
    try:
        gui = wx.WeChatGUI()
    except Exception as exc:
        return CheckResult(
            "微信主窗口", False, BLOCKER, f"找不到窗口（{type(exc).__name__}: {exc}）"
        )
    try:
        alive = bool(gui.is_alive())
    except Exception:
        alive = True
    return CheckResult(
        "微信主窗口", alive, INFO if alive else BLOCKER, "已找到" if alive else "不可用"
    )


def _check_uia(wx: Any) -> CheckResult:
    """UIA 可用则发送不易受窗口尺寸影响；不可用会回退到坐标模拟。"""
    try:
        gui = wx.WeChatGUI()
        uia = gui._get_uia()
    except Exception as exc:
        return CheckResult(
            "UIA 引擎",
            False,
            WARNING,
            f"不可用（{type(exc).__name__}: {exc}），将回退坐标模拟",
        )
    if uia is None:
        return CheckResult(
            "UIA 引擎", False, WARNING, "不可用，将回退坐标模拟（窗口尺寸/DPI 变化会漂移）"
        )
    try:
        current = uia.current_chat()
    except Exception as exc:
        return CheckResult("UIA 引擎", False, WARNING, f"可用但读不到当前会话：{exc}")
    return CheckResult("UIA 引擎", True, INFO, f"可用，当前会话={current or '(无)'}")


def _check_ocr(wx: Any) -> CheckResult:
    """OCR 能不能用决定了两件事：真 @ 人、表情面板定位。

    **必须是 WARNING 而不是 BLOCKER**：缺 winsdk 时通道照常收发，只是
    @ 会退化成纯文本（"少一个 @，话能说出去"）。2026-11-25 的教训是
    这条依赖既不在 pyproject、也不在 preflight 里，于是它只在真去 @ 的时候
    才炸，而炸的代价是**整条已生成的回复被 ACK 掉**。
    """
    screen_ocr = getattr(wx, "ScreenOCR", None)
    if screen_ocr is None:
        return CheckResult("OCR（真 @ / 表情面板）", False, WARNING, "vendor 未导出 ScreenOCR")
    try:
        usable = bool(screen_ocr.usable())
    except Exception as exc:
        return CheckResult("OCR", False, WARNING, f"{type(exc).__name__}: {exc}")
    if usable:
        return CheckResult("OCR（真 @ / 表情面板）", True, INFO, "可用")
    return CheckResult(
        "OCR（真 @ / 表情面板）",
        False,
        WARNING,
        "不可用（winsdk 未安装或 ENABLE_OCR=False），@ 会退化成纯文本",
    )


def run_preflight(vendor_path: str) -> PreflightReport:
    results: list[CheckResult] = []
    facts: dict[str, Any] = {}

    wx, import_result = _vendor_import(vendor_path)
    results.append(import_result)
    if wx is None:
        return PreflightReport(results=tuple(results), facts=facts)

    results.append(_check_ocr(wx))

    db_dir, dir_result = _check_db_dir(wx)
    results.append(dir_result)
    if db_dir:
        facts["db_dir"] = db_dir

    db, db_results = _check_db(wx)
    results.extend(db_results)
    if db is not None:
        results.append(_check_read(db))
        facts["account"] = getattr(db, "account", "")
        facts["wxid"] = getattr(db, "wxid", "")

    window = _check_window(wx)
    results.append(window)
    if window.ok:
        # 只有在窗口存在时 UIA 探测才有意义，否则会二次失败掩盖原因
        results.append(_check_uia(wx))

    return PreflightReport(results=tuple(results), facts=facts)


def main() -> int:
    from nexus_channel_wechat.config import ChannelConfig

    config = ChannelConfig.from_env()
    report = run_preflight(config.wechatauto_path)
    print(report.render())
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
