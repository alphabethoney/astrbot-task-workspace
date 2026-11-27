"""Durable, member-scoped entry selection; legacy UMO caches are never authoritative."""
from __future__ import annotations

import asyncio
from dataclasses import asdict

from .access import Identity
from .profiles import PolicyError, StateConflict, canonical

STANDBY = "未进入会话，请先进入咨询或工作窗口。使用 /chat 或 /session new consult；/access me 查看权限。"


class EntryService:
    def __init__(self, runtime):
        self.runtime, self.repo = runtime, runtime.repo
        self.locks = {}
        self.generations = {}

    def lock(self, identity):
        return self.locks.setdefault(identity.key, asyncio.Lock())

    async def get(self, identity):
        rows = await self.repo.query("SELECT * FROM entry_states WHERE entry_key=?", (identity.key,))
        if rows:
            return rows[0]
        # An existing standby row always wins, including after cleanup failure/restart.
        await self.repo.query("INSERT OR IGNORE INTO entry_states VALUES(?,?,'standby','',0,0)",
                              (identity.key, canonical(asdict(identity))))
        return (await self.repo.query("SELECT * FROM entry_states WHERE entry_key=?", (identity.key,)))[0]

    async def migrate_private(self, identity):
        """Only a verified private selection may be adopted, once, under live authorization."""
        rows = await self.repo.query("SELECT 1 FROM entry_states WHERE entry_key=?", (identity.key,))
        if rows or identity.group_id:
            return
        cm = self.runtime.manager.cm
        read = getattr(cm, "legacy_selected_for_migration", cm.get_curr_conversation_id)
        cid = await read(identity.umo)
        profile = await self.repo.get(cid) if cid else None
        if not profile or profile.status != "active" or profile.owner_id != identity.user_id or profile.umo != identity.umo:
            return
        if profile.identity and profile.identity != asdict(identity):
            return
        if await self.runtime.access.decision(identity, profile.mode):
            return
        # UMO private recipient must equal the trusted sender; old group data is never adopted.
        if identity.umo.split(":", 2)[-1] != identity.user_id or ":FriendMessage:" not in identity.umo:
            return
        await self.adopt(profile, identity)
        await self.repo.query("INSERT OR IGNORE INTO entry_states VALUES(?,?,'attached',?,1,0)",
                              (identity.key, canonical(asdict(identity)), cid))

    async def adopt(self, profile, identity):
        if profile.identity:
            await self.runtime.access.check_profile(profile, identity)
            return
        if identity.group_id or profile.owner_id != identity.user_id or profile.umo != identity.umo:
            raise PolicyError("旧群历史保留待审核，不可认领")
        if ":FriendMessage:" not in identity.umo or identity.umo.split(":", 2)[-1] != identity.user_id:
            raise PolicyError("旧私聊归属无法核验")
        await self.runtime.access.require(identity, profile.mode)
        expected = profile.revision
        profile.identity = asdict(identity)
        profile.revision += 1
        await self.repo.replace(profile, expected)

    async def require_attached(self, identity):
        state = await self.get(identity)
        if state["state"] != "attached" or not state["cid"]:
            raise PolicyError(STANDBY)
        return state

    async def for_request(self, event, identity):
        """Attach addressed group requests without sharing another member's CID.

        Called with the runtime prepare lock held, in the same order as /exit.
        Help and other local controls never pass through this method.
        """
        async with self.lock(identity):
            state = await self.get(identity)
            generation = event.get_extra("_cid_ingress_generation")
            if generation is not None and generation != self.generations.get(identity.key, 0):
                raise StateConflict("入口已退出，请重新发送消息")
            expected_epoch = event.get_extra("_cid_delivery_epoch")
            if expected_epoch is not None and state["delivery_epoch"] != expected_epoch:
                raise StateConflict("入口已退出，请重新发送消息")
            if state["state"] == "attached" and state["cid"]:
                return state
            if not identity.group_id:
                raise PolicyError(STANDBY)
            from astrbot.core.message.components import At, Reply
            addressed = any(
                (isinstance(item, At) and str(item.qq) == str(event.get_self_id()))
                or (isinstance(item, Reply) and str(item.sender_id) == str(event.get_self_id()))
                for item in event.get_messages()
            )
            if not addressed or not (event.get_message_str() or "").strip():
                raise PolicyError("群内请 @机器人或回复机器人消息后发送咨询内容")
            await self.runtime.access.require(identity, "consult")
            rows = await self.repo.query("SELECT cid FROM entry_resume WHERE entry_key=?", (identity.key,))
            profile = await self.repo.get(rows[0]["cid"]) if rows else None
            if (profile and profile.identity == asdict(identity)
                    and profile.mode == "consult" and profile.status == "active"):
                await self.runtime.management.select(profile, event)
            else:
                await self.runtime.management.create(event)
            return await self.require_attached(identity)

    async def selected(self, event):
        return (await self.require_attached(Identity.event(event)))["cid"]

    async def attach(self, identity, profile, expected):
        await self.runtime.access.check_profile(profile, identity)
        if profile.status != "active":
            raise PolicyError("会话不可用")
        def commit(conn):
            self.runtime.access.require_sync(conn, identity, profile.mode)
            row = conn.execute("SELECT revision,status FROM conversation_profiles WHERE cid=?", (profile.cid,)).fetchone()
            if not row or row["revision"] != profile.revision or row["status"] != "active":
                raise StateConflict("会话已变化")
            if conn.execute("UPDATE entry_states SET state='attached',cid=?,revision=revision+1 WHERE entry_key=? AND revision=?",
                            (profile.cid, identity.key, expected)).rowcount != 1:
                raise StateConflict("入口已变化，请明确重试进入")
        await self.repo.transaction(commit)

    async def exit(self, event):
        identity = Identity.event(event)
        async with self.lock(identity):
            await self.get(identity)
            # Commit authority before touching any best-effort legacy selection cache.
            await self.repo.query("UPDATE entry_states SET state='standby',cid='',revision=revision+1,delivery_epoch=delivery_epoch+1 WHERE entry_key=? AND state!='standby'", (identity.key,))
        event.set_extra("_cid_local_response", True)
        guidance = ("下次 @机器人或回复机器人消息即可继续咨询。" if identity.group_id
                    else "未进入会话，仅支持帮助与权限查询。")
        return "已退出。" + guidance + "退出不会取消任务。\n" + canonical(await self.panel(identity))

    async def stop_replies(self, event):
        """Silent emergency exit: commit delivery authority before cancellation."""
        identity = Identity.event(event)
        # Invalidate events received before this exit even if the entry was
        # already standby and has not created a durable request binding yet.
        self.generations[identity.key] = self.generations.get(identity.key, 0) + 1
        async with self.runtime._prepare_locks.setdefault(identity.key, asyncio.Lock()), self.lock(identity):
            await self.get(identity)
            def commit(conn):
                rows = conn.execute(
                    "SELECT request_id,snapshot FROM request_bindings WHERE owner_id=? "
                    "AND status IN ('bound','queued','running')", (identity.user_id,)).fetchall()
                import json
                requests = [r['request_id'] for r in rows
                            if json.loads(r['snapshot']).get('identity') == asdict(identity)]
                for request_id in requests:
                    conn.execute("UPDATE request_bindings SET status='cancelled' WHERE request_id=?", (request_id,))
                # Repeated exits without outstanding work do not keep changing state.
                conn.execute("UPDATE entry_states SET state='standby',cid='',revision=revision+1,"
                             "delivery_epoch=delivery_epoch+1 WHERE entry_key=? AND (state!='standby' OR ?)",
                             (identity.key, bool(requests)))
                return requests
            requests = await self.repo.transaction(commit)
        for request_id in requests:
            active = self.runtime.events.get(request_id)
            if active is not None:
                active.set_extra('agent_stop_requested', True)
            task = self.runtime.request_tasks.get(request_id)
            if task is not None and task is not asyncio.current_task():
                task.cancel()
        event.set_extra('_cid_local_response', True)
        event._has_send_oper = True
        return len(requests)

    async def panel(self, identity):
        base, effective = await self.runtime.access.role(identity)
        state = await self.get(identity)
        profiles = [p for p in await self.repo.list(identity.user_id) if p.identity and Identity(**p.identity).principal == identity.principal]
        count = 0
        statuses = {}
        for p in profiles:
            rows = await self.repo.query("SELECT status,count(*) AS n FROM request_bindings WHERE cid=? AND status IN ('queued','running') GROUP BY status", (p.cid,))
            count += sum(row["n"] for row in rows)
            for row in rows:
                statuses[row["status"]] = statuses.get(row["status"], 0) + row["n"]
            if p.workspace_id:
                for table in ("runs", "native_executions"):
                    exclusion = " AND NOT (executor='native' AND runner_done=0 AND status='running')" if table == "native_executions" else ""
                    rows = await self.repo.query(f"SELECT status,count(*) AS n FROM {table} WHERE workspace_id=? AND status IN ('queued','submitting','running','background','cancel_requested','needs_reconciliation')" + exclusion + " GROUP BY status", (p.workspace_id,))
                    count += sum(row["n"] for row in rows)
                    for row in rows:
                        statuses[row["status"]] = statuses.get(row["status"], 0) + row["n"]
        profile = await self.repo.get(state["cid"]) if state["state"] == "attached" else None
        reason = await self.runtime.access.decision(identity)
        result = dict(role=base, effective_role=effective, entry_state=state["state"],
                    mode=profile.mode if profile and not reason else "无", unfinished_tasks=count,
                    restriction=reason, workspace_restriction=await self.runtime.access.decision(identity, "linux_local"),
                    message="未进入会话，仅支持帮助与权限查询" if state["state"] == "standby" else "已进入会话",
                    enter="/chat；/session new consult；/session switch <CID>")
        if state["state"] == "attached":
            result["execution_states"] = statuses
        elif identity.group_id:
            result["message"] = "@机器人或回复机器人消息即可咨询，无需先发送 /chat"
            result["enter"] = "@机器人或回复机器人消息；/chat 可手动恢复咨询"
        return result

    @staticmethod
    def local_action(text):
        words = text.strip().lstrip("/").split()
        if not words:
            return False
        root, sub = words[0], words[1] if len(words) > 1 else ""
        if root == "help":
            return True
        if root == "access":
            return True  # AccessService rejects unauthorized/unknown actions locally.
        if root not in ("chat", "task", "session", "会话"):
            return False
        if sub in ("help", "?") or (not sub and root in ("task", "session", "会话")):
            return True
        if sub == "exit":
            return len(words) == 2
        if root == "chat" and not sub:
            return True
        if sub == "switch":
            return len(words) == 3
        if sub == "new":
            return root != "task" or (len(words) >= 4 and words[2] in ("linux", "windows"))
        return False

    @staticmethod
    def handler_allowed(event, handler):
        """Do not even evaluate unreviewed passive filters or command handlers."""
        module = handler.handler_module_path
        if module.endswith("astrbot_plugin_task_workspace.main"):
            return True
        if module == "astrbot.builtin_stars.builtin_commands.main":
            words = (event.get_message_str() or "").strip().lstrip("/").split()
            return bool(words and words[0] in {"help", "sid", "new", "reset", "stop", "provider", "set", "unset"})
        if event.get_extra("_cid_local_response", False):
            return False
        if module.endswith("astrbot_plugin_livingmemory.main"):
            return handler.handler_name == "handle_all_group_messages"
        return module.endswith(("astrbot_plugin_math_render.main", "astrbot_plugin_bridge_server.main"))

    async def ingress(self, event):
        identity = Identity.event(event)
        event.set_extra("_cid_ingress_generation", self.generations.get(identity.key, 0))
        text = (event.get_message_str() or "").strip()
        local = self.local_action(text)
        words = text.lstrip("/").split()
        sub = words[1] if len(words) > 1 else ""
        entering = local and (sub in ("new", "switch") or words == ["chat"])
        # Help, self inspection and exit remain available after admission is revoked.
        # Creation/switch and every ordinary request still require live admission.
        if not local or entering:
            await self.runtime.access.require(identity)
        async with self.lock(identity):
            if not local or entering:
                await self.migrate_private(identity)
            state = await self.get(identity)
        event.set_extra("_cid_delivery_identity", asdict(identity))
        event.set_extra("_cid_delivery_epoch", state["delivery_epoch"])
        if local:
            event.set_extra("_cid_local_response", True)
            event.set_extra("_cid_entry_response", entering)
            event.set_extra("task_workspace_memory_isolated", True)
            await self.runtime.admit_management(event)
            return
        if state["state"] != "attached" and not identity.group_id:
            event.set_extra("_cid_local_response", True)
            raise PolicyError(STANDBY)
        # Only reviewed command handlers may run with an application identity.
        words = text.lstrip("/").split()
        root = words[0] if words else ""
        native = {"new", "reset", "stop", "provider", "set", "unset", "sid"}
        application = {"task", "chat", "session", "会话", "access"}
        render = {
            "lateximg", "latex2img", "exprimg", "expr2img", "公式渲染", "latex渲染",
            "表达式渲染", "公式转图", "mathsolveimg", "解答渲染", "数学出图", "题目出图",
            "plot", "mathplot", "functionplot", "函数绘图", "绘图",
            "plot3d", "surfaceplot", "三维绘图", "曲面绘图", "plot3dm", "plot3dmultiple",
            "多曲面绘图", "三维多曲面", "spherical", "spherical3d", "球坐标绘图", "球坐标曲面",
            "implicit3d", "implicit3D", "三维隐式", "隐式曲面", "polar", "polarplot", "极坐标绘图",
            "parametric", "paramplot", "参数绘图", "vector2d", "vectorfield", "向量场",
            "vector3d", "三维向量", "空间向量", "parametric3d", "param3d", "三维参数曲线",
        }
        legacy = {"wg", "wc", "wl", "ww", "wx", "wd", "nt", "switch", "tasks", "close", "rename"}
        if root in legacy:
            await self.runtime.access.require(identity, "windows_remote")
        if (text.startswith("/") or event.get_extra("_cid_command_prefix", False)) and root not in native | application | render | legacy:
            raise PolicyError("该插件命令未接入应用权限审核")
        await self.runtime.prepare(event)

    async def can_send(self, event):
        if event.get_extra("_cid_local_response", False):
            if not event.get_extra("_cid_entry_response", False):
                return True
            identity = Identity.event(event)
            if await self.runtime.access.decision(identity):
                return False
            state = await self.get(identity)
            return state["delivery_epoch"] == event.get_extra("_cid_delivery_epoch")
        from .binding import get_binding
        frozen = get_binding(event)
        if not frozen or not frozen.get("identity"):
            return False
        try:
            await self.runtime.policy.validate(frozen, event, allow_completed=True)
            state = await self.get(Identity(**frozen["identity"]))
            return state["state"] == "attached" and state["delivery_epoch"] == frozen["delivery_epoch"]
        except PolicyError:
            return False
