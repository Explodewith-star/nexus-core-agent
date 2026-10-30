"""延迟发送的原因（平台策略侧）。

这是 ``canonical-response`` 契约中 ``defer_reason`` 的**真子集**：

```text
领域（平台策略）      rate_limit, quiet_hours, awaiting_approval, human_handoff
契约（含渠道限制）    + passive_ack_window
```

``passive_ack_window`` 属于渠道硬限制（如公众号 5 秒被动回复窗口），
由 interface 层在能力协商时注入，领域层不需要知道具体渠道的存在。
"""

from __future__ import annotations

from enum import StrEnum


class PostponeReason(StrEnum):
    RATE_LIMIT = "rate_limit"
    QUIET_HOURS = "quiet_hours"
    AWAITING_APPROVAL = "awaiting_approval"
    HUMAN_HANDOFF = "human_handoff"
