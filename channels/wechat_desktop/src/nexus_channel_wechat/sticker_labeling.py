"""给收藏表情生成**结构化标签**（V2.0）。

旧实现（2026-11 之前）只让视觉模型输出「2 到 6 个汉字的情绪词」，于是：

* 图上的字被明令丢弃——而「你骂我也没用 因为我是吃白饭的蓝色大肥鱼」这张，
  全部信息都在字里；
* 动图只取最后一帧——表情往往在整段动作里，末帧常常只是"收势"那一格；
* 4 个字的形容词在 7 张目录里能用，在 30 张里毫无区分度（"无语"可能命中一堆）。

现在按「**这张图能替代哪几句人话**」打标（AAAI 2019 的贴纸推荐做法），
并把多帧拼成一张 3 宫格一起送进去。参数与校验规则见
《图片标签识别与发送V2.0升级》§6。

**这个模块同时被两处使用**：``scripts/describe_stickers.py``（人工全量重跑）
与通道启动时的增量补标。实现只有一份，避免"脚本能打的标签和线上不一样"。
"""

from __future__ import annotations

import base64
import io
import json
import logging
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger("nexus.channel.wechat.stickers")

#: 单句替代语上限：表情替代的是**短句**（AAAI 那篇只用 ≤5 词的消息对）。
SUBSTITUTE_MAX_CHARS = 10
SUBSTITUTE_MIN_COUNT = 3
SUBSTITUTE_MAX_COUNT = 5
SCENE_MAX_CHARS = 30
TAG_MAX_CHARS = 6

#: 拼图里每一格的最大高度（宽高等比缩放）。
_TILE_HEIGHT = 320
#: 推理型模型的 token 预算。实测 900 时它会全部花在 thinking 里、content 留空，
#: 于是"打标失败"看起来像 prompt 问题——所以给足，并且失败时把
#: ``finish_reason`` 与原文前 160 字一起打出来。
_MAX_TOKENS = 1800
#: 失败记忆：同一个 md5 在 24 小时内只重试一次。
#: 没有它的话，一张读不出文字的图会在**每次启动**都白花两次视觉调用。
_FAILURE_FILE = "sticker_label_failures.json"
_FAILURE_TTL_HOURS = 24

_PROMPT = (
    "这是一个微信表情包{extra}。只输出**一个 JSON 对象**，不要解释、不要 markdown 代码块。\n"
    "{{\n"
    '  "substitutes": ["…", "…", "…"],\n'
    '  "emotion": ["…"],\n'
    '  "vad": {{"valence": 0.0, "arousal": 0.0, "dominance": 0.0}},\n'
    '  "action": ["…"],\n'
    '  "subject": ["…"],\n'
    '  "scene": "…",\n'
    '  "on_image_text": "…"\n'
    "}}\n"
    "字段要求：\n"
    "- substitutes：3~5 句，每句 2~10 个字。写的是**这张图能替代的那几句人话**"
    "（例：你骂我也没用 / 反正我摆烂 / 行行行我认输 / 就这？）。"
    "必须是口语短句，**绝对不许描述画面**（不许写「一个蓝发女孩」「图中是…」）。\n"
    "- emotion：1~4 个情绪词，每个不超过 6 个字。\n"
    "- vad：效价/唤醒/支配，各取 -1 到 1 的小数。\n"
    "- action：0~3 个动作词（摊手、竖大拇指）。\n"
    "- subject：0~3 个主体词（猫、蓝毛、表情脸、梗图、文字梗）。\n"
    "- scene：不超过 30 字，写「什么时候会用这张」。\n"
    "- on_image_text：图上**实际写的字**，逐字照抄，没有就填空字符串；"
    "看不清就填空字符串，**绝对不要编**。"
)


def collage(frames: Sequence[bytes]) -> bytes:
    """把多帧横向拼成一张图。

    为什么拼而不是发多张：请求形状与旧实现完全一致（一个 ``image_url``），
    换模型/换供应商时不用赌它支不支持多图。
    """
    from PIL import Image

    if not frames:
        raise ValueError("no frames")
    if len(frames) == 1:
        return frames[0]

    tiles: list[Any] = []
    for frame in frames:
        with Image.open(io.BytesIO(frame)) as image:
            converted = image.convert("RGB")
            ratio = _TILE_HEIGHT / max(1, converted.height)
            tiles.append(converted.resize((max(1, int(converted.width * ratio)), _TILE_HEIGHT)))
    separator = 4
    width = sum(tile.width for tile in tiles) + separator * (len(tiles) - 1)
    sheet = Image.new("RGB", (width, _TILE_HEIGHT), (255, 255, 255))
    offset = 0
    for tile in tiles:
        sheet.paste(tile, (offset, 0))
        offset += tile.width + separator
    buffer = io.BytesIO()
    sheet.save(buffer, format="PNG")
    return buffer.getvalue()


def _check(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """轻量校验：形状不对就返回 ``None``（调用方重试一次再放弃）。

    平台侧还有一次**严格**校验（``domain.sticker_shelf.parse_label``）；
    这里先拦，是为了不把一个明显不合格的标签写进文件。
    """
    substitutes = payload.get("substitutes")
    if not isinstance(substitutes, list):
        return None
    clean = [str(item).strip() for item in substitutes if str(item).strip()]
    if not SUBSTITUTE_MIN_COUNT <= len(clean) <= SUBSTITUTE_MAX_COUNT:
        return None
    if any(len(item) > SUBSTITUTE_MAX_CHARS for item in clean):
        return None
    if any(item.startswith(("一个", "一位", "一只", "图中", "画面")) for item in clean):
        return None
    scene = str(payload.get("scene") or "").strip()
    if not scene:
        return None
    payload = dict(payload)
    payload["substitutes"] = clean
    payload["scene"] = scene[:SCENE_MAX_CHARS]
    payload["on_image_text"] = str(payload.get("on_image_text") or "").strip()[:80]
    for key in ("emotion", "action", "subject"):
        raw = payload.get(key)
        items = [str(item).strip() for item in raw] if isinstance(raw, list) else []
        payload[key] = [item for item in items if item and len(item) <= TAG_MAX_CHARS]
    return payload


def describe(
    post: Callable[[dict[str, Any]], dict[str, Any]],
    *,
    model: str,
    frames: Sequence[bytes],
    animated: bool,
    attempts: int = 2,
) -> dict[str, Any] | None:
    """调一次（最多 ``attempts`` 次）视觉模型，返回校验过的标签。

    ``post`` 是"发一个 chat/completions 请求体、返回响应体"的可调用对象：
    把它做成参数，是为了让测试不必碰网络，也让脚本与通道共用同一实现。
    """
    encoded = base64.b64encode(collage(frames)).decode("ascii")
    extra = "，下面是它在动画里的几帧（从左到右）" if animated and len(frames) > 1 else ""
    body = {
        "model": model,
        "temperature": 0.2,
        "max_tokens": _MAX_TOKENS,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": _PROMPT.format(extra=extra)},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{encoded}"},
                    },
                ],
            }
        ],
    }
    for attempt in range(1, attempts + 1):
        try:
            response = post(body)
            text = response["choices"][0]["message"]["content"]
        except Exception as exc:  # 网络/格式都可能失败，重试一次就够
            LOGGER.warning("sticker.label_call_failed attempt=%d error=%s", attempt, exc)
            continue
        payload = _parse_json(str(text))
        if payload is None:
            # **必须带样本**：只写"unparsable"等于把人送去猜。
            # 2026-11-25 首次上线时 6 次失败全靠这条日志才看出是
            # "content 为空（预算被 thinking 吃光）"而不是 prompt 写错。
            LOGGER.warning(
                "sticker.label_unparsable attempt=%d finish=%s chars=%d sample=%r",
                attempt,
                response["choices"][0].get("finish_reason", ""),
                len(str(text)),
                str(text)[:160],
            )
            continue
        checked = _check(payload)
        if checked is None:
            LOGGER.warning("sticker.label_rejected attempt=%d", attempt)
            continue
        return checked
    return None


def _parse_json(text: str) -> dict[str, Any] | None:
    body = text.strip()
    start = body.find("{")
    end = body.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        payload = json.loads(body[start : end + 1])
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def load_labels(path: str | Path) -> dict[str, Any]:
    """读标签文件（V1 的字符串条目会保留原样，由读取方各自兼容）。"""
    file = Path(path)
    if not file.is_file():
        return {}
    try:
        payload = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        LOGGER.warning("sticker.labels_invalid path=%s", file)
        return {}
    return payload if isinstance(payload, dict) else {}


def needs_label(value: Any) -> bool:
    """这条标签还值不值得重打。

    **V1 的字符串标签一律算"需要"**：4 个字的情绪词撑不起检索（没有
    ``substitutes`` 就没有可嵌入的"能替代哪几句人话"，也没有 ``scene`` 能做
    去冗余）。2026-11-25 首次上线时，最常用的那 7 张全是 V1，
    于是它们进不了 ``agent_stickers``、检索永远看不到她们——"装了 V2 但没生效"
    的典型形状。
    """
    if isinstance(value, Mapping):
        return not value.get("substitutes")
    return True


def _failures_path(path: str | Path) -> Path:
    return Path(path).parent / _FAILURE_FILE


def load_failures(path: str | Path) -> dict[str, str]:
    try:
        payload = json.loads(_failures_path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _recently_failed(path: str | Path, md5: str, *, now: float | None = None) -> bool:
    stamp = load_failures(path).get(md5)
    if not stamp:
        return False
    import time

    try:
        moment = float(stamp)
    except (TypeError, ValueError):
        return False
    return (now if now is not None else time.time()) - moment < _FAILURE_TTL_HOURS * 3600


def _remember_failure(path: str | Path, md5: str) -> None:
    import time

    failures = load_failures(path)
    failures[md5] = str(time.time())
    try:
        _failures_path(path).write_text(
            json.dumps(failures, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )
    except OSError:
        LOGGER.warning("sticker.failure_memory_write_failed md5=%s", md5[:8])


def merge_labels(path: str | Path, new_labels: Mapping[str, Any]) -> int:
    """把新标签并进文件（只覆盖本次真正打出来的那些），返回文件里现在的总条数。"""
    file = Path(path)
    current = load_labels(file)
    current.update({key: value for key, value in new_labels.items() if value})
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(
        json.dumps(current, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
    )
    return len(current)


def label_missing_in_background(
    *,
    path: str,
    missing: Sequence[str],
    read_frames: Callable[[str], tuple[bytes, ...]],
    post: Callable[[dict[str, Any]], dict[str, Any]],
    model: str,
    on_done: Callable[[], None] | None = None,
) -> threading.Thread:
    """通道启动时用：后台给"没有标签的新表情"补标。

    放后台是刻意的：打标要调视觉模型（几秒一张），放启动路径上会让通道
    迟迟不就绪，而这段时间里入站消息会排队——补标是增强项，不能挡主链路。
    失败只记 WARNING，下次启动再试。

    ``on_done`` 在**有新标签写进文件之后**调用：收藏刷新靠它重建可发目录，
    否则新图永远停在"能定位、但检索看不到"的状态，直到下次重启。
    """

    def _run() -> None:
        done: dict[str, Any] = {}
        for md5 in missing:
            if _recently_failed(path, md5):
                LOGGER.info("sticker.autolabel_skip_recent_failure md5=%s", md5[:8])
                continue
            try:
                frames = tuple(read_frames(md5))
            except Exception as exc:
                LOGGER.info("sticker.autolabel_unreadable md5=%s error=%s", md5[:8], exc)
                continue
            label = describe(
                post,
                model=model,
                frames=frames,
                animated=len(frames) > 1,
            )
            if label is None:
                LOGGER.warning("sticker.autolabel_failed md5=%s", md5[:8])
                _remember_failure(path, md5)
                continue
            done[md5] = label
        if not done:
            return
        try:
            total = merge_labels(path, done)
        except OSError as exc:
            LOGGER.warning("sticker.autolabel_write_failed error=%s", exc)
            return
        LOGGER.info("sticker.autolabel_done new=%d total=%d", len(done), total)
        if on_done is not None:
            try:
                on_done()
            except Exception:
                LOGGER.exception("sticker.autolabel_callback_failed")

    thread = threading.Thread(target=_run, name="sticker-autolabel", daemon=True)
    thread.start()
    return thread
