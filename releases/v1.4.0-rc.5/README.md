# AstrBot Task Workspace — v1.4.0-rc.5

配套 AstrBot 4.27.5 核心、任务工作区、桥接、进度与 Windows runner 的可移植升级候选。
这是 prerelease，适用于通过逐文件基线检查的部署；不作为普通插件 ZIP 安装。

## 这版能做什么

- 获准群成员直接 @机器人或回复机器人即可咨询，自动创建／恢复本人会话，无需先发 /chat。
- /exit 静默停止本人入口的聊天请求；下次直接寻址可以继续，旧回复不会补发。
- /chat 与 /session 管理、成员会话隔离、权限分级、私聊管理向导与准入白名单联动。
- Linux／Windows 任务路由、执行归属、取消、用量账本和原有本地图片帮助。
- 命令、Python、shell 会话轮询统一为执行阶段；普通进度默认 30 秒后开始、至少间隔 30 秒、每请求最多 3 条。

## 发布内容及组件边界

core/ 包含匹配核心；plugins/ 包含自有工作区、桥接与进度组件；runner/ 包含配套 Windows 源码和示例策略。
runner 不由 Linux 升级器远程覆盖，需在 Windows 端独立配置和验收。

LivingMemory、Math Render、DeepSeek Search、Cost Control、自学习和角色蒸馏插件不打包。
已有部署须保留其匹配集成；缺少已验证记忆隔离能力时工作执行会拒绝，搜索／渲染依赖不齐时不可调用。
本包不提供操作系统沙箱，不携带模型凭据、SSH 密钥、聊天或数据库。

## 安装

先在既有 AstrBot 4.27.5 环境安装工作区 requirements.txt 与 Pillow，保留该环境原依赖。
将 examples/task_workspace_config.example.json 中的占位符替换为实际受信平台实例、机器人和管理员身份，
写入部署自己的 data/config/astrbot_plugin_task_workspace_config.json。默认模板不开放工作执行。
主机初始管理员须在 allowed_sessions、cid_policy.access.admissions 和核心启用的完整会话白名单中获准。
后续 /access 管理可联动持久准入，无需逐次修改静态配置。不要复制其他机器的配置。

用目标环境的 Python，替换下列示例路径：

```bash
python tools/privacy_check.py
python run_tests.py
python deploy.py check --root /srv/astrbot --site-packages /opt/astrbot/lib/python3.13/site-packages
sudo systemctl stop astrbot.service
python deploy.py apply --root /srv/astrbot --site-packages /opt/astrbot/lib/python3.13/site-packages
sudo systemctl start astrbot.service
```

升级器核对每个文件，支持已知 v1.1.1、rc.4 和原版 4.27.5 文件身份，不接受任意同版本私改。
包含核心与工作区数据库备份；schema 启动迁移到 7，不自动提权或开放工作所有者。
其他旧候选须先核对组件清单；检查失败时不能关闭校验强行覆盖。
这不是经过空环境验收的一键安装包。

## 验证与回滚

真实 QQ、模型服务、Windows 调度与配置后的完整功能需目标环境验收，详见 VALIDATION.md。
停止服务并保存升级后新增数据，再使用：

```bash
python deploy.py rollback --backup /path/to/private/backup
```

恢复代码、配置和两个数据库应作为一套操作，不单独降级插件。
版本职责和历史关系见 docs/REPOSITORIES.md、docs/VERSIONS.md。
