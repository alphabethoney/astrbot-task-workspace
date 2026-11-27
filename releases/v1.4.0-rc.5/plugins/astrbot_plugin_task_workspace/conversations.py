"""Shared conversation management protocol for commands and dashboard adapters."""
from __future__ import annotations

import asyncio
import copy
import json
import time
import uuid
from dataclasses import asdict

from .profiles import ConversationProfile, PolicyError, ProfileRepository, StateConflict, canonical, digest
from .help_guidance import help_text, group_help_text
from .access import Identity
from dataclasses import asdict


class ConversationService:
    FIELDS = {"action", "target_cid", "arguments", "expected_revision", "operation_id"}
    ARGUMENTS = {
        "create": {"title", "mode"}, "rename": {"title"}, "archive": set(),
        "restore": set(), "switch": set(), "provider": {"provider_id"},
        "persona": {"persona_id"}, "skills": {"skill_allowlist"},
        "tools": {"allowed_tools"}, "memory": {"read", "write", "learn", "scope"},
        "set": {"key", "value"}, "unset": {"key"}, "reset": set(), "cancel": set(),
        "delete": {"confirm"},
    }

    def __init__(self, runtime):
        self.runtime = runtime
        self.repo = runtime.repo
        self.manager = runtime.manager
        self._selection_locks = {}
        from pathlib import Path
        from .help_image import HelpImageRenderer
        self.help_images = HelpImageRenderer(Path(self.manager.store.db_path).parent / 'help_images')

    help_text = staticmethod(help_text)
    group_help_text = staticmethod(group_help_text)

    async def help_result(self, text, scope='help'):
        return await self.help_images.result(text, scope)

    async def resolve(self, event, key, mode=None):
        identity = Identity.event(event)
        await self.runtime.access.require(identity)
        profiles = await self.repo.list(self.manager._sender(event), self.manager._umo(event))
        profiles = [p for p in profiles if p.identity == asdict(identity) or (not p.identity and not identity.group_id)]
        if mode:
            profiles = [p for p in profiles if p.mode == mode]
        exact = [p for p in profiles if p.cid == key]
        matches = exact or [p for p in profiles if key and p.cid.startswith(key)]
        if len(matches) != 1:
            raise PolicyError("ID 不存在、无权访问或前缀不唯一")
        return matches[0]

    async def current(self, event):
        from .binding import get_binding
        frozen = get_binding(event)
        cid = frozen.get("cid") if frozen and frozen.get("request_id") else await self.runtime.entries.selected(event)
        return self.runtime.policy.owned(await self.repo.get(cid), self.manager._sender(event), event.unified_msg_origin)

    async def create(self, event, title="咨询", mode="consult"):
        identity = Identity.event(event)
        await self.runtime.access.require(identity, mode)
        state = await self.runtime.entries.get(identity)
        if mode != "consult":
            if error := self.manager.check_access(event):
                raise PolicyError(error)
            ws = await self.manager.create_workspace(event, title, mode)
            return await self.repo.get(ws.conversation_id)
        owner, umo = self.manager._sender(event), self.manager._umo(event)
        if not owner or not umo:
            raise PolicyError("无法确认会话归属")
        from astrbot.core.cid_runtime import conversation_create
        with conversation_create(identity, mode):
            cid = await self.manager.cm.new_conversation(umo, event.get_platform_id(), title=title)
        settings = self.runtime.settings
        profile = ConversationProfile(cid=cid, umo=umo, owner_id=owner, identity=asdict(identity), title=title,
                                      persona_id=settings.get("consult_persona", ""),
                                      skill_allowlist=list(settings.get("consult_skills", [])))
        # Query tools must be reviewed individually. Empty is the secure default.
        profile.tool_policy = {"allowed_tools": self.runtime.default_tools("consult", group=bool(identity.group_id))}
        await self.repo.create(profile)
        await self.runtime.entries.attach(identity, profile, state["revision"])
        await self.remember(profile)
        return profile

    async def remember(self, profile):
        if profile.mode == "consult":
            if profile.identity:
                await self.repo.query("INSERT OR REPLACE INTO entry_resume VALUES(?,?)", (Identity(**profile.identity).key, profile.cid))
            await self.repo.query("INSERT OR REPLACE INTO conversation_selections VALUES(?,?,?)",
                                  (profile.owner_id, profile.umo, profile.cid))

    async def select(self, profile, event):
        self.runtime.policy.owned(profile, self.manager._sender(event), event.unified_msg_origin)
        identity = Identity.event(event)
        state = await self.runtime.entries.get(identity)
        await self.runtime.entries.adopt(profile, identity)
        await self.runtime.access.check_profile(profile, identity)
        if profile.status != "active":
            raise PolicyError("会话已归档，请先恢复")
        await self.runtime.entries.attach(identity, profile, state["revision"])
        await self.remember(profile)
        await self.runtime.refresh()
        return {"cid": profile.cid, "title": profile.title, "mode": profile.mode}

    async def execute(self, event, operation, *, source="command"):
        if not isinstance(operation, dict) or set(operation) != self.FIELDS:
            raise PolicyError("管理协议字段缺失或包含未知字段")
        identity = Identity.event(event)
        await self.runtime.access.require(identity)
        action, args = operation["action"], operation["arguments"]
        if not isinstance(action, str) or action not in self.ARGUMENTS or not isinstance(args, dict) or set(args) - self.ARGUMENTS[action]:
            raise PolicyError("不支持的管理动作或参数")
        if not isinstance(operation["target_cid"], str) or len(operation["target_cid"]) > 200:
            raise PolicyError("目标 CID 参数无效")
        if source not in ("command", "dashboard", "model"):
            raise PolicyError("不支持的调用来源")
        if source == "dashboard" and action in ("create", "switch"):
            raise PolicyError("聊天入口状态仅由本人明确进入命令变更")
        if source == "model" and action not in ("rename",):
            raise PolicyError("模型未获授权执行该管理操作")
        if action in ("tools",) and (source == "model" or self.manager.check_access(event)):
            raise PolicyError("权限修改仅限明确的管理员入口")
        owner, umo = self.manager._sender(event), self.manager._umo(event)
        if not owner or not umo or not isinstance(operation["operation_id"], str) or not 1 <= len(operation["operation_id"]) <= 200:
            raise PolicyError("管理操作缺少身份或幂等编号")
        if source != "dashboard" and action not in ("create", "switch"):
            previous_delete = (await self.repo.query("SELECT 1 FROM management_operations WHERE operation_id=?", (operation["operation_id"],))) if action == "delete" else []
            if not previous_delete:
                await self.runtime.entries.require_attached(identity)
        if operation["target_cid"]:
            prior_profile = self.runtime.policy.owned(await self.repo.get(operation["target_cid"]), owner, umo)
            if not prior_profile.identity and action == "switch":
                await self.runtime.entries.adopt(prior_profile, identity)
                operation = {**operation, "expected_revision": prior_profile.revision}
            await self.runtime.access.check_profile(prior_profile, identity)
        normalized = digest([identity.key, source, operation])
        op_id = operation["operation_id"]
        target = operation["target_cid"]
        def reserve(conn):
            row = conn.execute("SELECT * FROM management_operations WHERE operation_id=?", (op_id,)).fetchone()
            if row:
                if row["owner_id"] != owner or row["arguments_hash"] != normalized:
                    raise PolicyError("相同 operation_id 携带不同参数")
                if row["status"] == "completed":
                    return json.loads(row["result"])
                if action == 'delete':
                    pending = ProfileRepository.decode(conn.execute(
                        'SELECT payload FROM conversation_profiles WHERE cid=?', (target,)).fetchone())
                    if (pending and pending.status == 'deleting'
                            and pending.variables.get('_deletion_operation') == op_id):
                        return None  # Resume this exact confirmed deletion; never replay another action.
                raise StateConflict("操作正在处理或结果待核对，请勿重新提交")
            conn.execute("INSERT INTO management_operations VALUES(?,?,?,?,?,?,?)",
                         (op_id, owner, target, normalized, "planned", None, time.time()))
        previous = await self.repo.transaction(reserve)
        if previous is not None:
            if action == 'delete':
                event.set_extra('_cid_local_response', True)
                event.set_extra('_cid_entry_response', False)
            return previous
        try:
            async with self.runtime.entries.lock(identity):
                if action == "create":
                    result = await self._apply(event, action, target, args, operation["expected_revision"], op_id)
                else:
                    async with self.runtime.state_locks.setdefault(target, asyncio.Lock()):
                        result = await self._apply(event, action, target, args, operation["expected_revision"], op_id)
        except BaseException:
            # An interrupted cross-database operation is never replayed automatically.
            await self.repo.query("UPDATE management_operations SET status='unknown' WHERE operation_id=? AND status!='completed'", (op_id,))
            raise
        await self.repo.query("UPDATE management_operations SET status='completed',result=? WHERE operation_id=?", (canonical(result), op_id))
        await self.runtime.refresh()
        if action == 'delete':
            # The confirmation contains no history. Its own CID has been tombstoned,
            # so acknowledge it as local control after the authoritative commit.
            event.set_extra('_cid_local_response', True)
            event.set_extra('_cid_entry_response', False)
        return result

    async def _apply(self, event, action, target, args, expected, op_id):
        if action == "create":
            if target or expected is not None or not isinstance(args.get("title", "咨询"), str):
                raise PolicyError("创建参数无效")
            if not 1 <= len(args.get("title", "咨询").strip()) <= 200:
                raise PolicyError("标题必须为 1 至 200 字符")
            mode = args.get("mode", "consult")
            if mode not in ("consult", "linux_local", "windows_remote"):
                raise PolicyError("未知模式")
            profile = await self.create(event, args.get("title", "咨询"), mode)
            return {"cid": profile.cid, "title": profile.title, "mode": profile.mode}
        profile = self.runtime.policy.owned(await self.repo.get(target), self.manager._sender(event), event.unified_msg_origin)
        await self.runtime.access.check_profile(profile, Identity.event(event))
        if profile.status == 'deleting' and action == 'delete' and profile.variables.get('_deletion_operation') == op_id:
            if args.get('confirm') is not True or type(expected) is not int or expected + 1 != profile.revision:
                raise StateConflict('删除操作版本不匹配')
            if profile.mode != 'consult' and (error := self.manager.check_access(event)):
                raise PolicyError(error)
            return await self._finish_deletion(profile, op_id)
        if profile.status in ('deleted', 'deleting'):
            raise PolicyError('会话已删除或正在删除')
        if not isinstance(expected, int) or isinstance(expected, bool) or expected != profile.revision:
            raise StateConflict("状态已变化，请重新读取后操作")
        if profile.mode != "consult" and (error := self.manager.check_access(event)):
            raise PolicyError(error)
        if action == 'delete':
            if args.get('confirm') is not True:
                raise PolicyError('删除需要 confirm=true；命令使用 /session delete <CID> --confirm')
            updated = copy.deepcopy(profile)
            updated.status = 'deleting'
            updated.revision += 1
            updated.revocation_revision += 1
            updated.variables = {'_deletion_operation': op_id}
            def mark(conn):
                self.runtime.access.require_sync(conn, Identity.event(event), profile.mode)
                self.runtime.check_idle(conn, target)
                if conn.execute(
                    'UPDATE conversation_profiles SET status=?,revision=?,payload=? WHERE cid=? AND revision=?',
                    ('deleting', updated.revision, canonical(asdict(updated)), target, expected),
                ).rowcount != 1:
                    raise StateConflict('状态已变化，请重新读取后操作')
                conn.execute("UPDATE entry_states SET state='standby',cid='',revision=revision+1,delivery_epoch=delivery_epoch+1 WHERE cid=?", (target,))
                conn.execute('DELETE FROM private_cache WHERE cid=?', (target,))
                if profile.workspace_id:
                    conn.execute('UPDATE workspaces SET archived=1 WHERE id=?', (profile.workspace_id,))
            await self.repo.transaction(mark)
            return await self._finish_deletion(updated, op_id)
        if action == "switch":
            return await self.select(profile, event)
        if action == "cancel":
            await self.runtime.cancel(event, profile)
            return {"cid": target, "status": "cancel_requested"}
        if profile.status != "active" and action != "restore":
            raise PolicyError("会话已归档")
        updated = copy.deepcopy(profile)
        if action == "rename":
            title = args.get("title")
            if not isinstance(title, str) or not title.strip() or len(title) > 200:
                raise PolicyError("标题必须为 1 至 200 字符")
            updated.title = title.strip()
        elif action in ("archive", "restore"):
            updated.status = "archived" if action == "archive" else "active"
        elif action == "provider":
            provider_id = args.get("provider_id")
            if not isinstance(provider_id, str) or (provider_id and self.runtime.context.get_provider_by_id(provider_id) is None):
                raise PolicyError("模型配置不可用")
            if profile.mode == "consult" and provider_id and provider_id not in self.runtime.settings.get("consult_providers", []):
                raise PolicyError("模型不在本人许可集合中")
            updated.provider_id = provider_id
        elif action == "persona":
            persona_id = args.get("persona_id")
            if not isinstance(persona_id, str):
                raise PolicyError("人设参数无效")
            if profile.mode == "consult" and persona_id and persona_id not in self.runtime.settings.get("consult_personas", []):
                raise PolicyError("人设不在本人许可集合中")
            if persona_id:
                persona = self.runtime.context.persona_manager.get_persona_v3_by_id(persona_id)
                if not persona:
                    raise PolicyError("人设不可用")
            updated.persona_id = persona_id
            updated.persona_revision = str(int(profile.persona_revision) + 1)
        elif action == "skills":
            skills = args.get("skill_allowlist")
            if not isinstance(skills, list) or len(skills) > 128 or not all(isinstance(s, str) and 1 <= len(s) <= 200 for s in skills):
                raise PolicyError("技能白名单参数无效")
            from astrbot.core.skills.skill_manager import SkillManager
            available = {s.name for s in SkillManager().list_skills(active_only=True, runtime="local")}
            if set(skills) - available:
                raise PolicyError("技能不存在或不可用")
            if source_daily_skill(skills, profile.mode, self.runtime.settings):
                raise PolicyError("工作窗口禁止日常蒸馏技能")
            if profile.mode == "consult" and set(skills) - set(self.runtime.settings.get("consult_skills", [])):
                raise PolicyError("技能不在本人许可集合中")
            updated.skill_allowlist = sorted(set(skills))
            updated.skill_revision = str(int(profile.skill_revision) + 1)
            updated.revocation_revision += bool(set(profile.skill_allowlist) - set(skills))
        elif action == "tools":
            tools = args.get("allowed_tools")
            if not isinstance(tools, list) or len(tools) > 32 or not all(isinstance(t, str) for t in tools):
                raise PolicyError("工具白名单参数无效")
            from .window_policy import LINUX_TOOLS
            from .capabilities import AUXILIARY_TOOLS, LINUX_AUXILIARY_TOOLS
            ceiling = (LINUX_TOOLS | LINUX_AUXILIARY_TOOLS) if profile.mode == "linux_local" else AUXILIARY_TOOLS
            if set(tools) - set(ceiling):
                raise PolicyError("工具超出该模式审核范围")
            updated.tool_policy = {"allowed_tools": sorted(set(tools))}
            updated.policy_revision += 1
            updated.revocation_revision += bool(set(profile.tool_policy["allowed_tools"]) - set(tools))
        elif action == "memory":
            memory = {**profile.memory_policy, **args}
            if any(not isinstance(memory.get(k), bool) for k in ("read", "write", "learn")) or memory.get("scope") not in ("personal", "none", "isolated"):
                raise PolicyError("记忆策略参数无效")
            if profile.mode != "consult" and any(memory[k] for k in ("read", "write", "learn")):
                raise PolicyError("工作窗口隔离日常记忆和学习")
            if memory["learn"]:
                raise PolicyError("自学习后台尚未支持带 CID 来源的样本审计，保持关闭")
            updated.memory_policy = memory
            updated.revocation_revision += 1
        elif action in ("set", "unset"):
            key = args.get("key")
            if not isinstance(key, str) or not key or len(key) > 100:
                raise PolicyError("变量名无效")
            if action == "set":
                if not isinstance(args.get("value"), str) or len(args["value"]) > 4096:
                    raise PolicyError("变量值必须为字符串")
                updated.variables[key] = args["value"]
            else:
                updated.variables.pop(key, None)
        elif action == "reset":
            await self.runtime.ensure_idle(target)
            from astrbot.core.cid_runtime import conversation_write
            with conversation_write(profile.umo, target):
                await self.manager.cm.update_conversation(profile.umo, target, history=[])
        else:
            raise PolicyError("未实现的动作")
        updated.revision += 1
        if action in ("rename", "persona"):
            from astrbot.core.cid_runtime import conversation_write
            with conversation_write(profile.umo, target):
                await self.manager.cm.update_conversation(profile.umo, target,
                    title=updated.title if action == "rename" else None,
                    persona_id=updated.persona_id if action == "persona" else None)
        def commit(conn):
            self.runtime.access.require_sync(conn, Identity.event(event), profile.mode)
            row = conn.execute("SELECT revision FROM conversation_profiles WHERE cid=?", (target,)).fetchone()
            if not row or row["revision"] != expected:
                raise StateConflict("状态已变化，请重新读取后操作")
            if action in ("archive", "reset"):
                self.runtime.check_idle(conn, target)
            conn.execute("UPDATE conversation_profiles SET revision=?,status=?,payload=? WHERE cid=? AND revision=?",
                         (updated.revision, updated.status, canonical(asdict(updated)), target, expected))
            if profile.workspace_id:
                conn.execute("UPDATE workspaces SET title=?,archived=?,persona=? WHERE id=?",
                             (updated.title, int(updated.status == "archived"), updated.persona_id, profile.workspace_id))
            conn.execute("DELETE FROM private_cache WHERE cid=?", (target,))
            if action == "reset":
                conn.execute("DELETE FROM context_states WHERE cid=?", (target,))
                conn.execute("DELETE FROM context_materials WHERE cid=?", (target,))
            result = {"cid": target, "revision": updated.revision, "status": updated.status}
            conn.execute("UPDATE management_operations SET status='completed',result=? WHERE operation_id=?", (canonical(result), op_id))
            return result
        return await self.repo.transaction(commit)

    async def _finish_deletion(self, profile, op_id):
        """Revoke first, delete core history, then atomically record a tombstone.

        A crash between the two databases leaves 'deleting', which startup can
        finish idempotently. It never switches a different selected conversation.
        """
        await self.runtime.access.check_profile(profile)
        await self.runtime.ensure_idle(profile.cid)
        from astrbot.core.cid_runtime import conversation_delete
        with conversation_delete(profile.umo, profile.cid):
            await self.manager.cm.delete_conversation(profile.umo, profile.cid)
        tombstone = ConversationProfile(
            cid=profile.cid, umo=profile.umo, owner_id=profile.owner_id, mode=profile.mode,
            title='[已删除]', workspace_id=profile.workspace_id, status='deleted',
            revision=profile.revision + 1, revocation_revision=profile.revocation_revision,
            created_ts=profile.created_ts, identity=profile.identity,
            memory_policy={'read': False, 'write': False, 'learn': False, 'scope': 'none'})
        result = {'cid': profile.cid, 'revision': tombstone.revision, 'status': 'deleted'}
        def finish(conn):
            self.runtime.access.require_sync(conn, Identity(**profile.identity), profile.mode)
            row = conn.execute('SELECT status FROM conversation_profiles WHERE cid=?', (profile.cid,)).fetchone()
            if not row or row['status'] != 'deleting':
                raise StateConflict('删除状态已变化')
            conn.execute('UPDATE conversation_profiles SET status=?,revision=?,payload=? WHERE cid=?',
                         ('deleted', tombstone.revision, canonical(asdict(tombstone)), profile.cid))
            for table in ('private_cache', 'context_states', 'context_materials'):
                conn.execute(f'DELETE FROM {table} WHERE cid=?', (profile.cid,))
            conn.execute('DELETE FROM conversation_selections WHERE cid=?', (profile.cid,))
            conn.execute('DELETE FROM entry_resume WHERE cid=?', (profile.cid,))
            conn.execute("UPDATE request_bindings SET snapshot='{}',status='cancelled' WHERE cid=?", (profile.cid,))
            if profile.workspace_id:
                conn.execute("UPDATE workspaces SET archived=1,title='[已删除]' WHERE id=?", (profile.workspace_id,))
                conn.execute('DELETE FROM pending_requirements WHERE workspace_id=?', (profile.workspace_id,))
            conn.execute("UPDATE management_operations SET status='completed',result=? WHERE operation_id=?",
                         (canonical(result), op_id))
        await self.repo.transaction(finish)
        return result

    async def recover_deletions(self):
        rows = await self.repo.query("SELECT payload FROM conversation_profiles WHERE status='deleting'")
        for row in rows:
            profile = self.repo.decode(row)
            op_id = profile.variables.get('_deletion_operation')
            if not op_id:
                raise PolicyError('删除恢复缺少操作编号，需要人工核对')
            await self._finish_deletion(profile, op_id)
        if rows:
            await self.runtime.refresh()

    async def command(self, event, sub, rest, *, scope="chat"):
        sub, rest = sub.strip().lower(), rest.strip()
        identity = Identity.event(event)
        if sub == "exit" and not rest:
            return await self.runtime.entries.exit(event)
        if sub in ('help', '?') or (not sub and scope == 'session'):
            return help_text(scope, rest)
        await self.runtime.access.require(identity)
        if not self.runtime.entries.local_action("/" + scope + " " + sub + " " + rest):
            await self.runtime.entries.require_attached(identity)
        if sub == "manage":
            try:
                operation = json.loads(rest)
            except (ValueError, TypeError):
                raise PolicyError("manage 后须提供完整管理协议 JSON；/session help manage 查看示例") from None
            return canonical(await self.execute(event, operation))
        mode = 'consult' if scope == 'chat' else None
        if sub == 'list':
            tokens = rest.split()
            include_archived = 'all' in tokens
            modes = {'consult': 'consult', 'linux': 'linux_local', 'windows': 'windows_remote'}
            filters = [t for t in tokens if t != 'all']
            if len(tokens) > 2 or len(filters) > 1 or (filters and (scope != 'session' or filters[0] not in modes)):
                raise PolicyError('用法：/chat list [all] 或 /session list [all|consult|linux|windows] [all]')
            selected_mode = modes[filters[0]] if filters else mode
            profiles = [p for p in await self.repo.list(self.manager._sender(event), event.unified_msg_origin, include_archived)
                        if p.identity == asdict(identity) and (not selected_mode or p.mode == selected_mode)]
            current = await self.runtime.entries.selected(event)
            def line(profile):
                length = min(8, len(profile.cid))
                while length < len(profile.cid) and any(p.cid != profile.cid and p.cid.startswith(profile.cid[:length]) for p in profiles):
                    length += 1
                label = {'consult': '咨询', 'linux_local': 'Linux', 'windows_remote': 'Windows'}[profile.mode]
                return f"{profile.cid[:length]} [{label}] {profile.title}" + ('（当前）' if profile.cid == current else '') + ('（已归档）' if profile.status == 'archived' else '')
            return ('咨询窗口：' if scope == 'chat' else '会话列表（CID）：') + "\n" + ('\n'.join(line(p) for p in profiles) or '暂无')
        if not sub:
            rows = await self.repo.query("SELECT cid FROM entry_resume WHERE entry_key=?", (identity.key,))
            profile = await self.repo.get(rows[0]["cid"]) if rows else None
            if profile and profile.identity == asdict(identity) and profile.mode == "consult" and profile.status == "active":
                return canonical(await self.execute(event, {
                    'action': 'switch', 'target_cid': profile.cid, 'arguments': {},
                    'expected_revision': profile.revision,
                    'operation_id': event.get_extra('_cid_operation_id') or 'op_' + uuid.uuid4().hex}))
            sub = "new"
        if sub in ('info', 'usage'):
            p = await self.resolve(event, rest, mode) if rest else await self.current(event)
            if p.mode != 'consult' and (error := self.manager.check_access(event)):
                raise PolicyError(error)
            if sub == 'usage':
                return "本 CID 用量账本（null=未知；费用为配置单价估算）：\n" + canonical(await self.runtime.usage.summary(p))
            states = await self.repo.query("SELECT epoch,summary_revision FROM context_states WHERE cid=?", (p.cid,))
            overview = await self.runtime.capabilities.overview(p)
            panel = canonical(await self.runtime.entries.panel(identity))
            return panel + "\n" + f"{p.title} · {p.cid}\n模式：{p.mode}；状态：{p.status}；人设：{p.persona_id or '默认'}；模型：{p.provider_id or '默认'}\n记忆：{canonical(p.memory_policy)}\n策略版本：{p.revision}；上下文：{canonical(states[0]) if states else '尚未生成摘要'}\n{overview}\n/session help：管理指导；/session help delete：删除说明"
        action = {"new": "create"}.get(sub, sub)
        allowed = {'create', 'switch', 'rename', 'archive', 'restore', 'delete'}
        if scope == 'session':
            allowed |= {'provider', 'persona', 'skills', 'tools', 'memory', 'reset', 'cancel'}
        if action not in allowed:
            return help_text(scope)
        if action == 'create':
            creation_mode = 'consult'
            title = rest
            first, _, remainder = rest.partition(' ')
            if scope == 'session' and first in ('consult', 'linux', 'windows'):
                creation_mode = {'consult':'consult', 'linux':'linux_local', 'windows':'windows_remote'}[first]
                title = remainder.strip()
            target, expected, args = '', None, {'title': title or '新会话', 'mode': creation_mode}
        else:
            key, _, value = rest.partition(' ')
            p = await self.resolve(event, key, mode)
            target, expected, args = p.cid, p.revision, {}
            value = value.strip()
            if action == 'delete':
                if p.mode != 'consult' and (error := self.manager.check_access(event)):
                    raise PolicyError(error)
                if not value:
                    return (f'将删除会话「{p.title}」 · {p.cid}\n历史、摘要、私人缓存会清理，不能恢复；'
                            '执行记录／产物、长期记忆、费用审计与备份保留。活跃或待核对任务期间拒绝删除。\n'
                            f'确认命令：/{scope} delete {p.cid} --confirm')
                if value != '--confirm':
                    raise PolicyError('用法：/' + scope + ' delete <CID> [--confirm]')
                args = {'confirm': True}
            elif action == 'rename':
                args = {'title': value}
            elif action in ('provider', 'persona'):
                if not value:
                    raise PolicyError(help_text(scope, action))
                args = {action + '_id': '' if value == 'default' else value}
            elif action in ('skills', 'tools', 'memory'):
                try:
                    payload = json.loads(value)
                except ValueError:
                    raise PolicyError(help_text(scope, action)) from None
                args = {('skill_allowlist' if action == 'skills' else 'allowed_tools'): payload} if action != 'memory' else payload
            elif value:
                raise PolicyError('该操作不接受额外参数；/' + scope + ' help ' + sub)
        op_id = event.get_extra('_cid_operation_id') or 'op_' + uuid.uuid4().hex
        result = await self.execute(event, dict(action=action, target_cid=target, arguments=args,
                                               expected_revision=expected, operation_id=op_id))
        if action == 'delete':
            return '已删除会话 ' + target + '。历史、摘要和私人缓存已清理；执行记录／产物、长期记忆及审计保留。'
        return canonical(result)


def source_daily_skill(skills, mode, settings):
    return mode != "consult" and bool(set(skills) & set(settings.get("daily_skills", [])))
