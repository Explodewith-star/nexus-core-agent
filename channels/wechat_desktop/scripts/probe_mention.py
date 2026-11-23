"""真 @ 探针（**由人盯着跑**，不接生产链路）。

分三段，按侵入度从低到高：

```powershell
# 1) 只读库：这个群里谁在、他显示成什么名字（不碰界面）
uv run python scripts/probe_mention.py members --chat 西安桌游

# 2) 查一个 wxid 在该群里叫什么（--wxid 可给别名，脚本会顺带打印全部成员）
uv run python scripts/probe_mention.py lookup --chat 西安桌游 --wxid wxid_vjxd2y9fhbd422

# 3) 真的输入 @ 并读成员弹层（**只到"能不能定位到人"就停，不点、不发**）
uv run python scripts/probe_mention.py popup --chat 西安桌游 --name 孬蛋 --yes
```

第 3 段会切到目标会话并在输入框里打一个 ``@``——**微信必须开着、由人盯着**。
它**不点成员、不输正文、不按发送**：任何点击都要留给 ``UiaSender`` 在生产链路里做，
而那条路径已经带"回读 atuserlist 才算成功"的验证。

纪律（与文档一致，脚本自己守）：

* 一次只查一个群、一个名字；
* ``popup`` 必须显式带 ``--yes``；
* 失败**不重试**；
* 结束时把输入框里的 ``@`` 清掉（按 Ctrl+A/Delete 属于发给当前窗口的按键，
  所以这里改为**不做任何清理**——一个孤零零的 ``@`` 留在输入框里，人来删最安全）。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from nexus_channel_wechat.config import ChannelConfig

#: 仓库根相对通道包的深度：``channels/wechat_desktop/scripts``
_REPO_ROOT = Path(__file__).resolve().parents[3]


def _load_env() -> None:
    from nexus_channel_wechat.__main__ import _load_env_file

    path = _load_env_file()
    print(f"配置文件：{path or '（未找到 .env）'}")


def _db(config: ChannelConfig):
    from nexus_channel_wechat.source import load_wechatauto

    return load_wechatauto(config.wechatauto_path).WeChatDB()


def _chat_id(db, chat: str) -> str:
    """会话名 → chat_id；已经是 ``xxx@chatroom`` 就原样返回。"""
    if chat.endswith("@chatroom"):
        return chat
    chat_id = ""
    getter = getattr(db, "get_group_id_by_name", None)
    if callable(getter):
        try:
            chat_id = str(getter(chat) or "")
        except Exception:
            chat_id = ""
    if not chat_id:
        for session in db.get_sessions(limit=200) or ():
            if isinstance(session, dict) and str(session.get("nick_name") or "") == chat:
                chat_id = str(session.get("username") or "")
                break
    if not chat_id:
        raise SystemExit(f"找不到会话「{chat}」；可以先跑 members --chat <chat_id>")
    return chat_id


def _members(db, chat_id: str) -> list[dict]:
    rows = db.get_group_members(chat_id) or []
    return [row for row in rows if isinstance(row, dict)]


def cmd_members(args: argparse.Namespace) -> int:
    config = ChannelConfig.from_env()
    db = _db(config)
    chat_id = _chat_id(db, args.chat)
    rows = _members(db, chat_id)
    print(f"{chat_id} 成员 {len(rows)} 人")
    for row in rows:
        wxid = str(row.get("username") or "")
        # 与 members.GroupMembers 同一口径：备注优先，其次昵称（群里显示的就是它）
        display = str(row.get("remark") or "").strip() or str(row.get("nick_name") or "").strip()
        print(f"  {wxid:32} {display}")
    return 0


def cmd_lookup(args: argparse.Namespace) -> int:
    config = ChannelConfig.from_env()
    db = _db(config)
    chat_id = _chat_id(db, args.chat)
    from nexus_channel_wechat.members import GroupMembers

    name = GroupMembers(db).display_name(chat_id, args.wxid)
    if not name:
        print(f"「{args.wxid}」不在 {chat_id} 的成员表里（@ 不到，发送会退回普通文本）")
        return 1
    print(f"「{args.wxid}」在这个群里显示为：{name}（真 @ 会用这个名字去弹层里选人）")
    return 0


def cmd_popup(args: argparse.Namespace) -> int:
    if not args.yes:
        raise SystemExit("popup 会切到目标会话并在输入框里打字，必须显式加 --yes")
    config = ChannelConfig.from_env()
    from nexus_channel_wechat.source import load_wechatauto

    wechatauto = load_wechatauto(config.wechatauto_path)
    db = _db(config)
    chat_id = _chat_id(db, args.chat)
    from nexus_channel_wechat.members import GroupMembers

    name = GroupMembers(db).display_name(chat_id, args.wxid) if args.wxid else args.name
    if not name:
        raise SystemExit("没拿到要 @ 的显示名（用 --wxid 或 --name 指定）")

    gui = wechatauto.WeChatGUI()
    gui._cached_db = db
    if not gui.ensure_visible():
        raise SystemExit("微信窗口不可见（锁屏 / 掉线）")

    print(f"目标会话 {chat_id}，要 @ 的名字：{name}")
    print("这一步会：切到会话 → 在输入框打一个 '@' → OCR 成员弹层 → 只报告结果。")
    print("不会点击任何成员、不会输入正文、不会发送。输入框里最后会留一个 '@'，请你手动删掉。")

    ok_open = gui.open_chat(args.chat if not args.chat.endswith("@chatroom") else chat_id)
    if not ok_open:
        raise SystemExit("打不开目标会话")
    if not gui.focus_input():
        raise SystemExit("输入框不可用")
    gui._input.type_unicode("@")

    import time

    time.sleep(1.2)
    box = gui.get_input_box()
    popup = (
        gui.right_pane_left,
        max(80, (box[1] if box else int(gui.render_h * 0.49)) - 500),
        gui.render_w,
        (box[1] if box else int(gui.render_h * 0.77)),
    )
    items = gui.ocr(popup)
    hits = [item for item in items if name and (name in item[0] or item[0].startswith(name))]
    print(f"弹层里 OCR 到 {len(items)} 行，命中 {len(hits)} 行：")
    for text, x, y, w, h in items[:20]:
        mark = "<= 命中" if (text, x, y, w, h) in hits else ""
        print(f"  {text}  @({x},{y},{w},{h}) {mark}")
    if not hits:
        print("没命中：名字对不上（群里显示的可能不是备注/昵称），或 OCR 没识别出来。")
        return 1
    print("命中：生产链路会用这个名字点击 → 输正文 → 发送，然后回读 atuserlist 验证。")
    return 0


def main(argv: list[str]) -> int:
    _load_env()
    parser = argparse.ArgumentParser(description="真 @ 探针（由人盯着跑）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    members = sub.add_parser("members", help="只读库：列出某个群的成员与显示名")
    members.add_argument("--chat", required=True)
    members.set_defaults(func=cmd_members)

    lookup = sub.add_parser("lookup", help="只读库：查某人在这个群里显示成什么")
    lookup.add_argument("--chat", required=True)
    lookup.add_argument("--wxid", required=True)
    lookup.set_defaults(func=cmd_lookup)

    popup = sub.add_parser("popup", help="在输入框打 @ 并读成员弹层（不点、不发）")
    popup.add_argument("--chat", required=True)
    popup.add_argument("--wxid", default="")
    popup.add_argument("--name", default="")
    popup.add_argument("--yes", action="store_true")
    popup.set_defaults(func=cmd_popup)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
