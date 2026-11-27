"""Per-CID admission, lifecycle and shared services. Never changes delivery UMO."""
from __future__ import annotations

import asyncio
import copy
import json
import time
from collections import Counter
from contextlib import asynccontextmanager

from .binding import BINDING_EXTRA_KEY, get_binding
from .conversations import ConversationService
from .profiles import ConversationProfile, PolicyError, PolicyService, ProfileRepository, digest


class CidScheduler:
    def __init__(self, *, global_limit=4, consult_reserve=1, user_limit=3,
                 global_queue=32, user_queue=8, cid_queue=4):
        if not 0 < consult_reserve < global_limit:
            raise ValueError("咨询保留额度必须大于零且小于全局额度")
        if user_limit < 2 or min(global_queue, user_queue, cid_queue) < 1:
            raise ValueError("每用户至少需要两个额度，队列上限必须为正数")
        self.total = asyncio.Semaphore(global_limit)
        self.work = asyncio.Semaphore(global_limit - consult_reserve)
        self.users = {}
        self.work_users = {}
        self.locks = {}
        self.pending = Counter()
        self.pending_cid = Counter()
        self.limits = global_queue, user_queue, cid_queue, user_limit

    @asynccontextmanager
    async def acquire(self, owner, cid, mode):
        global_queue, user_queue, cid_queue, user_limit = self.limits
        if sum(self.pending.values()) >= global_queue or self.pending[owner] >= user_queue or self.pending_cid[cid] >= cid_queue:
            raise PolicyError("请求队列已满，请稍后重试")
        self.pending[owner] += 1
        self.pending_cid[cid] += 1
        lock = self.locks.setdefault(cid, asyncio.Lock())
        user = self.users.setdefault(owner, asyncio.Semaphore(user_limit))
        try:
            async with lock:
                if mode == "consult":
                    async with user, self.total:
                        yield
                else:
                    work_user = self.work_users.setdefault(owner, asyncio.Semaphore(max(1, user_limit-1)))
                    async with work_user, self.work, user, self.total:
                        yield
        finally:
            self.pending[owner] -= 1
            self.pending_cid[cid] -= 1
            if not self.pending[owner]:
                del self.pending[owner]
                self.users.pop(owner, None)
                self.work_users.pop(owner, None)
            if not self.pending_cid[cid]:
                del self.pending_cid[cid]
                self.locks.pop(cid, None)


class CidRuntime:
    def default_tools(self, mode, *, group=False):
        from .capabilities import AUXILIARY_TOOLS, LINUX_AUXILIARY_TOOLS
        from .window_policy import LINUX_TOOLS
        inherited = (getattr(getattr(self.manager, "config", None), "linux_auxiliary_tools", [])
                     if mode == "linux_local" else self.settings.get("consult_query_tools", []))
        configured = self.settings.get("auxiliary_tools", {}).get(
            "group_consult" if group and mode == "consult" else mode,
            sorted(AUXILIARY_TOOLS) if mode == "windows_remote" else [])
        if group and mode == "consult":
            inherited = []
        supported = LINUX_AUXILIARY_TOOLS if mode == "linux_local" else AUXILIARY_TOOLS
        if not isinstance(configured, list) or not all(isinstance(t, str) for t in configured) or set(configured) - supported:
            raise PolicyError("辅助能力默认白名单包含未经审核的工具")
        configured = set(configured) | (set(inherited) & supported)
        return sorted(set(configured) | (LINUX_TOOLS if mode == "linux_local" else set()))

    def __init__(self, manager, context, settings=None):
        self.manager, self.context = manager, context
        self.settings = copy.deepcopy(settings or {})
        for name in ("dashboard_owners", "prices"):
            if isinstance(self.settings.get(name), str):
                self.settings[name] = json.loads(self.settings[name])
            if not isinstance(self.settings.get(name, {}), dict):
                raise PolicyError(name + " 必须为 JSON 对象")
        manager.store.cid_limits = self.settings
        self.repo = ProfileRepository(manager.store)
        self.policy = PolicyService(self.repo, manager)
        from .access import AccessService
        from .entries import EntryService
        self.access = AccessService(self)
        self.entries = EntryService(self)
        manager.store.access_runtime = self
        self.management = ConversationService(self)
        self.scheduler = CidScheduler(**{
            key: self.settings[key] for key in
            ("global_limit", "consult_reserve", "user_limit", "global_queue", "user_queue", "cid_queue")
            if key in self.settings
        })
        self._prepare_locks = {}
        self.events = {}
        self.request_tasks = {}
        self.state_locks = {}
        from .context_assembly import ContextAssembler
        from .usage_ledger import UsageLedger
        self.assembler = ContextAssembler(self)
        self.usage = UsageLedger(self)
        from .capabilities import CapabilityCatalog
        from .zhihu_adapter import ZhihuAdapter
        self.zhihu = ZhihuAdapter(self)
        self.capabilities = CapabilityCatalog(self)
        from .dashboard import DashboardAdapter
        self.dashboard = DashboardAdapter(self)
        self.ready = False

    async def initialize(self):
        await self.repo.import_workspaces(self.default_tools)
        await self.repo.query("INSERT OR IGNORE INTO migration_review SELECT cid,'旧群历史保留待审核',? FROM conversation_profiles WHERE umo LIKE '%:GroupMessage:%' AND COALESCE(json_extract(payload,'$.identity'),'{}')='{}'", (time.time(),))
        await self.zhihu.initialize()
        # Bound-only command events are harmless; running/queued work is not replayed.
        await self.repo.query("UPDATE request_bindings SET status='interrupted' WHERE status IN ('queued','running')")
        await self.repo.query("UPDATE model_attempts SET status='unknown' WHERE status='dispatching'")
        await self.repo.query("UPDATE model_attempts SET status='interrupted' WHERE status='planned'")
        await self.repo.query("UPDATE model_requests SET status='unknown' WHERE status IN ('planned','dispatching')")
        await self.repo.query("UPDATE management_operations SET status='unknown' WHERE status='planned'")
        await self.refresh()
        self.ready = True
        await self.management.recover_deletions()
        from astrbot.core.cid_runtime import register_runtime
        register_runtime(self)

    async def refresh(self):
        await self.manager.refresh_policy()
        self.manager.policy.load_profiles(await self.repo.list(include_deleted=True))

    @staticmethod
    def event_key(event):
        obj = getattr(event, "message_obj", None)
        message_id = getattr(obj, "message_id", None)
        if not message_id:
            return None
        text = (event.get_message_str() or "").strip()
        operation = text.split(None, 1)[0].lstrip("/") if text.startswith("/") else "chat"
        return digest([event.get_platform_id(), str(event.get_self_id()), event.unified_msg_origin,
                       str(message_id), str(event.get_sender_id()), operation])

    async def prepare(self, event):
        if not self.ready:
            raise PolicyError("CID 策略服务尚未就绪")
        existing = get_binding(event)
        if existing and existing.get("request_id"):
            await self.policy.validate(existing, event)
            return existing
        owner, umo = self.manager._sender(event), self.manager._umo(event)
        if not owner or not umo:
            raise PolicyError("无法确认请求归属")
        # Serialize first-CID creation and platform-event admission for this entry.
        from .access import Identity
        identity = Identity.event(event)
        await self.access.require(identity)
        async with self._prepare_locks.setdefault(identity.key, asyncio.Lock()):
            key = self.event_key(event)
            if key and await self.repo.query("SELECT 1 FROM event_receipts WHERE event_key=?", (key,)):
                raise PolicyError("平台重复投递，本次操作已接收")
            state = await self.entries.for_request(event, identity)
            cid = state["cid"]
            profile = await self.repo.get(cid)
            await self.access.check_profile(profile, identity)
            self.policy.owned(profile, owner, umo)
            if profile.mode != "consult" and (error := self.manager.check_access(event)):
                raise PolicyError(error)
            if not profile.persona_id:
                persona = await self.context.persona_manager.get_default_persona_v3(umo)
                expected = profile.revision
                profile.persona_id = (persona or {}).get("name") or "default"
                profile.revision += 1
                await self.repo.replace(profile, expected)
            snapshot = await self.policy.freeze(profile, event)
            if not snapshot["provider_id"]:
                snapshot["provider_id"] = await self.context.get_current_chat_provider_id(umo)
            # Freeze actual persona content, not just its mutable identifier.
            pm = self.context.persona_manager
            persona = pm.get_persona_v3_by_id(profile.persona_id) if profile.persona_id else await pm.get_default_persona_v3(umo)
            if profile.persona_id and persona is None:
                raise PolicyError("CID 人设配置不可用")
            snapshot["persona_snapshot"] = copy.deepcopy(persona)
            snapshot["persona_revision"] = digest(persona)
            from astrbot.core.skills import SkillManager
            available = SkillManager().list_skills(active_only=True, runtime="local")
            snapshot["skills_snapshot"] = [as_skill(s) for s in sorted(available, key=lambda s: s.name) if s.name in profile.skill_allowlist]
            snapshot["skill_revision"] = digest(snapshot["skills_snapshot"])
            snapshot["capabilities_snapshot"] = self.capabilities.snapshot()
            # Persist the complete snapshot once before it becomes visible on the event.
            from .profiles import canonical
            await self.repo.query("UPDATE request_bindings SET snapshot=?,snapshot_hash=? WHERE request_id=?",
                                  (canonical(snapshot), digest(snapshot), snapshot["request_id"]))
            key = self.event_key(event)
            if key:
                def receive(conn):
                    if conn.execute("SELECT 1 FROM event_receipts WHERE event_key=?", (key,)).fetchone():
                        raise PolicyError("平台重复投递，本次操作已接收")
                    conn.execute("INSERT INTO event_receipts VALUES(?,?,?)", (key, snapshot["request_id"], time.time()))
                await self.repo.transaction(receive)
            event.set_extra(BINDING_EXTRA_KEY, snapshot)
            event.set_extra("_cid_operation_id", "op_" + snapshot["request_id"])
            event.set_extra("task_workspace_memory_isolated", not any(snapshot["memory_policy"].get(k) for k in ("read", "write", "learn")))
            event.set_extra("_cid_memory_policy", copy.deepcopy(snapshot["memory_policy"]))
            event.set_extra("enable_streaming", False)
            if snapshot["provider_id"]:
                event.set_extra("selected_provider", snapshot["provider_id"])
            await self.management.remember(profile)
            await self.refresh()
            return snapshot

    async def admit_management(self, event):
        key = self.event_key(event)
        if not key:
            return
        def receive(conn):
            if conn.execute("SELECT 1 FROM event_receipts WHERE event_key=?", (key,)).fetchone():
                raise PolicyError("平台重复投递，本次操作已接收")
            conn.execute("INSERT INTO event_receipts VALUES(?,?,?)", (key, "management-" + key, time.time()))
        await self.repo.transaction(receive)
        event.set_extra("_cid_operation_id", "op_" + key)

    @asynccontextmanager
    async def request_slot(self, event):
        snapshot = get_binding(event)
        await self.policy.validate(snapshot, event)
        request_id = snapshot["request_id"]
        async with self.state_locks.setdefault(snapshot["cid"], asyncio.Lock()):
            await self.policy.validate(snapshot, event)
            def admit(conn):
                from .access import Identity
                self.access.enforce(conn, Identity(**snapshot["identity"]), stage="request", mode=snapshot["mode"])
                if not self.manager.store.cid_quota(conn, snapshot["owner"]):
                    raise PolicyError("用户或全局请求队列已满")
                if conn.execute("UPDATE request_bindings SET status='queued' WHERE request_id=? AND status='bound'", (request_id,)).rowcount != 1:
                    raise PolicyError('请求已取消或结束')
            await self.repo.transaction(admit)
        self.events[request_id] = event
        self.request_tasks[request_id] = asyncio.current_task()
        try:
            async with self.scheduler.acquire(snapshot["principal"], snapshot["cid"], snapshot["mode"]):
                await self.policy.validate(snapshot, event)
                def start(conn):
                    if conn.execute("UPDATE request_bindings SET status='running' WHERE request_id=? AND status='queued'", (request_id,)).rowcount != 1:
                        raise PolicyError('请求已取消或结束')
                await self.repo.transaction(start)
                yield
        finally:
            self.events.pop(request_id, None)
            self.request_tasks.pop(request_id, None)
            await self.repo.query("UPDATE request_bindings SET status='completed' WHERE request_id=? AND status!='cancelled'", (request_id,))

    @staticmethod
    def check_idle(conn, cid):
        if conn.execute("SELECT 1 FROM request_bindings WHERE cid=? AND status IN ('queued','running')", (cid,)).fetchone():
            raise PolicyError("当前 CID 有活跃或排队请求")
        ws = conn.execute("SELECT id FROM workspaces WHERE conversation_id=?", (cid,)).fetchone()
        if ws:
            if conn.execute("SELECT 1 FROM native_executions WHERE workspace_id=? AND status IN ('running','background','cancel_requested','needs_reconciliation')", (ws["id"],)).fetchone():
                raise PolicyError("当前 CID 有本机执行")
            if conn.execute("SELECT 1 FROM runs WHERE workspace_id=? AND status IN ('queued','submitting','running','cancel_requested','needs_reconciliation')", (ws["id"],)).fetchone():
                raise PolicyError("当前 CID 有远端执行或待核对任务")

    async def ensure_idle(self, cid):
        await self.repo.transaction(lambda conn: self.check_idle(conn, cid))

    async def cancel(self, event, profile):
        queued = await self.repo.query("SELECT request_id FROM request_bindings WHERE cid=? AND status='queued'", (profile.cid,))
        await self.repo.query("UPDATE request_bindings SET status='cancelled' WHERE cid=? AND status IN ('queued','running')", (profile.cid,))
        for row in queued:
            task = self.request_tasks.get(row["request_id"])
            if task:
                task.cancel()
        for request_event in list(self.events.values()):
            frozen = get_binding(request_event)
            if frozen and frozen["cid"] == profile.cid:
                request_event.set_extra("agent_stop_requested", True)
                from astrbot.core.utils.active_event_registry import active_event_registry
                from astrbot.core.workspace_runtime import execution_key
                active_event_registry.request_agent_stop_all(execution_key(request_event), exclude=event)
        if profile.mode == "linux_local":
            facade = getattr(self.context, "_task_workspace_service", None)
            rows = await self.repo.query("SELECT id FROM native_executions WHERE workspace_id=? AND status IN ('running','background','cancel_requested')", (profile.workspace_id,))
            for row in rows:
                await facade.native.command(event, "cancel", row["id"])
        elif profile.mode == "windows_remote":
            runs = await self.manager.store.active_runs_for_workspace(profile.workspace_id)
            for run in runs:
                await self.manager.cancel(event, run.id)


def as_skill(skill):
    from pathlib import Path
    import hashlib
    item = {key: str(getattr(skill, key, "")) for key in ("name", "description", "path", "source_type", "plugin_name", "source_label")}
    path = Path(item["path"])
    item["content_hash"] = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ""
    return item
