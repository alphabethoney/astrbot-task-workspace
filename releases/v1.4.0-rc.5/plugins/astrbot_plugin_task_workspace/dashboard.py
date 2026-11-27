"""Dashboard identity maps are host configuration, never caller supplied owners."""
from __future__ import annotations

import json
import re
import time
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

from .access import Identity
from .profiles import PolicyError, canonical


def redact(value):
    if isinstance(value, dict):
        return {k: ('[REDACTED]' if re.search(r'token|secret|password|credential|api.?key|authorization|cookie', k, re.I)
                    else redact(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    if isinstance(value, str):
        return re.sub(r'(?i)((?:api[_-]?key|password|secret|token|authorization)\s*[:=]\s*)[^\s,;]+', r'\1[REDACTED]', value)
    return value


class DashboardAdapter:
    def __init__(self, runtime):
        self.runtime = runtime

    def identity(self):
        from astrbot.core.cid_runtime import DASHBOARD_ACTOR
        actor = DASHBOARD_ACTOR.get()
        if not actor or 'data' not in actor.scopes:
            raise PolicyError('缺少已认证的 Dashboard data 身份')
        mapping = self.runtime.access.settings.get('dashboard_identities', {}).get(actor.username)
        if not isinstance(mapping, dict) or set(mapping) != {'platform','bot','user_id','umo','group_id'}:
            raise PolicyError('Dashboard 身份未显式映射至应用身份')
        identity = Identity(**mapping)
        if not all((identity.platform, identity.bot, identity.user_id, identity.umo)):
            raise PolicyError('Dashboard 映射身份不完整')
        return actor, identity

    async def authorize(self, profile):
        actor, identity = self.identity()
        if not profile:
            raise PolicyError('会话不存在或无权访问')
        await self.runtime.access.check_profile(profile, identity)
        return actor

    async def profiles(self):
        _, identity = self.identity()
        await self.runtime.access.require(identity)
        return [p for p in await self.runtime.repo.list(identity.user_id, identity.umo)
                if p.identity == asdict(identity)]

    async def execute(self, operation):
        actor, identity = self.identity()
        await self.runtime.access.require(identity)
        if not isinstance(operation, dict):
            raise PolicyError('管理协议必须为对象')
        # A mapping represents this actual identity, never a scope administrator's targets.
        extras = {}
        event = SimpleNamespace(
            unified_msg_origin=identity.umo, role='member',
            get_sender_id=lambda: identity.user_id, get_self_id=lambda: identity.bot,
            get_platform_id=lambda: identity.platform, get_group_id=lambda: identity.group_id,
            get_extra=lambda key, default=None: extras.get(key, default),
            set_extra=lambda key, value: extras.__setitem__(key, value),
            is_private_chat=lambda: not identity.group_id, is_admin=lambda: False)
        return await self.runtime.management.execute(event, operation, source='dashboard')

    async def access_me(self):
        _, identity = self.identity()
        # No trusted chat entry was presented by this request. Do not load its selection.
        base, effective = await self.runtime.access.role(identity)
        return dict(role=base, effective_role=effective, entry_state=None,
                    restriction=await self.runtime.access.decision(identity),
                    revision=await self.runtime.access.revision())

    async def content_read(self, payload):
        actor, identity = self.identity()
        await self.runtime.access.governance(identity, appoint=True)
        fields = {'resource_type','resource_id','reason','offset','limit'}
        if not isinstance(payload, dict) or set(payload) != fields:
            raise PolicyError('内容读取参数字段无效')
        kind, key = payload['resource_type'], payload['resource_id']
        if kind not in ('chat', 'memory', 'result', 'artifact') or not isinstance(key, str) or not 1 <= len(key) <= 200:
            raise PolicyError('资源类型或编号无效')
        if not isinstance(payload['reason'], str) or not 1 <= len(payload['reason'].strip()) <= 1000:
            raise PolicyError('查看原因不能为空')
        offset, limit = payload['offset'], payload['limit']
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise PolicyError('分页参数无效')
        repo = self.runtime.repo
        # Resolve metadata first; content is read only after durable audit succeeds.
        profile, run, native, artifact = None, None, None, None
        if kind == 'chat':
            profile = await repo.get(key)
        elif kind in ('result', 'artifact'):
            records = await repo.query("SELECT workspace_id,artifact_refs FROM runs WHERE id=?", (key,))
            run = records[0] if records else None
            if run:
                ws = await self.runtime.manager.store.get_workspace(run["workspace_id"])
                profile = await repo.get(ws.conversation_id) if ws else None
            else:
                rows = await repo.query('SELECT id,workspace_id FROM native_executions WHERE id=?', (key,))
                native = rows[0] if rows else None
                if native:
                    ws = await self.runtime.manager.store.get_workspace(native['workspace_id'])
                    profile = await repo.get(ws.conversation_id) if ws else None
            if kind == 'artifact':
                # IDs resolve through the persisted executor artifact mapping, never a supplied path.
                refs = json.loads(run["artifact_refs"]) if run else []
                if offset >= len(refs):
                    raise PolicyError('产物编号不存在')
                artifact = refs[offset]
        elif kind == 'memory':
            # Memory resources use the owned CID scope; old shared memory stays under review.
            profile = await repo.get(key)
        if not profile or not profile.identity:
            raise PolicyError('资源不存在或归属待核验')
        owner = Identity(**profile.identity)
        resource_target = canonical(owner.scopes[-1])
        audit_id = await repo.transaction(lambda conn: conn.execute(
            'INSERT INTO access_audit(actor,action,target,reason,revision,created_ts,outcome) VALUES(?,?,?,?,?,?,?)',
            ('dashboard:' + actor.username, 'content_read:' + kind, resource_target,
             payload['reason'].strip(), conn.execute('SELECT revision FROM access_state WHERE id=1').fetchone()[0],
             time.time(), 'authorized:' + key)).lastrowid)
        try:
            # Recheck host authorization after the audit write, before loading content.
            actor_now, identity_now = self.identity()
            await self.runtime.access.governance(identity_now, appoint=True)
            if actor_now.username != actor.username:
                raise PolicyError('后台身份已变化')
            if kind == 'chat':
                # Dedicated read, deliberately avoiding the ordinary owner's read endpoint.
                cm = self.runtime.manager.cm
                conv = await cm.db.get_conversation_by_id(cid=profile.cid)
                content = (conv.content or [])[offset:offset+limit] if conv else []
            elif kind == 'result':
                if run:
                    run_record = await self.runtime.manager.store.get_run(key)
                    content = await self.runtime.manager._result_text(run_record)
                else:
                    content = (await repo.query('SELECT result_text FROM native_executions WHERE id=?', (key,)))[0]['result_text']
                content = content[offset:offset+limit*1024]
            elif kind == 'artifact':
                # Return the existing artifact mapping, not arbitrary host file contents.
                content = artifact
            else:
                reader = getattr(self.runtime.context, '_cid_memory_content_reader', None)
                if reader is None:
                    raise PolicyError('记忆审计读取适配器不可用')
                content = await reader('livingmemory:cid:' + profile.cid, offset, limit)
            await repo.query('UPDATE access_audit SET outcome=? WHERE id=?', ('completed:' + key, audit_id))
            await self.runtime.access.governance(self.identity()[1], appoint=True)
            return dict(audit_id=audit_id, resource_type=kind, resource_id=key, content=redact(content))
        except BaseException:
            await repo.query('UPDATE access_audit SET outcome=? WHERE id=?', ('failed:' + key, audit_id))
            raise
