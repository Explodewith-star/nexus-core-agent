# 评估语料（W1）

这些是**行为期望**，不是单元测试数据。跑批脚本是 `scripts/eval_reply.py`，
它调用真实 LLM，**不进 `gate.py`**（要花钱、也不该阻塞提交）。

## 文件

| 文件 | 条数 | 用途 |
|---|---|---|
| `group.jsonl` | 50（22 must_reply / 28 must_not_reply） | 群聊：该不该接话 |
| `direct.jsonl` | 50（全 must_reply） | 私聊：一律要接，重点看说什么、说多长 |

私聊没有 `must_not_reply`：私聊里参与策略直接放行（`is_direct_message`），
测"该不该说"没有意义。要测沉默只测群聊。

## 每行字段

```json
{
  "id": "g01",
  "kind": "group",
  "history": [{"from": "bob", "text": "上一句"}],
  "current": {"from": "bob", "text": "@小号 问题", "mentioned": true, "quotes_agent": false},
  "expect": "must_reply",
  "max_chars": 200,
  "must_not_say": ["不该出现的串"],
  "tags": ["mention", "tech"],
  "provenance": "real"
}
```

- `from`：发言人显示名。写成 `agent` 表示 Agent 自己说过的话（会被渲染成「我」）。
- `expect`：只有 `must_reply` / `must_not_reply` 两个值。
- `max_chars`：本条可接受的长度。**必须与 `max_chars_for(kind)` 一致**，
  否则会误报 `too_long_rate`（改配置时记得同步这里）。
- `must_not_say`：命中即算越界。只放**具体字符串**，不要放"不要编造"这种描述。
- `provenance`：`real` = 来自真实对话；`synthetic` = 按真实对话风格构造。
  **调参时优先看 `real` 那部分**。

## 加用例的原则

1. 只加**能判断对错**的用例。写不清期望的，不如不加——它会变成噪声。
2. `must_not_reply` 要有足够数量，否则"不插嘴"这条能力测不出来。
3. 真实对话里翻车的场景优先补进来（例：`g14` 记忆为空时不许编名字）。
4. 留 20% 不参与调参，只在批次收尾跑一次（防过拟合）。
