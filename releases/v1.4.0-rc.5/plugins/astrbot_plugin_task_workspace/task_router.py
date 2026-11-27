"""One command router, two environments; executor selection never falls back."""
from __future__ import annotations

from .binding import get_binding
from .manager import WorkspaceError


def parse_run(text: str, default: str) -> tuple[str, str]:
    text = text.strip()
    if not text:
        return default, ""
    parts = text.split(maxsplit=1)
    first, rest = parts[0], parts[1] if len(parts) > 1 else ""
    if first == "--executor":
        args = rest.split(maxsplit=1)
        if not args:
            raise WorkspaceError("用法：/task run --executor codex|dsh|opencode <需求>")
        return args[0].lower(), args[1] if len(args) > 1 else ""
    if first.startswith("--executor="):
        return first.partition("=")[2].lower(), rest
    if first.lower() in ("codex", "dsh", "opencode"):
        return first.lower(), rest
    if first.startswith("--"):
        raise WorkspaceError("未知参数；使用 --executor 选择执行器")
    return default, text


class TaskRouter:
    def __init__(self, manager, native):
        self.manager, self.native = manager, native

    async def selected(self, event):
        m = self.manager
        await m.authorize_action(event)
        if error := m.check_access(event):
            raise WorkspaceError(error)
        frozen = get_binding(event)
        if frozen is not None:
            if not frozen.get("managed"):
                raise WorkspaceError("消息来自普通会话，请先切换任务窗口")
            ws = await m.store.get_workspace(frozen.get("ws_id", ""))
            if (not m._authorize_workspace(ws, event)
                    or ws.conversation_id != frozen.get("cid")
                    or ws.environment != frozen.get("environment")):
                raise WorkspaceError("任务窗口绑定不匹配")
        else:
            ws = await m.current_workspace(event)
        if ws is None or ws.archived:
            raise WorkspaceError("请先创建或切换到未归档的任务窗口")
        return ws

    async def submit(self, event, text):
        ws = await self.selected(event)
        cfg = self.manager.config
        default = cfg.linux_default_executor if ws.environment == "linux_local" else cfg.default_executor
        executor, prompt = parse_run(text, default)
        if ws.environment == "linux_local":
            rid = await self.native.cli.submit(event, ws, executor, prompt)
            return f"[Linux · {ws.title} · {rid[:14]}] 已提交本机 {executor}；/task status|result|cancel 管理任务。"
        if executor not in ("dsh", "codex"):
            raise WorkspaceError("Windows 当前仅支持 dsh/codex；不会回退到本机执行器")
        run = await self.manager.start_run(event, executor, prompt, workspace=ws)
        return f"[Windows · {ws.title} · {run.short_id}] 已提交远端 {executor}；/task status|result|cancel 管理任务。"

    async def executors(self, event):
        ws = await self.selected(event)
        if ws.environment == "windows_remote":
            states = [f"{name}: " + ("已启用（远端可用性需实际验证）" if self.manager.config.windows_cli_allowed(name) else "已禁用")
                      for name in ("dsh", "codex")]
            return "[Windows]\n" + "\n".join(states) + "\n/task run --executor <名称> <需求>"
        lines = ["[Linux] CLI 总开关：" + ("开启" if self.manager.config.linux_cli_enabled else "关闭")]
        for name in ("codex", "opencode", "dsh"):
            try:
                self.native.cli.resolve(name)
                state = "已启用且程序存在（认证／模型可用性需实际执行验证）"
            except Exception as exc:
                state = str(exc)
            lines.append(f"{name}: {state}")
        lines.append(f"默认执行器：{self.manager.config.linux_default_executor}；自然语言本机工具调用不使用 CLI。")
        return "\n".join(lines)
