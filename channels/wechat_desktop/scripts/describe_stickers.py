"""给收藏表情生成语义标签（一次性，结果缓存成 JSON）。

模型要"挑一个表情"，前提是它知道每个表情长什么样。表情没有名字，
`kNonStoreEmoticonTable.caption` 实测全是空串，`kStoreEmoticonCaptionsTable`
只覆盖商店贴纸包（她的 10 个收藏一个都没命中），所以只能看一眼再起名。

产物是本机私有数据（从用户自己的收藏推导），写到 `.state/`，不进仓库。

用法（在 `channels/wechat_desktop` 下）::

    uv run python scripts/describe_stickers.py --out ../../.state/sticker_labels.json
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from pathlib import Path

import httpx

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.media_keys import KeyScope, MediaKeyStore
from nexus_channel_wechat.media_setup import running_client_identity
from nexus_channel_wechat.source import load_wechatauto
from nexus_channel_wechat.stickers import build_catalog

REPO = Path(__file__).resolve().parents[3]
_PROMPT = (
    "这是一个微信表情包。用 2 到 6 个汉字描述它表达的情绪或动作，"
    "例如「看戏」「无语」「举着问号」「鼓掌」。只输出这几个字，不要标点、不要解释。"
)
#: 这个模型是**推理型**：预算给小了会全部花在 thinking 里，``content`` 留空。
#: 实测 ``max_tokens=64`` 时 finish_reason=length、content=""，只剩 reasoning。
_MAX_TOKENS = 900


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


def describe(client: httpx.Client, api_key: str, model: str, png: bytes) -> str:
    encoded = base64.b64encode(png).decode("ascii")
    response = client.post(
        "/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json={
            "model": model,
            "temperature": 0.2,
            "max_tokens": _MAX_TOKENS,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": _PROMPT},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/png;base64,{encoded}"},
                        },
                    ],
                }
            ],
        },
    )
    response.raise_for_status()
    payload = response.json()
    text = payload["choices"][0]["message"]["content"]
    clean = "".join(ch for ch in str(text).strip() if ch.isprintable() and ch not in "，。！、,.!")
    return clean[:8]


def main() -> int:
    parser = argparse.ArgumentParser(description="为收藏表情生成语义标签")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--base-url", default="")
    parser.add_argument("--model", default="")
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
    version, session = running_client_identity()
    scope = KeyScope(config.self_wxid, config.channel_instance_id, version, session)
    store = MediaKeyStore(Path(config.media_key_file))
    store.load(scope)

    from nexus_channel_wechat.local_stickers import LocalStickerReader

    reader = LocalStickerReader(store, scope, identity=lambda: (version, session))
    catalog = build_catalog(
        db, lambda md5: reader.read_quoted(db, md5, chat_id="", create_time=0), {}
    )
    if not catalog:
        print("没有可读的收藏表情", file=sys.stderr)
        return 1

    labels: dict[str, str] = {}
    with httpx.Client(base_url=base_url.rstrip("/"), timeout=60.0) as client:
        for entry in catalog:
            frames = reader.read_quoted(db, entry.md5, chat_id="", create_time=0)
            try:
                # 动图用最后一帧：梗图的"表情"通常落在最后那一格。
                labels[entry.md5] = describe(client, api_key, model, frames[-1])
            except Exception as exc:
                print(f"{entry.md5[:8]} 失败：{type(exc).__name__}", file=sys.stderr)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(labels, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
    )
    print(f"wrote {len(labels)}/{len(catalog)} labels -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
