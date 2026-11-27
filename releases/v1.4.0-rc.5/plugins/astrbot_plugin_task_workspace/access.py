"""Application roles and scoped governance. Platform admin flags are never authority."""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass

from .profiles import PolicyError, StateConflict, canonical, digest


DDL = [
    "CREATE TABLE access_state (id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL)",
    "INSERT INTO access_state VALUES(1,0)",
    """CREATE TABLE access_rules (kind TEXT NOT NULL, target TEXT NOT NULL,
        arguments TEXT NOT NULL, PRIMARY KEY(kind,target))""",
    """CREATE TABLE access_operations (operation_id TEXT PRIMARY KEY, actor TEXT NOT NULL,
        arguments_hash TEXT NOT NULL, result TEXT NOT NULL)""",
    """CREATE TABLE access_audit (id INTEGER PRIMARY KEY AUTOINCREMENT, actor TEXT NOT NULL,
        action TEXT NOT NULL, target TEXT NOT NULL, reason TEXT NOT NULL,
        revision INTEGER NOT NULL, created_ts REAL NOT NULL, outcome TEXT NOT NULL)""",
    "CREATE TABLE entry_resume (entry_key TEXT PRIMARY KEY, cid TEXT NOT NULL)",
    """CREATE TABLE access_revocations (target TEXT PRIMARY KEY, revision INTEGER NOT NULL)""",
    """CREATE TABLE entry_states (entry_key TEXT PRIMARY KEY, identity TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('standby','attached')), cid TEXT NOT NULL DEFAULT '',
        revision INTEGER NOT NULL DEFAULT 0, delivery_epoch INTEGER NOT NULL DEFAULT 0)""",
]


@dataclass(frozen=True)
class Identity:
    platform: str
    bot: str
    user_id: str
    umo: str
    group_id: str = ""

    @classmethod
    def event(cls, event):
        try:
            identity = cls(str(event.get_platform_id() or ""), str(event.get_self_id() or ""),
                           str(event.get_sender_id() or ""), str(event.unified_msg_origin or ""),
                           "" if event.is_private_chat() else str(event.get_group_id() or ""))
        except Exception:
            raise PolicyError("缺少可信平台、机器人或发送者身份") from None
        if not all((identity.platform, identity.bot, identity.user_id, identity.umo)):
            raise PolicyError("缺少可信平台、机器人或发送者身份")
        if not event.is_private_chat() and not identity.group_id:
            raise PolicyError("缺少可信群作用域")
        return identity

    @property
    def principal(self):
        return digest([self.platform, self.bot, self.user_id])

    @property
    def key(self):
        return digest(asdict(self))

    @property
    def scopes(self):
        user = dict(kind="user", platform=self.platform, bot=self.bot, user_id=self.user_id)
        if not self.group_id:
            return [user]
        group = dict(kind="group", platform=self.platform, bot=self.bot, group_id=self.group_id)
        return [user, group, {**group, "kind": "member", "user_id": self.user_id}]


def target(value):
    from .access_config import validate_target
    try:
        return validate_target(value)
    except ValueError as exc:
        raise PolicyError(str(exc)) from exc


def contains(scope, item):
    if scope == item:
        return True
    return (scope["kind"] == "group" and item["kind"] == "member"
            and all(scope[k] == item[k] for k in ("platform", "bot", "group_id")))


class AccessService:
    # Core consumers use the loaded runtime's type, independent of plugin namespace.
    identity_type = Identity
    FIELDS = {"action", "target", "arguments", "expected_revision", "operation_id", "reason"}

    def __init__(self, runtime):
        self.runtime, self.repo = runtime, runtime.repo
        from .access_config import validate_access_config
        try:
            self.settings = validate_access_config(runtime.settings.get("access", {}))
        except ValueError as exc:
            raise PolicyError(str(exc)) from exc

    def privileged(self, identity, key):
        return identity.scopes[0] in self.settings.get(key, [])

    async def revision(self):
        return (await self.repo.query("SELECT revision FROM access_state WHERE id=1"))[0]["revision"]

    async def rules(self, kind):
        return [{"target": json.loads(r["target"]), "arguments": json.loads(r["arguments"])}
                for r in await self.repo.query("SELECT target,arguments FROM access_rules WHERE kind=?", (kind,))]

    def admission(self, identity, rules):
        """One durable source for application admission and both managed allowlists.

        A member grant admits only that sender, never the whole group transport.
        A user grant opens private entry; it cannot open arbitrary new groups.
        Explicit host and online denies always take precedence.
        """
        scopes = identity.scopes
        entries = [r["arguments"]["enabled"] for r in rules if r["target"] in scopes]
        host = [r["enabled"] for r in self.settings.get("admissions", [])
                if r["target"] in scopes]
        if False in entries + host:
            return False, False
        entry_scopes = scopes[1:] if identity.group_id else scopes
        managed = any(r["target"] in entry_scopes and r["arguments"]["enabled"]
                      for r in rules)
        return True in entries + host, managed

    async def managed_entry_allowed(self, identity):
        config = getattr(self.runtime.manager, "config", None)
        if config is None or not config.enabled:
            return False
        _, managed = self.admission(identity, await self.rules("admission"))
        return managed

    def host_denied(self, item):
        for rule in self.settings.get("admissions", []):
            scope = rule["target"]
            same_user = (scope["kind"] == "user" and item["kind"] == "member"
                         and all(scope[k] == item[k] for k in ("platform", "bot", "user_id")))
            if not rule["enabled"] and (contains(scope, item) or same_user):
                return True
        return False

    async def decision(self, identity, mode="consult"):
        config = getattr(self.runtime.manager, "config", None)
        if config is None or not config.enabled:
            return "入口未启用"
        admitted, managed = self.admission(identity, await self.rules("admission"))
        if not admitted:
            return "未获应用准入或准入已撤销"
        if not managed and not config.session_allowed(identity.umo):
            return "入口不在准入白名单中"
        if mode != "consult":
            if identity.group_id:
                return "群内仅支持咨询"
            if not self.privileged(identity, "workspace_owners"):
                return "工作区仅向主机配置的独立所有者开放"
        return ""

    async def require(self, identity, mode="consult"):
        if error := await self.decision(identity, mode):
            raise PolicyError(error)

    def require_sync(self, conn, identity, mode="consult"):
        """Re-evaluate mutable admission inside the transaction that commits work."""
        config = getattr(self.runtime.manager, "config", None)
        if config is None or not config.enabled:
            raise PolicyError("入口授权已撤销")
        rules = [{"target": json.loads(r["target"]), "arguments": json.loads(r["arguments"])}
                 for r in conn.execute("SELECT target,arguments FROM access_rules WHERE kind='admission'")]
        admitted, managed = self.admission(identity, rules)
        if not admitted:
            raise PolicyError("应用准入已撤销")
        if not managed and not config.session_allowed(identity.umo):
            raise PolicyError("入口授权已撤销")
        if mode != "consult" and (identity.group_id or not self.privileged(identity, "workspace_owners")):
            raise PolicyError("工作区授权已撤销")

    def enforce(self, conn, identity, *, stage, mode="consult", exclude_request_id=None):
        """User totals span entries/groups; group and global limits add ceilings.

        Limits count durable records, so reloads and entry switching cannot reset them.
        Unknown spend is never treated as zero when a budget is configured.
        """
        self.require_sync(conn, identity, mode)
        profiles = []
        for row in conn.execute("SELECT cid,payload,status FROM conversation_profiles"):
            data = json.loads(row["payload"])
            if data.get("identity"):
                profiles.append((row["cid"], Identity(**data["identity"]), row["status"]))
        rules = [(json.loads(r["target"]), json.loads(r["arguments"])) for r in
                 conn.execute("SELECT target,arguments FROM access_rules WHERE kind='quota'")]
        limits = [(None, self.settings.get("global_quotas", {}))]
        limits += [(identity.scopes[0], self.settings.get("user_quotas", {}))]
        if identity.group_id:
            limits.append((identity.scopes[1], self.settings.get("group_quotas", {})))
        limits += [(item, args) for item, args in rules if item in identity.scopes]
        for scope, values in limits:
            cids = {cid for cid, owner, _ in profiles if scope is None or scope in owner.scopes}
            if not values:
                continue
            if stage == "create" and "max_windows" in values:
                count = sum(cid in cids and status not in ("deleted", "deleting") for cid, _, status in profiles)
                if count >= values["max_windows"]:
                    raise PolicyError("会话数量已达配额上限")
            if stage in ("freeze", "request", "model", "execution"):
                rows = list(conn.execute("SELECT request_id,cid,status FROM request_bindings"))
                if stage == "freeze" and "max_requests" in values and sum(r["cid"] in cids for r in rows) >= values["max_requests"]:
                    raise PolicyError("累计请求数量已达配额上限")
                if stage != "freeze" and "max_concurrent" in values:
                    active = {r["request_id"] for r in rows if r["status"] in ("queued", "running")}
                    count = sum(r["cid"] in cids and r["request_id"] in active
                                and r["request_id"] != exclude_request_id for r in rows)
                    for table in ("runs", "native_executions"):
                        records = conn.execute(
                            f"SELECT w.conversation_id AS cid,e.status,"
                            "json_extract(e.input_snapshot,'$.cid_binding.request_id') AS parent,"
                            + ("e.executor,e.runner_done " if table == "native_executions" else "'' AS executor,0 AS runner_done ")
                            + f"FROM {table} e JOIN workspaces w ON w.id=e.workspace_id WHERE e.status IN ('queued','submitting','running','background','cancel_requested','needs_reconciliation')")
                        count += sum(r["cid"] in cids and not (
                            r["executor"] == "native" and r["status"] == "running"
                            and not r["runner_done"] and r["parent"] in active) for r in records)
                    # A boundary call continues an already reserved request/execution.
                    if count >= values["max_concurrent"] + (stage != "request"):
                        raise PolicyError("并发数量已达配额上限")
            if stage in ("model", "execution") and "max_cost_micros" in values:
                rows = [r for r in conn.execute("SELECT r.cid,a.cost,a.sent,a.status FROM model_attempts a JOIN model_requests r ON r.id=a.model_request_id")
                        if r["cid"] in cids and r["sent"]]
                if any(r["cost"] is None for r in rows):
                    raise PolicyError("已有费用未知或未结算，拒绝继续消耗预算")
                if stage == "execution":
                    raise PolicyError("CLI 无法预估费用，配置预算的作用域拒绝新执行")
                if sum(r["cost"] for r in rows) * 1_000_000 >= values["max_cost_micros"]:
                    raise PolicyError("费用已达预算上限")

    async def check_profile(self, profile, identity=None):
        if identity is None:
            if not profile.identity:
                raise PolicyError("旧会话身份待核验")
            identity = Identity(**profile.identity)
        if profile.owner_id != identity.user_id or profile.umo != identity.umo:
            raise PolicyError("会话归属不一致")
        if profile.identity and profile.identity != asdict(identity):
            raise PolicyError("跨平台、机器人或入口访问被拒绝")
        if not profile.identity:
            raise PolicyError("旧会话身份待核验，请明确进入本人私聊进行迁移")
        await self.require(identity, profile.mode)
        return identity

    async def role(self, identity):
        if self.privileged(identity, "super_admins"):
            role = "super_admin"
        else:
            role = "admin" if any(r["target"] == identity.scopes[0] for r in await self.rules("admin")) else "user"
        return role, "group_user" if identity.group_id else role

    async def governance(self, identity, item=None, *, appoint=False):
        await self.require(identity)
        if identity.group_id:
            raise PolicyError("治理仅限获准私聊和已认证后台")
        if self.privileged(identity, "super_admins"):
            return
        if appoint:
            raise PolicyError("仅超级管理员可任免范围管理员")
        scopes = [s for r in await self.rules("admin") if r["target"] == identity.scopes[0]
                  for s in r["arguments"]["scopes"]]
        if not scopes or (item is not None and not any(contains(s, item) for s in scopes)):
            raise PolicyError("超出管理员显式授权范围")

    def governance_sync(self, conn, identity, item=None, *, appoint=False):
        """Check the same authority inside a draft/write transaction."""
        self.require_sync(conn, identity)
        if identity.group_id:
            raise PolicyError("治理仅限获准私聊和已认证后台")
        if self.privileged(identity, "super_admins"):
            return
        if appoint:
            raise PolicyError("仅超级管理员可任免范围管理员")
        scopes = [scope for row in conn.execute(
            "SELECT arguments FROM access_rules WHERE kind='admin' AND target=?",
            (canonical(identity.scopes[0]),))
            for scope in json.loads(row["arguments"])["scopes"]]
        if not scopes or (item is not None and not any(contains(s, item) for s in scopes)):
            raise PolicyError("管理员授权已撤销或目标越范围")

    async def visible(self, identity, item):
        try:
            await self.governance(identity, item)
            return True
        except PolicyError:
            return False

    async def grants(self, identity):
        await self.governance(identity)
        result = []
        for kind in ("admin", "admission", "quota"):
            for rule in await self.rules(kind):
                if (kind == "admin" and rule["target"] == identity.scopes[0]) or await self.visible(identity, rule["target"]):
                    result.append({"kind": kind, **rule})
        return {"revision": await self.revision(), "grants": result}

    def validate_operation(self, operation):
        if not isinstance(operation, dict) or set(operation) != self.FIELDS:
            raise PolicyError("治理协议字段缺失或包含未知字段")
        action, args = operation["action"], operation["arguments"]
        if not isinstance(action, str) or action not in ("grant_admin", "revoke_admin", "admission", "quota"):
            raise PolicyError("不支持的治理动作")
        item = target(operation["target"])
        if not isinstance(args, dict):
            raise PolicyError("arguments 必须为对象")
        if action == "grant_admin":
            if item["kind"] != "user" or set(args) != {"scopes"} or not isinstance(args["scopes"], list) or not 1 <= len(args["scopes"]) <= 100:
                raise PolicyError("管理员授权参数无效")
            for scope in args["scopes"]:
                target(scope)
        elif action == "revoke_admin":
            if args or item["kind"] != "user":
                raise PolicyError("管理员撤销参数无效")
        elif action == "admission":
            if set(args) != {"enabled"} or type(args["enabled"]) is not bool:
                raise PolicyError("准入参数无效")
        else:
            ceilings = self.settings.get("quota_ceilings", {})
            if not args or set(args) - {"max_requests", "max_concurrent", "max_windows", "max_cost_micros"} or set(args) - set(ceilings):
                raise PolicyError("未知配额参数")
            if any(type(v) is not int or not 1 <= v <= ceilings[k] for k, v in args.items()):
                raise PolicyError("配额超出主机配置上限")
        if type(operation["expected_revision"]) is not int or operation["expected_revision"] < 0:
            raise PolicyError("expected_revision 必须为非负整数")
        for field, maximum in (("operation_id", 200), ("reason", 1000)):
            if not isinstance(operation[field], str) or not 1 <= len(operation[field].strip()) <= maximum:
                raise PolicyError(field + " 无效")
        return action, item, args

    async def execute(self, identity, operation, *, actor=None):
        action, item, _ = self.validate_operation(operation)
        await self.governance(identity, item, appoint=action.endswith("admin"))
        return await self.repo.transaction(
            lambda conn: self.execute_sync(conn, identity, operation, actor=actor))

    def execute_sync(self, conn, identity, operation, *, actor=None):
        """One commit path for HTTP, JSON chat and the local wizard."""
        action, item, args = self.validate_operation(operation)
        self.governance_sync(conn, identity, item, appoint=action.endswith("admin"))
        actor = actor or "chat:" + identity.principal
        hashed, key = digest([actor, operation]), canonical(item)
        previous = conn.execute("SELECT * FROM access_operations WHERE operation_id=?",
                                (operation["operation_id"],)).fetchone()
        if previous:
            if previous["actor"] != actor or previous["arguments_hash"] != hashed:
                raise PolicyError("相同 operation_id 携带不同参数")
            return json.loads(previous["result"])
        revision = conn.execute("SELECT revision FROM access_state WHERE id=1").fetchone()[0]
        if revision != operation["expected_revision"]:
            raise StateConflict("权限版本冲突，请重新生成预览")
        if action == "admission" and args["enabled"] and self.host_denied(item):
            raise PolicyError("该目标被主机显式禁用，请联系主机维护者解除禁用后重新预览。")
        kind = "admin" if action.endswith("admin") else action
        if action == "revoke_admin":
            conn.execute("DELETE FROM access_rules WHERE kind=? AND target=?", (kind, key))
        else:
            conn.execute("INSERT OR REPLACE INTO access_rules VALUES(?,?,?)",
                         (kind, key, canonical(args)))
        revision += 1
        if action == "admission" and not args["enabled"]:
            conn.execute("INSERT OR REPLACE INTO access_revocations VALUES(?,?)", (key, revision))
        conn.execute("UPDATE access_state SET revision=? WHERE id=1", (revision,))
        audit_id = conn.execute(
            "INSERT INTO access_audit(actor,action,target,reason,revision,created_ts,outcome) "
            "VALUES(?,?,?,?,?,?,?)",
            (actor, action, key, operation["reason"].strip(), revision, time.time(), "completed")
        ).lastrowid
        result = {"revision": revision, "status": "completed", "audit_id": audit_id,
                  "operation_id": operation["operation_id"]}
        conn.execute("INSERT INTO access_operations VALUES(?,?,?,?)",
                     (operation["operation_id"], actor, hashed, canonical(result)))
        return result

    async def audit(self, identity, *, after=0, limit=50):
        await self.governance(identity)
        if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise PolicyError("分页参数无效")
        rows = await self.repo.query("SELECT * FROM access_audit WHERE id>? ORDER BY id", (after,))
        return [r for r in rows if await self.visible(identity, json.loads(r["target"]))][:limit]

    async def validate_snapshot(self, snapshot):
        identity = Identity(**snapshot["identity"])
        await self.require(identity, snapshot["mode"])
        for scope in identity.scopes:
            rows = await self.repo.query("SELECT revision FROM access_revocations WHERE target=?", (canonical(scope),))
            if rows and rows[0]["revision"] > snapshot["access_revision"]:
                raise PolicyError("本次冻结请求的准入已撤销")

    async def permission_text(self, identity):
        """Recompute chat declarations; never cache an authorization decision."""
        role, effective = await self.role(identity)
        labels = {"super_admin": "超级管理员", "admin": "范围管理员",
                  "user": "用户", "group_user": "群成员"}
        lines = ["本人权限", "身份：" + labels[effective]]
        if await self.decision(identity):
            return "\n".join(lines + ["未获应用准入，允许查看帮助与本人权限。"])
        allowed = ["咨询", "本人会话与历史管理"]
        tools = set(self.runtime.default_tools("consult", group=bool(identity.group_id)))
        for names, label in (({"deepseek_web_search"}, "联网搜索"),
                             ({"zhihu_query"}, "知乎查询"),
                             ({"render_math_solution_card"}, "长文与数学图卡"),
                             ({"render_latex_formula"}, "公式渲染"),
                             ({"plot_function"}, "函数绘图")):
            if tools & names:
                allowed.append(label)
        if not await self.decision(identity, "linux_local"):
            allowed.append("独立工作区执行")
        try:
            await self.governance(identity)
        except PolicyError:
            pass
        else:
            allowed.append("全局权限治理（所有用户、所有群及群成员，无需逐群授权）"
                           if role == "super_admin" else "授权范围内权限治理")
        return "\n".join(lines + ["允许：" + "、".join(allowed)])

    async def command(self, event, sub, rest):
        identity = Identity.event(event)
        if sub == "me":
            return await self.permission_text(identity)
        if sub == "manage":
            try:
                operation = json.loads(rest)
            except ValueError:
                raise PolicyError("manage 后须提供治理协议 JSON") from None
            return canonical(await self.execute(identity, operation))
        from .access_wizard import AccessWizard
        return await AccessWizard(self).command(identity, sub, rest)
