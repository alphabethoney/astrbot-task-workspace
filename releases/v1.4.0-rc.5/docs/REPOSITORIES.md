# 仓库职责与维护入口

核对日期：2026-11-27；以下各 main 的引用均在整理前读取。

| 仓库 | 当时提交 | 职责及后续入口 |
| --- | --- | --- |
| alphabethoney/astrbot-task-workspace | c238222 | 整套集成版本、兼容表、安装器、测试、发布附件的主入口 |
| alphabethoney/astrbot_plugin_agent_progress | 018c401 | 旧独立插件；集成版修复以本发行 plugins/astrbot_plugin_agent_progress 为准 |
| alphabethoney/astrbot_plugin_bridge_server | f0fe06b | 旧独立桥；集成版以本发行配套桥为准 |
| alphabethoney/agent-bridge-runner | 14f650c | 旧独立执行端；本发行 runner/ 固定已公开集成快照，不与该仓库 main 任意混配 |
| alphabethoney/astrbot_plugin_script_notify | 4c7fe7e | 独立脚本通知产品，继续独立维护，不参与本版兼容矩阵 |
| alphabethoney/qq-chatbox | 2506df8 | 聊天记录导出／历史问答工具，与任务调度分开发版 |

不删除、移动旧标签或覆盖 v1.1.1 附件；旧独立组件可继续用于各自旧环境。
集成版仅从本仓库 releases/<版本>/ 获取整套组件，不拼装多个仓库的 main。
旧组件仓库首页链接集成入口，整套版本只在本仓库发布。
Kakobot 是设计研究／独立项目，不是本发行运行依赖，不并入此次发布。
