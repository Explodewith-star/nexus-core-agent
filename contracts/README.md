# contracts/

平台唯一真源（Single Source of Truth）的跨语言契约定义。

## 文件

| 文件 | 方向 | 说明 |
|---|---|---|
| `canonical-event.schema.json` | 渠道适配器 → Agent Core | 入站统一事件。核心不得消费渠道原始 Payload |
| `canonical-response.schema.json` | Agent Core → 渠道适配器 | 出站统一意图。描述意图，不描述平台 API 参数 |
| `channel-capability.schema.json` | 适配器声明 | 能力协商与硬限制，驱动渲染与安全降级 |

## 规则

1. **唯一真源**：Python 类型由本目录 Schema 生成，禁止手写重复模型定义。
2. **版本化**：`schema_version` 为 `主.次`。新增可选字段升次版本；删除字段、改语义、改必填升主版本，并保留旧版目录一段时间用于灰度。
3. **严格性**：对象一律 `additionalProperties: false`；渠道私有字段只能放进 `ext`，核心逻辑不得读取 `ext`。
4. **媒体**：`media_ref` 是平台存储引用，不是外链 URL。核心与适配器之间不传第三方临时链接。
5. **身份**：`identity_id` 是平台内部身份，不得用渠道用户 ID 顶替；渠道 ID 放 `channel_user_id`。
6. **幂等**：入站事件必须携带渠道内稳定的 `idempotency_key`；出站意图重试必须复用同一个 `idempotency_key`。
7. **不变量**：`canonical-response` 的 `claims` 必须可被 `evidence_refs` 追溯；`disclosure.decision` 为 `block` 时不得发送。
8. **路由对称**：入站事件的 `channel` 告诉平台"这条来自谁"，出站响应的 `channel` 告诉适配器"这条发给谁"。两者都是**必填**——同一 stream 上多个适配器实例订阅，缺了就无法路由。

## 生成与校验

```bash
# 生成 Python 类型（pydantic v2）
datamodel-codegen --input contracts --input-file-type jsonschema --output src/contracts

# 校验 Schema 自身合法性
python -m jsonschema --version
```

```powershell
# 快速语法检查
Get-ChildItem contracts\*.json | ForEach-Object {
  Get-Content $_.FullName -Raw | ConvertFrom-Json | Out-Null
  "OK  $($_.Name)"
}
```
