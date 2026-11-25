"""给收藏表情生成结构化标签（一次性/全量重跑，结果缓存成 JSON）。

日常不需要手动跑：通道启动时会自动给"没有标签的新表情"补标
（``sticker_labeling.label_missing_in_background``）。这个脚本是给
「全量重打」「修某几张」「换模型重打」用的。

用法（在 `channels/wechat_desktop` 下）::

    # 只补没标签的（与通道启动时同一条路径）
    uv run python scripts/describe_stickers.py --out ../../.state/sticker_labels.json

    # 全部重打（换模型/改 prompt 之后）
    uv run python scripts/describe_stickers.py --out ../../.state/sticker_labels.json --force

    # 只重打某几张（md5 前缀，逗号分隔）
    uv run python scripts/describe_stickers.py --out ../../.state/sticker_labels.json \
        --only 34bf3a4f

标签口径见《图片标签识别与发送V2.0升级》§6：一张表情描述成
「它能替代哪几句人话 + 场景 + 图上文字 + 情绪/VAD」，多帧拼图一起送进去。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

import httpx

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.media_keys import KeyScope, MediaKeyStore
from nexus_channel_wechat.media_setup import initialize_current_client, running_client_identity
from nexus_channel_wechat.source import load_wechatauto
from nexus_channel_wechat.sticker_labeling import (
    describe,
    load_labels,
    merge_labels,
    needs_label,
)
from nexus_channel_wechat.stickers import build_catalog

REPO = Path(__file__).resolve().parents[3]


def load_env() -> None:
    env_file = REPO / ".env"
    if not env_file.is_file():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


def _poster(client: httpx.Client):
    def post(body: dict[str, Any]) -> dict[str, Any]:
        response = client.post("/chat/completions", json=body)
        response.raise_for_status()
        payload = response.json()
        return payload if isinstance(payload, dict) else {}

    return post


def main() -> int:
    parser = argparse.ArgumentParser(description="为收藏表情生成结构化标签（V2.0）")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--base-url", default="")
    parser.add_argument("--model", default="")
    parser.add_argument(
        "--force",
        action="store_true",
        help="已有的标签也重打（换模型或改了 prompt 之后用）",
    )
    parser.add_argument(
        "--only",
        default="",
        help="只处理这些 md5 前缀（逗号分隔，例如 34bf3a4f,66047f74）",
    )
    args = parser.parse_args()

    load_env()
    config = ChannelConfig.from_env()
    api_key = os.environ.get("NEXUS_DEEPSEEK_API_KEY", "").strip()
    if not api_key:
        print("缺少 NEXUS_DEEPSEEK_API_KEY", file=sys.stderr)
        return 2
    base_url = args.base_url or os.environ.get(
        "NEXUS_DEEPSEEK_BASE_URL", "https://api.deepseek.com"
    )
    model = args.model or os.environ.get("NEXUS_LLM_MODEL", "deepseek-flash")

    wechatauto = load_wechatauto(config.wechatauto_path)
    db = wechatauto.WeChatDB()
    # **必须走和通道同一条密钥路径**：微信重启后客户端 session 变了，DPAPI 里那份
    # 旧 blob 已经解不开——只调 ``store.load()`` 会直接 `media_key_unprotect_failed`
    # （2026-11-25 实测）。通道启动时就是用 ``initialize_current_client`` 重新派生
    # 并落盘的，脚本照抄这一步才不会"加个收藏就打不了标"。
    if config.media_key_auto_refresh:
        scope, verified = initialize_current_client(
            account=config.self_wxid,
            instance=config.channel_instance_id,
            sample=config.media_key_sample_file,
            output=config.media_key_file,
        )
        print(f"媒体密钥已刷新（校验样本 {verified} 个）")
    else:
        version, session = running_client_identity()
        scope = KeyScope(config.self_wxid, config.channel_instance_id, version, session)
    store = MediaKeyStore(Path(config.media_key_file))
    store.load(scope)

    from nexus_channel_wechat.local_stickers import LocalStickerReader

    reader = LocalStickerReader(store, scope)
    existing = load_labels(args.out)
    catalog = build_catalog(
        db, lambda md5: reader.read_quoted(db, md5, chat_id="", create_time=0), {}
    )
    if not catalog:
        print("没有可读的收藏表情", file=sys.stderr)
        return 1

    wanted = [item.strip().lower() for item in args.only.split(",") if item.strip()]
    targets = [
        entry
        for entry in catalog
        if (
            (args.force or needs_label(existing.get(entry.md5)))
            and (not wanted or any(entry.md5.startswith(prefix) for prefix in wanted))
        )
    ]
    if not targets:
        print(f"没有需要打标的（目录 {len(catalog)} 条，文件里已有 {len(existing)} 条）")
        return 0

    labelled: dict[str, Any] = {}
    with httpx.Client(
        base_url=base_url.rstrip("/"),
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=60.0,
    ) as client:
        post = _poster(client)
        for entry in targets:
            try:
                frames = tuple(reader.read_quoted(db, entry.md5, chat_id="", create_time=0))
            except Exception as exc:
                print(f"{entry.md5[:8]} 读不出来：{type(exc).__name__}", file=sys.stderr)
                continue
            label = describe(post, model=model, frames=frames, animated=len(frames) > 1)
            if label is None:
                print(f"{entry.md5[:8]} 打标失败（已重试）", file=sys.stderr)
                continue
            labelled[entry.md5] = label
            print(f"{entry.md5[:8]} -> {'／'.join(label['substitutes'])}")

    total = merge_labels(args.out, labelled)
    print(f"wrote {len(labelled)} new labels, file now has {total} -> {args.out}")
    return 0 if labelled else 1


if __name__ == "__main__":
    raise SystemExit(main())
