"""Conservative, deterministic recognition of explicit self-corrections."""

from __future__ import annotations

import re

_SELF_CORRECTION_PREFIX = re.compile(
    r"^(?:"
    r"我(?:要)?(?:更正|纠正)(?:一下)?"
    r"|(?:更正|纠正)(?:一下)"
    r"|我(?:刚才|前面|之前)(?:那句|说的|提到的)?(?:说错|记错|不对|有误)"
    r"|(?:刚才|前面|之前)我(?:那句|说的|提到的)?(?:说错|记错|不对|有误)"
    r")[，,：:\s]*"
)


def is_explicit_self_correction(text: str | None) -> bool:
    """Only recognize an explicit, non-question self-correction prefix."""
    body = (text or "").strip()
    if not body or "?" in body or "？" in body:
        return False
    return _SELF_CORRECTION_PREFIX.match(body) is not None


def normalize_correction_quote(text: str) -> str:
    """Normalize whitespace only; correction source matching remains exact."""
    return " ".join(text.split())
