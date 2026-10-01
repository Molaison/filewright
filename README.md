# file-organize

本 skill 的维护入口已统一到
[Molaison/agent-skills 的 skills/file-organize](https://github.com/Molaison/agent-skills/tree/main/skills/file-organize)。

后续修复、文档和测试都在统一仓库维护。此仓库保留原源码、提交历史和已有引用，
便于旧 checkout 继续使用与回溯；请勿在两个仓库分别维护同一份 skill。

## 安装与迁移

- 新安装请使用 [agent-skills 安装说明](https://github.com/Molaison/agent-skills#安装入口)。
- 已有安装先保留本地修改，再将入口切换到 `agent-skills/skills/file-organize`。
- 不要同时加载旧副本和统一仓库副本；安装脚本不会覆盖已有目录或无关 symlink。
- 实际机器上的依赖、运行任务和旧路径需要单独核对；本次文档更新没有修改它们。

本次核验的旧源码 HEAD：[`e4ca227483836ea8ae9e4e635be470dfc69a3b1c`](https://github.com/Molaison/file-organize/commit/e4ca227483836ea8ae9e4e635be470dfc69a3b1c)。
源码对应关系、保留的历史和测试范围见
[2026-10-01 整合验收](https://github.com/Molaison/agent-skills/blob/main/migration/consolidation-2026-10-01.md)。
