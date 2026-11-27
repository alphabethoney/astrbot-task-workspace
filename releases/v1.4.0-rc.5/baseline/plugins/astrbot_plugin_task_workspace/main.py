# -*- coding: utf-8 -*-
"""astrbot_plugin_task_workspace — user-approved task workspace architecture.

A workspace is a persistent AstrBot conversation; runs are executor jobs bound
to that workspace. State is SQLite in the plugin data directory. Long-term
memory is isolated per workspace policy (gated on a livingmemory capability
handshake). The plugin registers only ``/task`` to avoid duplicate commands;
legacy bridge commands are routed through the service facade in
``bridge_compat``.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path

from astrbot.api import logger, sp as shared_prefs
from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import Context, Star
from astrbot.core.star.filter.command import GreedyStr

from .bridge_compat import (
    TaskWorkspaceService,
    attach_service,
    detach_service,
    ensure_pending_handoff,
    handoff_allows_execution,
)
from .binding import (
    BINDING_EXTRA_KEY,
    BINDING_GUARD_VERSION,
    POLICY_CONTEXT_ATTR,
    TaskWorkspaceBindingFilter,
    get_binding,
    looks_like_command,
    native_guard_status,
    set_active_plugin,
)
from .config import TaskWorkspaceConfig
from .context_builder import strip_managed_chat_tools
from .exec_adapter import SshRemoteExecutor
from .import_migration import LegacyImporter
from .manager import AccessDeniedError, AmbiguousIdError, WorkspaceError, WorkspaceManager
from .memory_gate import MemoryGate
from .models import RunStatus
from .native import NativeService
from .window_policy import LINUX_TOOLS, window_info, capability_prompt, sanitize_dsml
from .notify import Notifier
from .store import Store
from .task_router import TaskRouter
from .help_guidance import help_text

PLUGIN_NAME = "astrbot_plugin_task_workspace"


def _resolve_data_dir() -> Path:
    override = os.environ.get("TASK_WORKSPACE_DATA_DIR")
    if override:
        p = Path(override)
        p.mkdir(parents=True, exist_ok=True)
        return p
    try:
        from astrbot.core.star.star_tools import StarTools

        return Path(StarTools.get_data_dir(PLUGIN_NAME))
    except Exception:
        p = Path.cwd() / "task_workspace_data"
        p.mkdir(parents=True, exist_ok=True)
        return p


class TaskWorkspace(Star):
    _HELP_TEXT = help_text('task')

    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self._cfg = TaskWorkspaceConfig(config)
        self._store: Store | None = None
        self._manager: WorkspaceManager | None = None
        self._notifier: Notifier | None = None
        self.native = None

    async def initialize(self):
        data_dir = _resolve_data_dir()
        self._store = Store(data_dir / "task_workspace.db")
        await self._store.migrate()

        executor = SshRemoteExecutor(
            host=self._cfg.ssh_host,
            port=self._cfg.ssh_port,
            user=self._cfg.ssh_user,
            work_dir=self._cfg.ssh_work_dir,
            python=self._cfg.ssh_python,
            timeout=self._cfg.ssh_timeout_s,
            known_hosts=self._cfg.known_hosts,
            host_key_policy=self._cfg.host_key_policy,
        )
        self._notifier = Notifier(self._store, self.context, self._cfg.notify_interval)
        gate = MemoryGate(sp=shared_prefs)
        gate.attach_context(self.context)
        self._manager = WorkspaceManager(
            config=self._cfg,
            store=self._store,
            executor=executor,
            notifier=self._notifier,
            cm=getattr(self.context, "conversation_manager", None),
            memory_gate=gate,
            results_dir=data_dir / "results",
            sp=shared_prefs,
        )
        self._manager.native_guard = native_guard_status
        self._publish_handoff_gate()
        self.native = NativeService(self._manager, self.context)
        await self.native.initialize()
        from .cid_runtime import CidRuntime
        raw_cid = self._cfg._raw("cid_policy", {}) or {}
        self.cid_runtime = CidRuntime(self._manager, self.context, raw_cid)
        self._manager.cid_runtime = self.cid_runtime
        await self.cid_runtime.initialize()
        service = TaskWorkspaceService(self._manager, self._cfg)
        service.native = self.native
        service.cid_runtime = self.cid_runtime
        attach_service(self.context, service)
        from .zhihu_adapter import ZhihuQueryTool
        self.context.add_llm_tools(ZhihuQueryTool())
        self.context._cid_policy_required = True
        self.context.conversation_manager._cid_runtime = self.cid_runtime
        self._publish_policy()
        set_active_plugin(self)
        self._notifier.start()
        if self._cfg.enabled:
            await self._manager.refresh_policy()
            await self._manager.resume_active_runs()
        logger.info("[task-workspace] 已初始化，enabled=%s", self._cfg.enabled)

    def _publish_handoff_gate(self) -> None:
        """Wire and publish the legacy-handoff gate before the facade exists.

        Bridge-first: an existing bridge-published state is preserved (already
        ready or pending). Workspace-first: when ``require_legacy_handoff`` is
        set, publish pending-required so a managed run cannot start before the
        bridge hands off; a late bridge updates the same Context attribute to
        ready. The gate reads readiness at execution time.
        """
        self._manager.handoff_gate = lambda: handoff_allows_execution(
            self.context, require=self._cfg.require_legacy_handoff)
        ensure_pending_handoff(
            self.context, required=self._cfg.require_legacy_handoff)

    def _publish_policy(self) -> None:
        """Expose the live binding policy on the shared Context.

        The staged LivingMemory passive-capture patch consults the same
        idempotent policy before scheduling capture, independent of filter
        priority order.
        """
        if self._manager is None:
            return
        try:
            setattr(self.context, POLICY_CONTEXT_ATTR, self._manager.policy)
        except Exception:
            pass

    async def can_unload(self):
        return not (self.native and await self.native.busy())

    async def terminate(self):
        if getattr(self, "cid_runtime", None):
            self.cid_runtime.ready = False
        if self.native is not None:
            await self.native.close()
        # Cancel and await local drivers (never remote jobs) before closing the
        # notifier/store. The store must not transparently reopen after close.
        if self._manager is not None:
            await self._manager.shutdown()
        if self._notifier is not None:
            await self._notifier.stop()
        set_active_plugin(None)
        detach_service(self.context)
        if self._store is not None:
            self._store.close()
        logger.info("[task-workspace] 已停止")

    # ------------------------------------------------------------- commands
    async def _help_result(self, text, scope):
        try:
            return await self.cid_runtime.management.help_result(text, scope)
        except Exception as error:
            # Do not write help content (or a command payload) into runtime logs.
            logger.warning('[task-workspace] help image failed: %s', type(error).__name__)
            from astrbot.api.event import MessageEventResult
            return MessageEventResult().message('帮助图片生成失败，请稍后重试。').use_t2i(False)

    @filter.command("access")
    async def access(self, event: AstrMessageEvent, sub: str = "", *, rest: GreedyStr):
        """查询本人权限，或在显式授权范围内治理。"""
        try:
            # AstrBot can match prefixless command names in private chats. Only
            # an explicit slash (including one stripped by waking) may govern.
            words = (event.get_message_str() or "").strip().split()
            explicit = bool(words and words[0] == "/access")
            if sub != "me" and not explicit and not event.get_extra("_cid_command_prefix", False):
                yield event.plain_result("管理命令请以 /access 开头，例如 /access menu。")
                return
            text = await self.cid_runtime.access.command(event, sub, str(rest or ""))
        except Exception as error:
            from astrbot.core.cid_runtime import public_error_message
            yield event.plain_result(public_error_message(error))
            return
        if sub == "me":
            identity = self.cid_runtime.access.identity_type.event(event)
            try:
                yield await self.cid_runtime.management.help_result(text, 'access:' + identity.key)
            except Exception as error:
                logger.warning('[task-workspace] access image failed: %s', type(error).__name__)
                yield event.plain_result('权限图片生成失败，请稍后重试。')
            return
        yield event.plain_result(text)

    @filter.command("session", alias=["会话"])
    async def session(self, event: AstrMessageEvent, sub: str = "", *, rest: GreedyStr):
        """统一管理咨询、Linux 与 Windows 会话；/session help 查看分项指导。"""
        try:
            text = await self.cid_runtime.management.command(event, sub, str(rest or ''), scope='session')
        except Exception as error:
            from astrbot.core.cid_runtime import public_error_message
            text = public_error_message(error)
        if sub.strip().lower() in ('help', '?') or text == help_text('session'):
            yield await self._help_result(text, 'session')
            return
        yield event.plain_result(text)

    @filter.command("chat")
    async def chat(self, event: AstrMessageEvent, sub: str = "", *, rest: GreedyStr):
        """管理咨询窗口；/chat help 查看创建、切换、归档、删除与用量指导。"""
        try:
            text = await self.cid_runtime.management.command(event, sub.strip().lower(), str(rest or ""))
        except Exception as error:
            from astrbot.core.cid_runtime import public_error_message
            text = public_error_message(error)
        if sub.strip().lower() in ('help', '?') or text == help_text('chat'):
            yield await self._help_result(text, 'chat')
            return
        yield event.plain_result(text)

    @filter.command("task")
    async def task(self, event: AstrMessageEvent, sub: str = "", *, rest: GreedyStr):
        """任务工作区管理入口。

        Linux 窗口支持本机工具或 /task run CLI；Windows /task run 使用远端执行器。

        ``rest`` is keyword-only and has no default so AstrBot's parser uses the
        ``GreedyStr`` annotation and preserves spaces in titles/amendments.
        """
        if not event.is_private_chat():
            event.stop_event()
            return
        try:
            identity = self.cid_runtime.access.identity_type.event(event)
            _, effective_role = await self.cid_runtime.access.role(identity)
        except RuntimeError:
            effective_role = 'user'
        if effective_role in ('user', 'group_user'):
            event.stop_event()
            return
        normalized_sub = (sub or '').strip().lower()
        text = await self._dispatch(event, normalized_sub, str(rest or ""))
        if normalized_sub in ('', 'help', '?') or text in (self._HELP_TEXT, help_text('task', 'delete')):
            yield await self._help_result(text, 'task')
            return
        # Yielding the result makes the respond stage send it and set
        # ``_has_send_oper``, which causes ProcessStage to skip the default LLM.
        yield event.plain_result(text)

    async def _dispatch(self, event, sub: str, rest: str) -> str:
        m = self._manager
        if m is None:
            return "任务工作区未初始化。"
        try:
            if hasattr(self, "cid_runtime"):
                from .access import Identity
                identity = Identity.event(event)
                if sub == "exit" and not rest.strip():
                    return await self.cid_runtime.entries.exit(event)
                if sub in ('help', '?') or not sub:
                    return help_text('task', rest)
                await self.cid_runtime.access.require(identity)
                if not self.cid_runtime.entries.local_action("/task " + sub + " " + rest):
                    await self.cid_runtime.entries.require_attached(identity)
            if sub in ('help', '?') or not sub:
                return help_text('task', rest)
            if sub in ('delete', 'usage'):
                if err := m.check_access(event):
                    return err
                if sub == 'usage':
                    ws = await TaskRouter(m, self.native).selected(event)
                    return await self.cid_runtime.management.command(event, 'usage', ws.conversation_id, scope='session')
                key, _, confirmation = rest.strip().partition(' ')
                if not key:
                    return help_text('task', 'delete')
                ws = await m.resolve(event, key)
                return await self.cid_runtime.management.command(
                    event, 'delete', ws.conversation_id + (' ' + confirmation if confirmation else ''), scope='session')
            if sub == "new":
                first, _, title = rest.strip().partition(" ")
                env = {"linux": "linux_local", "windows": "windows_remote"}.get(first.lower())
                if hasattr(self, "cid_runtime") and not env:
                    return "用法：/task new linux|windows <标题>"
                ws = await m.create_workspace(event, title if env else rest, env or "windows_remote")
                return "已创建工作区。\n" + window_info(ws, self._cfg)
            if sub == "info":
                if err := m.check_access(event):
                    return err
                ws = await m.current_workspace(event)
                if not ws:
                    return "当前不是任务工作区"
                profile = await self.cid_runtime.repo.get(ws.conversation_id)
                from .profiles import canonical
                return (canonical(await self.cid_runtime.entries.panel(identity)) + "\n"
                        + window_info(ws, self._cfg) + "\n"
                        + await self.cid_runtime.capabilities.overview(profile))
            if sub == "executors":
                return await TaskRouter(m, self.native).executors(event)
            if sub == "tools":
                ws = await TaskRouter(m, self.native).selected(event)
                if hasattr(self, "cid_runtime"):
                    profile = await self.cid_runtime.repo.get(ws.conversation_id)
                    from .window_policy import LINUX_TOOLS
                    execution = ("本机执行工具：" + ', '.join(sorted(LINUX_TOOLS))
                                 if ws.environment == 'linux_local' else
                                 "宿主 Linux 执行工具关闭；Windows 任务通过 /task run 提交")
                    return execution + '\n' + await self.cid_runtime.capabilities.overview(profile)
                from .capabilities import describe_tools
                return describe_tools(self.context, self._cfg, ws.environment, event)
            if sub in ("status", "result", "cancel", "reconcile", "amend"):
                native_result = await self.native.command(event, sub, rest.strip())
                if native_result is not None:
                    return native_result
            if sub == "list":
                err = m.check_access(event)
                if err:
                    return err
                workspaces = await m.list_workspaces(event)
                if not workspaces:
                    return "暂无工作区，用 /task new <标题> 创建。"
                lines = []
                for w in workspaces[:30]:
                    mark = "（已归档）" if w.archived else ""
                    lines.append(f"{w.short_id} [{w.environment}] {w.title}{mark}")
                return "工作区：\n" + "\n".join(lines)
            if sub == "switch":
                ws = await m.switch(event, rest)
                return "已切换。\n" + window_info(ws, self._cfg)
            if sub == "rename":
                title = rest.strip()
                if not title:
                    return "用法：/task rename <标题>"
                ws = await m.current_workspace(event)
                if ws is None:
                    return "当前会话不是任务工作区。"
                ws = await m.rename(event, ws.id, title)
                return f"已改名为「{ws.title}」"
            if sub in ("archive", "close"):
                key = rest.strip()
                if not key:
                    ws = await m.current_workspace(event)
                    if ws is None:
                        return "当前会话不是任务工作区，请提供工作区 ID。"
                    key = ws.id
                await self.native.ensure_archivable(event, key)
                ws = await m.archive(event, key)
                return f"已归档工作区 {ws.short_id}（历史保留）。"
            if sub == "restore":
                ws = await m.restore(event, rest)
                return f"已恢复工作区 {ws.short_id}「{ws.title}」"
            if sub == "run":
                return await TaskRouter(m, self.native).submit(event, rest)
            if sub == "status":
                result = await m.status(event, rest.strip())
                if isinstance(result, list):
                    if not result:
                        return "当前工作区暂无任务。"
                    return "任务：\n" + "\n".join(self._fmt_run(r) for r in result[:20])
                return self._fmt_run(result)
            if sub == "result":
                run = await m.status(event, rest.strip())
                if isinstance(run, list):
                    if not run:
                        return "当前工作区暂无任务。"
                    run = run[0]
                return await self._render_result(m, run)
            if sub == "amend":
                await m.amend(event, rest)
                return "已记录补充要求，将在下次 /task run 生效（不会注入正在执行的任务）。"
            if sub == "cancel":
                run = await m.cancel(event, rest.strip())
                return f"已请求取消 {run.short_id}（收到远端确认后才算取消）。"
            if sub == "reconcile":
                run = await m.reconcile(event, rest.strip())
                return self._fmt_run(run)
            # Unknown / ``help`` / bare ``/task``: show usage plus the note that
            # managed chat only discusses and real execution uses /task run.
            return self._HELP_TEXT
        except AmbiguousIdError as e:
            return "ID 不存在或前缀不唯一，请明确选择会话。"
        except AccessDeniedError as e:
            return "当前操作未获授权，请使用 /access me 查看权限。"
        except WorkspaceError as e:
            from astrbot.core.cid_runtime import public_error_message
            return public_error_message(e)
        except Exception as e:
            logger.warning("[task-workspace] 命令失败", exc_info=True)
            return "操作失败，请稍后重试或查看 /help。"

    @staticmethod
    def _fmt_run(run) -> str:
        line = f"[Windows · {run.workspace_id[:9]} · {run.short_id}] [{run.executor}] {run.status}"
        if run.remote_task_id:
            line += f" remote={run.remote_task_id}"
        if run.connectivity_error:
            line += " 连接异常，请联系管理员检查。"
        elif run.error:
            line += " 执行异常，请联系管理员检查。"
        return line

    async def _render_result(self, m, run) -> str:
        text = await m.read_result(run)
        ws = await m.store.get_workspace(run.workspace_id)
        label = f"[Windows · {ws.title if ws else run.workspace_id} · {run.short_id}]"
        if run.status != RunStatus.SUCCEEDED.value:
            head = f"{label} 状态={run.status}"
            return head + "；任务未成功完成，错误详情不在聊天中展示。"
        if not text:
            return f"{label} 成功，但结果为空。"
        return f"{label}\n{text}"

    # --------------------------------------------------------------- hooks
    BINDING_KEY = BINDING_EXTRA_KEY

    def _stamp_binding(self, event, *, umo, cid, ws_id, owner, managed) -> bool:
        """Stamp the immutable binding exactly once."""
        if get_binding(event) is not None:
            return False
        try:
            ws = self._manager.policy.workspace_for_cid(cid) or {}
            env = ws.get("environment", "windows_remote")
            from .capabilities import allowed_tools
            event.set_extra(self.BINDING_KEY, {
                "umo": umo, "cid": cid, "ws_id": ws_id,
                "owner": owner, "managed": bool(managed),
                "environment": env, "cwd": ws.get("cwd", ""),
                "title": ws.get("title", ""),
                "permission": "service-account" if env == "linux_local" else self._cfg.default_permission,
                "allowed_tools": sorted(allowed_tools(self.context, self._cfg, env, event)),
            })
            if managed:
                event.set_extra("enable_streaming", False)
            return True
        except Exception:
            return False

    def _native_guard_allows(self) -> bool:
        """Readiness of the loaded pre-capture guard (native chat gate).

        This is deliberately separate from ``require_native_guard`` (the remote
        execution gate): every managed *native* LLM request needs the guard
        loaded before it is allowed or stamped, whether or not an active native
        runner exists. A plugin-local constant or a staged-but-unapplied file
        is not evidence.
        """
        installed, version = native_guard_status()
        if not installed:
            logger.warning(
                "[task-workspace] 原生 follow-up 守卫未加载（版本=%s），"
                "保守拒绝本管理请求", version)
        return installed

    def on_adapter_message(self, event) -> None:
        """Freeze the authorized window before preprocessing or follow-up capture.

        The filter does not wake messages. Core v2 uses this binding for
        per-window runner selection, locks, tools, and history destinations.
        """
        if event.get_extra("_cid_local_response", False):
            return
        m = self._manager
        if m is None or not self._cfg.enabled:
            return
        frozen = get_binding(event)
        if frozen and frozen.get("request_id"):
            return
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if not umo:
            return
        sender = m._sender(event)
        cur_cid = m.policy.current_cid(umo)
        is_command = looks_like_command(event)

        # Core v2 isolates active runners and follow-ups by frozen window key.
        kind = m.classify(event, cur_cid)
        # (b) EVERY managed native request needs the loaded guard before it may
        # be allowed or stamped for the LLM -- not only requests that happen to
        # have an active native runner. Otherwise the first managed chat with an
        # empty active-runner registry bypasses the guard. Management/bridge
        # commands stay available without it.
        if kind in ("managed", "unknown_managed") and not is_command:
            if not self._native_guard_allows():
                event.stop_event()
                return
        if kind == "ordinary":
            self._stamp_binding(event, umo=umo, cid=cur_cid, ws_id="",
                                owner="", managed=False)
            return
        if kind == "unknown_managed":
            # Known managed UMO but no hydrated binding for this conversation.
            if not is_command:
                event.stop_event()
            return

        ws = m.policy.workspace_for_cid(cur_cid) or {}
        if ws.get("archived") or m.check_access(event):
            event.stop_event()
            return
        if (not sender or not ws.get("owner") or ws.get("owner") != sender):
            if not is_command:
                event.stop_event()
            return
        if not m.memory_gate.detect().available:
            if not is_command:
                event.stop_event()
            return
        if not MemoryGate.stamp(event):
            if not is_command:
                event.stop_event()
            return
        self._stamp_binding(event, umo=umo, cid=cur_cid,
                            ws_id=ws.get("ws_id", ""), owner=sender, managed=True)

    @filter.custom_filter(TaskWorkspaceBindingFilter, False, priority=100)
    async def _workspace_binding_filter(self, event):
        # The filter performs the side effects synchronously and always returns
        # False, so this handler is inert (mirrors LivingMemory's passive filter).
        return

    @filter.on_waiting_llm_request(priority=100)
    async def _bind_request(self, event):
        """Fail closed for managed requests after native follow-up capture.

        Native ``try_capture_follow_up`` already ran; cross-conversation capture
        is prevented by the early filter plus the staged core guard. Here we
        ensure a managed request either carries a valid isolated binding or is
        stopped before any memory hook or result injection can run.
        """
        if not self._cfg.enabled or self._manager is None:
            return
        frozen = get_binding(event)
        if frozen and frozen.get("request_id"):
            await self.cid_runtime.policy.validate(frozen, event)
            return
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if not self._manager.entry_allowed(event):
            return
        frozen = get_binding(event)
        frozen_cid = frozen.get("cid", "") if frozen else self._manager.managed_cid(event)
        kind = self._manager.classify(event, frozen_cid)
        if kind == "ordinary":
            return
        # Defense in depth: a managed native request must carry the loaded
        # pre-capture guard, exactly like the synchronous early filter.
        if not looks_like_command(event) and not self._native_guard_allows():
            event.stop_event()
            return
        binding = get_binding(event)
        if binding and binding.get("managed"):
            if not self._manager.memory_gate.detect().available:
                logger.warning("[task-workspace] 管理会话缺少记忆隔离能力，封锁本次 LLM 请求")
                event.stop_event()
                return
            if not MemoryGate.stamp(event):
                logger.warning("[task-workspace] 记忆隔离标记失败，封锁本次 LLM 请求")
                event.stop_event()
                return
            return
        # Managed/unknown but no valid binding: fail closed.
        if not self._manager.memory_gate.detect().available:
            logger.warning("[task-workspace] 管理会话缺少记忆隔离能力，封锁本次 LLM 请求")
            event.stop_event()
            return
        ws = await self._manager.current_workspace(event)
        sender = self._manager._sender(event)
        if (ws is None or not sender or not ws.owner_user_id
                or ws.owner_user_id != sender
                or ws.umo != umo):
            logger.warning("[task-workspace] 管理请求缺少有效归属绑定，封锁本次 LLM 请求")
            event.stop_event()
            return
        conv = None
        try:
            conv = await self._manager.cm.get_conversation(umo, ws.conversation_id)
        except Exception:
            conv = None
        if conv is None or str(getattr(conv, "user_id", "") or "") not in ("", umo):
            logger.warning("[task-workspace] 对话归属校验失败，封锁本次 LLM 请求")
            event.stop_event()
            return
        if not MemoryGate.stamp(event):
            event.stop_event()
            return
        self._stamp_binding(event, umo=umo, cid=ws.conversation_id,
                            ws_id=ws.id, owner=sender, managed=True)

    @filter.on_llm_request(priority=100)
    async def _surface_result(self, event, req):
        """Apply the window tool profile and inject only its own remote results.

        For a valid managed native discussion request this runs after
        ``build_main_agent`` assembled ``req.func_tool`` but before the stage
        awaits the runner reset coroutine, so it is the last point at which the
        model's tool set can be emptied without touching the host core.
        """
        if not self._cfg.enabled or self._manager is None:
            return
        binding = get_binding(event)
        if binding and binding.get("request_id"):
            await self.cid_runtime.policy.validate(binding, event)
            if binding["mode"] == "linux_local":
                from .local_files import LinuxDownloadTool, LinuxSendFileTool
                from astrbot.core.agent.tool import ToolSet
                if req.func_tool is None:
                    req.func_tool = ToolSet()
                req.func_tool.add_tool(LinuxDownloadTool())
                req.func_tool.add_tool(LinuxSendFileTool())
            if binding["mode"] == "windows_remote":
                ws = await self._manager.store.get_workspace(binding["ws_id"])
                result = await self._manager.surface_pending_result(event, workspace=ws)
                if result[0] and result[1]:
                    from astrbot.core.cid_runtime import append_fragment
                    append_fragment(event, source="task_result", material_id=result[0], version="1", text=result[1])
            return
        req_cid = ""
        try:
            conv = getattr(req, "conversation", None)
            req_cid = str(getattr(conv, "cid", "") or "")
        except Exception:
            req_cid = ""
        if binding is None or not binding.get("managed"):
            # Classification vs authorization: a managed request without a
            # valid binding must fail closed, never fall through as ordinary.
            if self._manager.classify(event, req_cid) in ("managed", "unknown_managed"):
                logger.warning("[task-workspace] 管理请求缺少冻结绑定，封锁本次 LLM 请求")
                event.stop_event()
            return
        # Defense in depth: never inject a managed result without the loaded
        # pre-capture guard in the running core.
        if not self._native_guard_allows():
            event.stop_event()
            return
        if not self._manager.memory_gate.detect().available:
            event.stop_event()
            return
        if not req_cid or req_cid != binding.get("cid"):
            logger.warning("[task-workspace] 请求会话与冻结绑定不一致，封锁结果注入")
            event.stop_event()
            return
        ws = await self._manager.store.get_workspace(binding.get("ws_id", ""))
        sender = self._manager._sender(event)
        if (ws is None or ws.conversation_id != req_cid
                or not ws.owner_user_id or ws.owner_user_id != sender
                or ws.umo != str(event.unified_msg_origin)):
            event.stop_event()
            return
        # This is a valid managed native discussion request. Strip host
        # execution tools before the stage awaits the runner reset coroutine
        # (build_main_agent was called with apply_reset=False, so the model has
        # not been invoked yet) and before any result injection. Ordinary daily
        # requests never reach this branch.
        if ws.environment != binding.get("environment") or ws.archived:
            event.stop_event()
            return
        if ws.environment == "linux_local":
            from .local_files import LinuxDownloadTool, LinuxSendFileTool
            from astrbot.core.agent.tool import ToolSet
            if req.func_tool is None:
                req.func_tool = ToolSet()
            req.func_tool.add_tool(LinuxDownloadTool())
            req.func_tool.add_tool(LinuxSendFileTool())
        from .capabilities import prepare_tools
        prepare_tools(self.context, self._cfg, binding, req, event)
        req.system_prompt = (req.system_prompt or "") + "\n\n" + capability_prompt(binding)
        if ws.environment == "linux_local":
            return
        try:
            run_id, surface = await self._manager.surface_pending_result(
                event, workspace=ws, expected_cid=req_cid)
        except Exception:
            logger.warning("[task-workspace] 结果注入失败", exc_info=True)
            return
        if not surface:
            return
        try:
            contexts = getattr(req, "contexts", None)
            if contexts is None:
                contexts = []
                req.contexts = contexts
            contexts.append({"role": "user", "content": surface})
        except Exception:
            logger.warning("[task-workspace] 无法写入 req.contexts", exc_info=True)
            return
        # Acknowledge the exact injected run so a concurrent completion cannot be
        # marked surfaced by a separate lookup.
        await self._manager.mark_result_surfaced(
            event, workspace=ws, expected_cid=req_cid, run_id=run_id)

    @filter.on_plugin_loaded()
    async def _on_plugin_loaded(self, metadata):
        name = getattr(metadata, "name", "") or ""
        if "livingmemory" in name.lower() or name == "LivingMemory":
            if self._manager is not None:
                self._manager.memory_gate.invalidate()

    @filter.on_plugin_unloaded()
    async def _on_plugin_unloaded(self, metadata):
        name = getattr(metadata, "name", "") or ""
        if "livingmemory" in name.lower() or name == "LivingMemory":
            if self._manager is not None:
                self._manager.memory_gate.invalidate()

    async def import_legacy(self, path, apply: bool = False, owner_map: dict | None = None,
                            selected_quarantine: dict | None = None):
        """Import the legacy bridge task table.

        ``owner_map`` maps a group/unknown UMO to a verified owner and is
        required for any non-private UMO shape; it is never guessed from a
        group id. ``selected_quarantine`` maps an explicit task id to
        ``{"reason": ..., "evidence": ...}`` for admin-selected historical rows
        that must be excluded from active polling without deleting history.
        """
        importer = LegacyImporter(
            self._store, getattr(self.context, "conversation_manager", None),
            owner_map=owner_map, selected_quarantine=selected_quarantine)
        report = await importer.dry_run(path)
        if apply:
            await importer.apply(report)
            await importer.quarantine_report(report)
            if self._manager is not None:
                await self._manager.refresh_policy()
        return report


def register(context: Context, config=None) -> TaskWorkspace:
    return TaskWorkspace(context, config)
