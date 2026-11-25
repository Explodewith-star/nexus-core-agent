"""单条验证「她自己收藏表情」这条路径（**人工盯着跑**）。

为什么必须单独跑：这条路径要右键消息、点「添加到表情」——都是在真账号上
的界面写操作。收藏虽然不发消息，但它是**永久性**改动（收藏夹只增不减），
所以默认关、单条、绝不重试，验证方式只有一个：**回读微信自己的收藏表**。

用法（在 `channels/wechat_desktop` 下，先关掉微信再重新只打开它）::

    # 只看当前收藏了什么（只读，不碰界面）
    uv run python scripts/probe_sticker_favorite.py --list

    # 收一张：给它所在会话的 chat_id（群里是 xxx@chatroom），以及那张表情的 md5
    # 前提：那张表情是**该会话最新一条消息**
    uv run python scripts/probe_sticker_favorite.py --chat wxid_xxx --md5 34bf3a4f...

    # 真要动界面时必须显式加 --yes（默认 dry，只打印"本会怎么做"）
    uv run python scripts/probe_sticker_favorite.py --chat wxid_xxx --md5 ... --yes

判据：命令结束时会再读一次收藏表。出现这个 md5 才算成功；没出现就是失败，
**不要重跑**——重跑等于再右键一次。
"""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.media_setup import running_client_identity
from nexus_channel_wechat.sender import UiaSender
from nexus_channel_wechat.source import load_wechatauto
from nexus_channel_wechat.stickers import favorite_md5s, load_labels

REPO = Path(__file__).resolve().parents[3]


def load_env() -> None:
    """读 ``.env``。

    **必须的**：``ChannelConfig.from_env()`` 只读环境变量，不读文件；没有这一步
    ``sticker_catalog_file`` 是空串，于是"有标签的 0 个"——2026-11-25 实测就报了
    这个假象，看起来像标签全丢了。
    """
    env_file = REPO / ".env"
    if not env_file.is_file():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


def _latest_sticker_md5(db: Any, chat_id: str) -> str:
    """该会话**最新一条消息**里那个表情的 md5（不是表情就返回空串）。

    用生产同一个解析器（``media._sticker_md5``）：正则与容错只有一份，
    否则"脚本认为能收、生产认为不能收"这种分叉又要靠猜。
    """
    from nexus_channel_wechat.media import _sticker_md5

    try:
        rows = db.get_messages(chat_id, limit=1) or []
    except Exception as exc:
        print(f"读最新消息失败：{type(exc).__name__}", file=sys.stderr)
        return ""
    if not rows:
        return ""
    row = rows[0]
    content = row.get("content") or ""
    if isinstance(content, bytes):
        content = content.decode("utf-8", errors="ignore")
    return _sticker_md5(str(content))


def main() -> int:
    parser = argparse.ArgumentParser(description="单条验证表情收藏（人工盯着跑）")
    parser.add_argument("--list", action="store_true", help="只列出当前收藏（只读）")
    parser.add_argument("--chat", default="", help="会话 chat_id（群里是 xxx@chatroom）")
    parser.add_argument(
        "--md5",
        default="",
        help="要收的表情 md5。**省略就自动取该会话最新一条消息里的 md5**（推荐）",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="真的动界面。不加它一律 dry：只打印判断过程，不点任何东西",
    )
    args = parser.parse_args()

    load_env()
    config = ChannelConfig.from_env()
    wechatauto = load_wechatauto(config.wechatauto_path)
    db = wechatauto.WeChatDB()
    favorites = favorite_md5s(db)
    labels = load_labels(config.sticker_catalog_file)
    print(
        f"当前收藏：{len(favorites)} 个，有标签的 {sum(1 for md5 in favorites if md5 in labels)} 个"
    )
    if args.list:
        for md5 in favorites:
            print(f"  {md5[:8]}  {labels.get(md5, '（无标签）')}")
        return 0

    if not args.chat:
        print("需要 --chat（或只用 --list）", file=sys.stderr)
        return 2
    md5 = args.md5.strip().lower()
    if not md5:
        # 不知道 md5 是常态（用户只看得到图）。从**该会话最新一条消息**的 XML 里读，
        # 与生产路径同一个解析器：读不到就说明最新一条不是表情——那本身就是
        # 这次验证要的结论（不会误收）。
        md5 = _latest_sticker_md5(db, args.chat)
        if not md5:
            print("该会话最新一条不是表情（或读不到 md5），没有可收藏的对象", file=sys.stderr)
            return 1
        print(f"从最新一条消息里读到 md5={md5}")
    if md5 in set(favorites):
        print(f"{md5[:8]} 已经在收藏里，不需要再收")
        return 0

    sender = UiaSender(
        replace(
            config,
            sticker_favorite_enabled=True,
            sticker_dry_run=not args.yes,
        )
    )
    version, session = running_client_identity()
    print(f"微信版本={version} 会话={session[:8]}… dry_run={not args.yes}")
    sender.start()
    try:
        result = sender.favorite_sticker(args.chat, md5)
    finally:
        sender.close()
    print(f"结果：ok={result.ok} detail={result.detail}")
    landed = md5 in set(favorite_md5s(db))
    print(f"回读：{'命中（收藏成功）' if landed else '未命中（= 没成功，不要重跑）'}")
    return 0 if landed else 1


if __name__ == "__main__":
    raise SystemExit(main())
