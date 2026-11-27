"""CID policy authority, immutable request snapshots and revocation checks."""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from dataclasses import asdict, dataclass, field

from .window_policy import LINUX_TOOLS


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


class PolicyError(RuntimeError):
    pass


class StateConflict(PolicyError):
    pass


@dataclass
class ConversationProfile:
    cid: str
    umo: str
    owner_id: str
    mode: str = "consult"
    title: str = "咨询"
    persona_id: str = ""
    persona_revision: str = "1"
    skill_allowlist: list = field(default_factory=list)
    skill_revision: str = "1"
    tool_policy: dict = field(default_factory=lambda: {"allowed_tools": []})
    policy_revision: int = 1
    memory_policy: dict = field(default_factory=lambda: {
        "read": True, "write": True, "learn": False, "scope": "personal",
    })
    provider_id: str = ""
    cwd: str = ""
    workspace_id: str = ""
    revision: int = 1
    status: str = "active"
    revocation_revision: int = 0
    variables: dict = field(default_factory=dict)
    identity: dict = field(default_factory=dict)
    created_ts: float = field(default_factory=time.time)


DDL = [
    """CREATE TABLE conversation_profiles (
        cid TEXT PRIMARY KEY, umo TEXT NOT NULL, owner_id TEXT NOT NULL,
        mode TEXT NOT NULL CHECK(mode IN ('consult','linux_local','windows_remote')),
        revision INTEGER NOT NULL, status TEXT NOT NULL,
        payload TEXT NOT NULL, created_ts REAL NOT NULL)""",
    "CREATE INDEX profile_owner ON conversation_profiles(owner_id,umo,status)",
    """CREATE TABLE conversation_selections (
        owner_id TEXT NOT NULL, umo TEXT NOT NULL, cid TEXT NOT NULL,
        PRIMARY KEY(owner_id,umo))""",
    """CREATE TABLE request_bindings (
        request_id TEXT PRIMARY KEY, cid TEXT NOT NULL, owner_id TEXT NOT NULL,
        snapshot TEXT NOT NULL, snapshot_hash TEXT NOT NULL, status TEXT NOT NULL,
        created_ts REAL NOT NULL)""",
    "CREATE INDEX request_cid ON request_bindings(cid,status)",
    """CREATE TABLE management_operations (
        operation_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, cid TEXT NOT NULL,
        arguments_hash TEXT NOT NULL, status TEXT NOT NULL, result TEXT,
        created_ts REAL NOT NULL)""",
    """CREATE TABLE event_receipts (
        event_key TEXT PRIMARY KEY, request_id TEXT NOT NULL, created_ts REAL NOT NULL)""",
    """CREATE TABLE context_states (
        cid TEXT PRIMARY KEY, epoch INTEGER NOT NULL DEFAULT 0,
        summary_revision INTEGER NOT NULL DEFAULT 0,
        covered_through_message_id TEXT NOT NULL DEFAULT '',
        covered_count INTEGER NOT NULL DEFAULT 0, covered_hash TEXT NOT NULL DEFAULT '',
        summary_text TEXT NOT NULL DEFAULT '', history_revision INTEGER NOT NULL DEFAULT 0,
        history_hash TEXT NOT NULL DEFAULT '', compression_reason TEXT NOT NULL DEFAULT '')""",
    """CREATE TABLE context_materials (
        cid TEXT NOT NULL, material_id TEXT NOT NULL, version TEXT NOT NULL,
        source TEXT NOT NULL, trust TEXT NOT NULL, persistent INTEGER NOT NULL,
        content_hash TEXT NOT NULL, PRIMARY KEY(cid,material_id,version))""",
    """CREATE TABLE private_cache (
        cache_key TEXT PRIMARY KEY, owner_id TEXT NOT NULL, cid TEXT NOT NULL,
        revision INTEGER NOT NULL, expires_ts REAL NOT NULL, payload TEXT NOT NULL)""",
    """CREATE TABLE model_requests (
        id TEXT PRIMARY KEY, request_id TEXT NOT NULL, cid TEXT NOT NULL,
        execution_id TEXT NOT NULL, provider_id TEXT NOT NULL, model TEXT NOT NULL,
        purpose TEXT NOT NULL, price_version TEXT NOT NULL, policy_revision INTEGER NOT NULL,
        input_hash TEXT NOT NULL, input_length INTEGER NOT NULL, prefix_hash TEXT NOT NULL,
        context_epoch INTEGER NOT NULL, status TEXT NOT NULL, created_ts REAL NOT NULL)""",
    """CREATE TABLE model_attempts (
        attempt_id TEXT PRIMARY KEY, model_request_id TEXT NOT NULL,
        status TEXT NOT NULL, sent INTEGER NOT NULL DEFAULT 0,
        input_tokens INTEGER, cached_tokens INTEGER, output_tokens INTEGER,
        cache_creation_tokens INTEGER, cost REAL, cost_kind TEXT NOT NULL DEFAULT 'unknown',
        first_token_ms REAL, latency_ms REAL, created_ts REAL NOT NULL,
        error_type TEXT NOT NULL DEFAULT '')""",
    "CREATE INDEX attempt_request ON model_attempts(model_request_id)",
    """CREATE TABLE migration_review (
        cid TEXT PRIMARY KEY, reason TEXT NOT NULL, created_ts REAL NOT NULL)""",
]


class ProfileRepository:
    def __init__(self, store):
        self.store = store

    async def transaction(self, function):
        def run():
            with self.store._lock:
                conn = self.store._connect()
                conn.execute("BEGIN IMMEDIATE")
                try:
                    result = function(conn)
                    conn.execute("COMMIT")
                    return result
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
        return await asyncio.to_thread(run)

    async def query(self, sql, params=()):
        def run():
            with self.store._lock:
                return [dict(r) for r in self.store._connect().execute(sql, params).fetchall()]
        return await asyncio.to_thread(run)

    @staticmethod
    def decode(row):
        return ConversationProfile(**json.loads(row["payload"])) if row else None

    async def get(self, cid):
        rows = await self.query("SELECT payload FROM conversation_profiles WHERE cid=?", (cid,))
        return self.decode(rows[0]) if rows else None

    async def list(self, owner=None, umo=None, include_archived=True, *, include_deleted=False):
        sql, params = "SELECT payload FROM conversation_profiles WHERE 1=1", []
        if not include_deleted:
            sql += " AND status NOT IN ('deleted','deleting')"
        for name, value in (("owner_id", owner), ("umo", umo)):
            if value is not None:
                sql += f" AND {name}=?"
                params.append(value)
        if not include_archived:
            sql += " AND status='active'"
        return [self.decode(r) for r in await self.query(sql + " ORDER BY created_ts DESC,cid", params)]

    @staticmethod
    def insert(conn, profile):
        if not profile.cid or not profile.umo or not profile.owner_id:
            raise PolicyError("会话归属不能为空")
        conn.execute(
            "INSERT INTO conversation_profiles VALUES(?,?,?,?,?,?,?,?)",
            (profile.cid, profile.umo, profile.owner_id, profile.mode, profile.revision,
             profile.status, canonical(asdict(profile)), profile.created_ts),
        )

    async def create(self, profile):
        def commit(conn):
            runtime = getattr(self.store, "access_runtime", None)
            if runtime and profile.identity:
                from .access import Identity
                runtime.access.enforce(conn, Identity(**profile.identity), stage="create", mode=profile.mode)
            self.insert(conn, profile)
        await self.transaction(commit)
        return profile

    async def import_workspaces(self, default_tools=None):
        def run(conn):
            for row in conn.execute("SELECT * FROM workspaces").fetchall():
                if conn.execute("SELECT 1 FROM conversation_profiles WHERE cid=?", (row["conversation_id"],)).fetchone():
                    continue
                if not row["owner_user_id"] or not row["umo"] or not row["conversation_id"]:
                    conn.execute("INSERT OR IGNORE INTO migration_review VALUES(?,?,?)",
                                 (row["conversation_id"], "工作区归属不完整", time.time()))
                    continue
                self.insert(conn, ConversationProfile(
                    cid=row["conversation_id"], umo=row["umo"], owner_id=row["owner_user_id"],
                    mode=row["environment"], title=row["title"], persona_id=row["persona"],
                    tool_policy={"allowed_tools": default_tools(row["environment"]) if default_tools else
                                 (sorted(LINUX_TOOLS) if row["environment"] == "linux_local" else [])},
                    memory_policy={"read": False, "write": False, "learn": False, "scope": "isolated"},
                    cwd=row["cwd"], workspace_id=row["id"],
                    status="archived" if row["archived"] else "active", created_ts=row["created_ts"],
                ))
        await self.transaction(run)

    async def replace(self, profile, expected_revision):
        def run(conn):
            if conn.execute(
                "UPDATE conversation_profiles SET revision=?,status=?,mode=?,payload=? WHERE cid=? AND revision=?",
                (profile.revision, profile.status, profile.mode, canonical(asdict(profile)), profile.cid, expected_revision),
            ).rowcount != 1:
                raise StateConflict("状态已变化，请重新读取后操作")
            conn.execute("DELETE FROM private_cache WHERE cid=?", (profile.cid,))
        await self.transaction(run)

    @staticmethod
    def project_workspace(conn, ws):
        row = conn.execute("SELECT payload FROM conversation_profiles WHERE cid=?", (ws.conversation_id,)).fetchone()
        profile = ProfileRepository.decode(row)
        if profile:
            ws.environment, ws.cwd = profile.mode, profile.cwd
            ws.persona, ws.title = profile.persona_id, profile.title
            ws.archived = int(profile.status != "active")
            ws.memory_policy = profile.memory_policy.get("scope", "isolated")
        return ws


class PolicyService:
    def __init__(self, repository, manager):
        self.repo, self.manager = repository, manager

    @staticmethod
    def owned(profile, owner, umo):
        if not profile or not owner or profile.owner_id != owner or profile.umo != umo:
            raise PolicyError("会话不存在或无权访问")
        return profile

    async def freeze(self, profile, event):
        self.owned(profile, self.manager._sender(event), self.manager._umo(event))
        runtime = self.manager.cid_runtime
        from .access import Identity
        identity = Identity.event(event)
        await runtime.access.check_profile(profile, identity)
        entry = await runtime.entries.require_attached(identity)
        if profile.status != "active":
            raise PolicyError("会话已归档")
        snapshot = asdict(profile)
        snapshot.update(identity=asdict(identity), access_revision=await runtime.access.revision(),
                        delivery_epoch=entry["delivery_epoch"], principal=identity.principal, request_id="req_" + uuid.uuid4().hex, managed=True,
                        owner=profile.owner_id, environment=profile.mode,
                        ws_id=profile.workspace_id, allowed_tools=sorted(profile.tool_policy["allowed_tools"]))
        def freeze(conn):
            runtime.access.enforce(conn, identity, stage="freeze", mode=profile.mode)
            conn.execute("INSERT INTO request_bindings VALUES(?,?,?,?,?,?,?)", (
                snapshot["request_id"], profile.cid, profile.owner_id, canonical(snapshot),
                digest(snapshot), "bound", time.time()))
        await self.repo.transaction(freeze)
        return snapshot

    async def validate(self, snapshot, event=None, tool=None, *, allow_completed=False):
        if not snapshot or not snapshot.get("request_id"):
            raise PolicyError("缺少 CID 请求绑定")
        records = await self.repo.query("SELECT snapshot_hash,status FROM request_bindings WHERE request_id=?", (snapshot["request_id"],))
        if not records or records[0]["snapshot_hash"] != digest(snapshot):
            raise PolicyError("请求绑定被修改或不存在")
        if records[0]["status"] in ("cancelled", "interrupted") or (records[0]["status"] == "completed" and not allow_completed):
            raise PolicyError("请求已取消或结束")
        await self.manager.cid_runtime.access.validate_snapshot(snapshot)
        profile = self.owned(await self.repo.get(snapshot["cid"]), snapshot["owner"], snapshot["umo"])
        if event is not None:
            from .access import Identity
            await self.manager.cid_runtime.access.check_profile(profile, Identity.event(event))
        if event is not None and (self.manager._sender(event) != profile.owner_id or self.manager._umo(event) != profile.umo):
            raise PolicyError("调用者与冻结绑定不一致")
        if profile.status != "active":
            raise PolicyError("会话已归档")
        if profile.mode != snapshot["mode"] or profile.cwd != snapshot["cwd"]:
            raise PolicyError("执行环境已变更")
        if set(snapshot["skill_allowlist"]) - set(profile.skill_allowlist):
            raise PolicyError("本次请求的技能授权已撤销")
        if profile.mode != "consult" and event is not None:
            if error := self.manager.check_access(event):
                raise PolicyError(error)
        if tool is not None:
            persona_tools = (snapshot.get("persona_snapshot") or {}).get("tools")
            if persona_tools is not None and tool not in persona_tools:
                raise PolicyError("冻结人设不允许该工具")
            if profile.persona_id:
                runtime = getattr(self.manager, "cid_runtime", None)
                persona = runtime.context.persona_manager.get_persona_v3_by_id(profile.persona_id) if runtime else None
                if runtime and (not persona or (persona.get("tools") is not None and tool not in persona["tools"])):
                    raise PolicyError("当前人设的工具授权已撤销")
            from .capabilities import AUXILIARY_TOOLS, LINUX_AUXILIARY_TOOLS
            ceiling = LINUX_AUXILIARY_TOOLS | LINUX_TOOLS if profile.mode == "linux_local" else AUXILIARY_TOOLS
            if tool not in ceiling:
                raise PolicyError("该模式不提供此工具")
            if tool not in snapshot["allowed_tools"] or tool not in profile.tool_policy["allowed_tools"]:
                raise PolicyError("当前 CID 不允许调用该工具")
            runtime = getattr(self.manager, "cid_runtime", None)
            if (profile.mode == "linux_local" and tool in LINUX_AUXILIARY_TOOLS
                    and runtime and hasattr(self.manager, "config")
                    and tool not in runtime.default_tools("linux_local")):
                raise PolicyError("Linux 辅助工具配置授权已撤销")
        return profile

    async def memory_allowed(self, snapshot, action):
        profile = await self.validate(snapshot, allow_completed=True)
        return bool(snapshot["memory_policy"].get(action) and profile.memory_policy.get(action)
                    and profile.memory_policy.get("scope") == snapshot["memory_policy"].get("scope"))

    async def cached(self, snapshot, namespace, arguments, resource_version, ttl, producer,
                     *, time_sensitive=False):
        profile = await self.validate(snapshot)
        key = digest([profile.owner_id, profile.cid, profile.revision, namespace, arguments, resource_version])
        if not time_sensitive:
            rows = await self.repo.query("SELECT payload FROM private_cache WHERE cache_key=? AND expires_ts>?", (key, time.time()))
            if rows:
                await self.validate(snapshot)
                return json.loads(rows[0]["payload"])
        result = await producer()
        current = await self.validate(snapshot)
        if not time_sensitive and current.revision == profile.revision:
            await self.repo.query("INSERT OR REPLACE INTO private_cache VALUES(?,?,?,?,?,?)",
                                  (key, profile.owner_id, profile.cid, profile.revision, time.time()+ttl, canonical(result)))
        return result
