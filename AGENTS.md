# NexusCoreAgent 开发协作

- 从仓库根目录用 `uv run --locked` 运行 Python 开发命令。项目入口见 [README](README.md)，技术方案、验收记录和交付状态见 [文档索引](docs/README.md)。
- 保留工作区中用户已有的改动。沿用模块分层和现有入口，公共契约通过仓库的生成与漂移检查维护。

## 每次开发任务的收尾

1. 改动实现后，使用 [nexus-code-review](.agents/skills/nexus-code-review/SKILL.md) 审核本次实际改动。修复本任务范围内确认的问题，再复查受影响的路径。用户只要求审核时，交付审核结果。
2. 使用 [nexus-verify-change](.agents/skills/nexus-verify-change/SKILL.md) 按改动选择验证。交付时写清通过、失败和仍待验证的项目。
3. 当用户可见行为、迁移、配置、验收结论或里程碑变化时，使用 [nexus-docs-sync](.agents/skills/nexus-docs-sync/SKILL.md) 同步相关 Markdown。

只涉及文档或技能说明的改动，走相应的文档和技能校验。Git 推送、部署和微信真机操作按当前任务的授权执行。
