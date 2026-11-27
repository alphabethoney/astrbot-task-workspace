# 配套 Windows runner

此目录固定来自集成仓库已公开 c238222 的 legacy/agent-bridge-runner，使用当前发行哈希清单定位。
它比独立 runner 仓库 14f650c 包含更多协议及权限修复，不用分支名猜兼容性。

将 runner/ 复制到 Windows 专用目录，配置 policy.json 的工作目录白名单与 CLI 环境变量。
提供 submit、watch、cancel、list、prepare、reconcile；任务通过 stdin UTF-8 JSON 提交。
request_id 与输入指纹持久去重；取消意图不等于进程已结束，需核对终态。
DSH 版本、三项权限补丁与无人值守模式必须在目标机验证，见 DSH_CONTRACT.md。
示例 verified 标记不是对目标机 CLI 的验证证明，配置不匹配时不得开启。
默认仅示例受限工作目录与 read-only/workspace-write，不提供 OS 沙箱。
Linux 升级器不自动覆盖 Windows 或其运行数据。

协议模拟测试在 tests/test_runner_protocol.py 和 test_runner_patch.py。
真实 Windows 计划任务、取消、恢复和 CLI 身份认证需单独验收。
原组件仓库声明 MIT，作者 alphabethoney。
