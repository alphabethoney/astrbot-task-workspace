# AstrBot Task Workspace

配套 AstrBot 核心、任务工作区、桥接、进度和 Windows runner 的集成发布入口。
请按整套版本安装，不混用多个组件仓库的 main。

| 版本 | 状态 | 入口 |
| --- | --- | --- |
| v1.4.0-rc.5 | 最新公开升级候选；schema 7；真实客户端验收仍需目标环境完成 | [源码与安装](releases/v1.4.0-rc.5/README.md) · [发布说明](releases/notes/v1.4.0-rc.5.md) |
| v1.1.1 | 历史公开稳定升级包，保留原附件和标签 | [历史说明](releases/v1.1.1/README.md) · [Release](https://github.com/alphabethoney/astrbot-task-workspace/releases/tag/v1.1.1) |

新版支持群聊直接寻址咨询、成员会话隔离、统一会话管理、权限向导、准入联动和合并限流后的进度播报。
它是有明确基线检查的升级发行，不是普通插件 ZIP，也不声明已经过空环境完整安装验收。

- [各仓库职责与迁移入口](releases/v1.4.0-rc.5/docs/REPOSITORIES.md)
- [版本基线与组件版本](releases/v1.4.0-rc.5/docs/VERSIONS.md)
- [变更](releases/v1.4.0-rc.5/CHANGELOG.md)、[验证边界](releases/v1.4.0-rc.5/VALIDATION.md)、[隐私](releases/v1.4.0-rc.5/PRIVACY.md)、[组件声明](releases/v1.4.0-rc.5/THIRD_PARTY_NOTICES.md)

根目录 plugins/、tests/、config/ 和 legacy/ 保留早期实现参考；使用新版请进入对应 releases/<版本>/。
进度、桥和 runner 的旧独立仓库保留历史，本集成发行的配套组件以本仓库固定源码为准。
script_notify、qq-chatbox 与 Kakobot 各自保持独立职责，不列为本发行依赖。
