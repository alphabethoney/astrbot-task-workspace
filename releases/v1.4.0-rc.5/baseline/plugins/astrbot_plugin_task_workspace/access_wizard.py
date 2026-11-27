"""Deterministic private governance. Only explicit /access commands consume input.

Draft transitions, authority checks, operation commits and audit writes share the
repository transaction, including across processes. No conversation APIs are used.
"""
from __future__ import annotations

import copy
import hmac
import json
import re
import secrets
import time
import uuid
from dataclasses import asdict

from .access import contains, target
from .profiles import PolicyError, StateConflict, canonical, digest

DDL = [
    """CREATE TABLE access_drafts (entry_key TEXT PRIMARY KEY, identity TEXT NOT NULL,
        payload TEXT NOT NULL, updated_ts REAL NOT NULL)""",
]

LABELS = {
    "list": "查看授权与准入", "allow": "允许准入", "deny": "禁用准入",
    "quota": "调整配额", "grant_admin": "任命管理员", "revoke_admin": "撤销管理员",
    "audit": "查看治理审计", "admission": "准入", "admin": "管理员授权",
    "max_windows": "会话数", "max_requests": "累计请求数",
    "max_concurrent": "并发数", "max_cost_micros": "累计费用微单位",
}
NAV = "返回：/access back；取消：/access cancel；重新打开：/access menu"
HELP = "使用 /access me 查看本人权限；获准私聊管理员使用 /access menu 打开管理向导。"
LIMITS = (
    "准入操作同时更新平台接入与应用入口的受管白名单，立即生效，无需重载。\n"
    "旧 allowed_sessions 保留；主机显式禁用仍优先，群成员准入仅开放该成员。\n"
    "配额取各层约束中的严格值；当前为累计口径，不按日自动重置。\n"
    "撤销管理员只撤销治理授权，不等于禁用其咨询。\n"
    "管理员任命不授予工作区执行权。"
)


class ConfirmationExpired(StateConflict):
    """An expired preview must be rebuilt, just like a stale authority version."""


def safe(value):
    return "".join(c if c.isalnum() or c in "_-.:@" else "?" for c in str(value))[:200]


def describe(item):
    if item["kind"] == "user":
        return f"用户 {safe(item['user_id'])}（跨入口）"
    group = f"群 {safe(item['group_id'])}"
    if item["kind"] == "member":
        group += f"／成员 {safe(item['user_id'])}"
    extent = "仅该群成员入口" if item["kind"] == "member" else "全群成员"
    return f"{group}（{extent}）"


def applies(scope, item):
    if contains(scope, item):
        return True
    return (scope["kind"] == "user" and item["kind"] == "member"
            and all(scope[k] == item[k] for k in ("platform", "bot", "user_id")))


def arguments_text(kind, args):
    if kind == "admission":
        return "允许" if args["enabled"] else "禁用"
    if kind == "admin":
        return "治理范围：" + "；".join(describe(s) for s in args["scopes"])
    return "、".join(f"{LABELS[k]} {v}" for k, v in sorted(args.items()))


class AccessWizard:
    TTL = 30 * 60
    CONFIRM_TTL = 5 * 60
    PAGE = 10

    def __init__(self, access):
        self.access = access

    def visible(self, conn, identity, item):
        try:
            self.access.governance_sync(conn, identity, item)
            return True
        except PolicyError:
            return False

    def rules(self, conn):
        return [{"kind": r["kind"], "target": json.loads(r["target"]),
                 "arguments": json.loads(r["arguments"])}
                for r in conn.execute("SELECT * FROM access_rules ORDER BY kind,target")]

    def context(self, identity):
        config = self.access.runtime.manager.config
        return digest(["managed-entry-allowlists-v1", self.access.settings,
                       config.enabled, config.session_allowed(identity.umo)])

    def actions(self, identity):
        actions = ["list", "allow", "deny", "quota"]
        if self.access.privileged(identity, "super_admins"):
            actions += ["grant_admin", "revoke_admin"]
        return actions + ["audit"]

    async def command(self, identity, sub, value):
        if sub in ("help", "?"):
            return HELP
        if identity.group_id:
            return "管理向导仅限获准私聊。使用 /access me 查看本人权限。"
        # Ordinary users get self inspection; denied commands never reach a model.
        try:
            await self.access.governance(identity)
        except PolicyError:
            if sub in ("", "menu"):
                return await self.access.permission_text(identity) + "\n" + HELP
            return "当前私聊没有治理权限或准入已撤销。" + HELP
        try:
            return await self.access.repo.transaction(
                lambda conn: self.transition(conn, identity, sub, value.strip()))
        except PolicyError:
            return "当前治理权限已变化，请重新使用 /access menu 查看可用操作。"
        except Exception:
            # No payload, path, exception text or traceback crosses the chat boundary.
            return "管理操作暂未完成；请重试原命令。重复确认不会重复执行。"

    def save(self, conn, identity, draft, now):
        conn.execute("INSERT OR REPLACE INTO access_drafts VALUES(?,?,?,?)",
                     (identity.key, canonical(asdict(identity)), canonical(draft), now))

    def transition(self, conn, identity, sub, value):
        self.access.governance_sync(conn, identity)
        now = time.time()
        row = conn.execute("SELECT * FROM access_drafts WHERE entry_key=?", (identity.key,)).fetchone()
        if row and (row["identity"] != canonical(asdict(identity)) or now - row["updated_ts"] >= self.TTL):
            conn.execute("DELETE FROM access_drafts WHERE entry_key=?", (identity.key,))
            row = None
        if sub == "cancel":
            conn.execute("DELETE FROM access_drafts WHERE entry_key=?", (identity.key,))
            return "管理草稿已取消。使用 /access menu 重新打开。"
        if sub in ("", "menu", "list", "audit"):
            revision = conn.execute("SELECT revision FROM access_state WHERE id=1").fetchone()[0]
            draft = {"step": "menu", "history": [], "permission_revision": revision,
                     "operation_id": "wiz_" + uuid.uuid4().hex}
            if sub in ("list", "audit"):
                self.push(draft, step=sub, page=0)
        elif not row:
            return "没有有效管理草稿，或已超过 30 分钟未操作。使用 /access menu 重新开始。"
        else:
            draft = json.loads(row["payload"])
        self.recheck(conn, identity, draft)
        original = copy.deepcopy(draft)
        try:
            if sub == "back":
                if draft["history"]:
                    history = draft["history"]
                    draft = history.pop()
                    draft["history"] = history
                draft.pop("confirmation", None)
                draft.pop("operation", None)
                draft.pop("result", None)
            elif sub == "choose":
                self.choose(conn, identity, draft, value)
            elif sub == "input":
                self.input(conn, identity, draft, value, now)
            elif sub == "confirm":
                result = self.confirm(conn, identity, draft, value, now)
                self.save(conn, identity, draft, now)
                return result
            elif sub not in ("", "menu", "list", "audit"):
                raise PolicyError("未知管理命令。使用 /access menu 查看菜单。")
            output = self.render(conn, identity, draft)
        except StateConflict as error:
            draft = original
            draft.pop("confirmation", None)
            draft.pop("operation", None)
            draft["step"] = "reason"
            reason = ("确认码已超过 5 分钟有效期，旧确认已作废。"
                      if isinstance(error, ConfirmationExpired)
                      else "权限版本或主机约束已变化，旧确认已作废。")
            output = reason + "请重新填写原因并生成预览。\n" + self.render(conn, identity, draft)
        except PolicyError as error:
            draft = original
            output = str(error) + "\n" + self.render(conn, identity, draft)
        self.save(conn, identity, draft, now)
        return output

    def recheck(self, conn, identity, draft):
        action = draft.get("action", "")
        self.access.governance_sync(conn, identity, draft.get("target"), appoint=action.endswith("admin"))
        for scope in draft.get("arguments", {}).get("scopes", []):
            self.access.governance_sync(conn, identity, scope)

    @staticmethod
    def push(draft, **changes):
        previous = copy.deepcopy({k: v for k, v in draft.items() if k != "history"})
        # Old previews can never be resurrected via navigation.
        for key in ("confirmation", "operation", "result"):
            previous.pop(key, None)
            draft.pop(key, None)
        draft["history"].append(previous)
        draft.update(changes)

    def candidates(self, conn, identity, draft):
        items = [identity.scopes[0]]
        settings = self.access.settings
        items += settings.get("super_admins", []) + settings.get("workspace_owners", [])
        items += [r["target"] for r in settings.get("admissions", [])]
        for mapping in settings.get("dashboard_identities", {}).values():
            items.append({"kind": "user", **{k: mapping[k] for k in ("platform", "bot", "user_id")}})
        for rule in self.rules(conn):
            items.append(rule["target"])
            items += rule["arguments"].get("scopes", [])
        users_only = draft["step"] == "target" and draft["action"].endswith("admin")
        unique = {canonical(item): item for item in items
                  if (not users_only or item["kind"] == "user") and self.visible(conn, identity, item)}
        return [unique[key] for key in sorted(unique)]

    def rows(self, conn, identity, kind):
        rows = []
        if kind == "list":
            for rule in self.rules(conn):
                item = rule["target"]
                own_admin = rule["kind"] == "admin" and item == identity.scopes[0]
                if own_admin or self.visible(conn, identity, item):
                    if rule["kind"] == "admin" and not (own_admin or self.access.privileged(identity, "super_admins")):
                        continue
                    rows.append(f"在线{LABELS[rule['kind']]}：{describe(item)}；" + arguments_text(rule["kind"], rule["arguments"]))
            for rule in self.access.settings.get("admissions", []):
                if self.visible(conn, identity, rule["target"]):
                    rows.append(f"主机准入：{describe(rule['target'])}；" + arguments_text("admission", rule))
        else:
            for row in conn.execute("SELECT * FROM access_audit ORDER BY id DESC"):
                item = json.loads(row["target"])
                if self.visible(conn, identity, item):
                    action = LABELS.get(row["action"], "后台内容审计")
                    # Reasons, actor identifiers and outcome resource references are omitted.
                    outcome = {"completed": "完成", "authorized": "已授权", "failed": "失败"}.get(row["outcome"].split(":")[0], "已记录")
                    stamp = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(row["created_ts"]))
                    rows.append(f"审计 {row['id']}；{stamp}；{action}；{describe(item)}；{outcome}")
        return rows

    def page(self, draft, rows):
        pages = max(1, (len(rows) + self.PAGE - 1) // self.PAGE)
        draft["page"] = min(draft.get("page", 0), pages - 1)
        start = draft["page"] * self.PAGE
        return rows[start:start + self.PAGE], pages

    def choose(self, conn, identity, draft, value):
        if not re.fullmatch(r"[0-9]{1,3}", value):
            raise PolicyError("编号无效，请按提示使用 /access choose <编号>。")
        number, step = int(value), draft["step"]
        if step in ("target", "scope", "list", "audit"):
            rows = self.candidates(conn, identity, draft) if step in ("target", "scope") else self.rows(conn, identity, step)
            _, pages = self.page(draft, rows)
            if number in (11, 12):
                page = draft["page"] + (1 if number == 11 else -1)
                if not 0 <= page < pages:
                    raise PolicyError("没有该页，请选择当前页编号。")
                draft["page"] = page
                return
            if step in ("list", "audit"):
                raise PolicyError("此页仅供查看；/access back 返回菜单。")
            # Resolve only the displayed snapshot, never a hidden or newly inserted row.
            choices = draft.get("choices", [])
        elif step == "menu":
            choices = self.actions(identity)
        elif step == "quota_field":
            choices = sorted(self.access.settings.get("quota_ceilings", {}))
        elif step in ("quota_more", "scope_more"):
            choices = ["add", "finish"]
        else:
            raise PolicyError("当前步骤不接受编号，请按提示使用完整命令。")
        if not 1 <= number <= len(choices):
            raise PolicyError("编号不在当前菜单中，请重新选择。")
        selected = choices[number - 1]
        if step == "menu":
            if selected in ("list", "audit"):
                self.push(draft, step=selected, page=0)
            else:
                self.push(draft, step="target", action=selected, page=0, arguments={})
        elif step in ("target", "scope"):
            if selected not in self.candidates(conn, identity, draft):
                raise PolicyError("目标配置或授权已变化，请重新选择当前候选。")
            self.select_target(conn, identity, draft, selected)
        elif step == "quota_field":
            self.push(draft, step="quota_value", field=selected)
        elif step == "quota_more":
            self.push(draft, step="quota_field" if selected == "add" else "reason")
        else:
            self.push(draft, step="scope" if selected == "add" else "reason", page=0)

    def select_target(self, conn, identity, draft, item):
        item = target(item)
        self.access.governance_sync(conn, identity, item)
        if draft["step"] == "scope":
            scopes = draft["arguments"].get("scopes", [])
            if item in scopes:
                raise PolicyError("该范围已选择，请选其他范围或返回。")
            if len(scopes) >= 100:
                raise PolicyError("每次最多授权 100 个范围。")
            self.push(draft, step="scope_more", arguments={"scopes": scopes + [item]})
            return
        action = draft["action"]
        if action.endswith("admin") and item["kind"] != "user":
            raise PolicyError("管理员目标必须是用户，请输入 /access input user <用户编号>。")
        next_step = {"allow": "reason", "deny": "reason", "quota": "quota_field",
                     "grant_admin": "scope", "revoke_admin": "reason"}[action]
        args = {"enabled": action == "allow"} if action in ("allow", "deny") else {}
        if action == "grant_admin":
            args = {"scopes": []}
        self.push(draft, step=next_step, target=item, arguments=args, page=0)

    def input(self, conn, identity, draft, value, now):
        step = draft["step"]
        if step in ("target", "scope"):
            words = value.split()
            if not words or words[0] not in ("user", "group", "member") or len(words) != (3 if words[0] == "member" else 2):
                raise PolicyError("格式：/access input user <用户编号>；group <群编号>；member <群编号> <用户编号>。")
            if any(not re.fullmatch(r"[0-9]{1,20}", w) for w in words[1:]):
                raise PolicyError("用户和群编号须为 1 至 20 位数字，请重新输入。")
            item = dict(kind=words[0], platform=identity.platform, bot=identity.bot)
            if words[0] in ("group", "member"):
                item["group_id"] = words[1]
            if words[0] in ("user", "member"):
                item["user_id"] = words[-1]
            self.select_target(conn, identity, draft, item)
        elif step == "quota_value":
            maximum = self.access.settings.get("quota_ceilings", {}).get(draft["field"], 0)
            if not re.fullmatch(r"[0-9]{1,20}", value) or not 1 <= int(value) <= maximum:
                raise PolicyError(f"配额须为 1 至 {maximum} 的整数，请重新输入 /access input <数值>。")
            self.push(draft, step="quota_more", arguments={**draft["arguments"], draft["field"]: int(value)})
        elif step == "reason":
            if not 1 <= len(value) <= 1000:
                raise PolicyError("原因须为 1 至 1000 个字符：/access input <操作原因>。")
            action = "admission" if draft["action"] in ("allow", "deny") else draft["action"]
            revision = conn.execute("SELECT revision FROM access_state WHERE id=1").fetchone()[0]
            operation = dict(action=action, target=draft["target"], arguments=draft["arguments"],
                             reason=value, expected_revision=revision, operation_id="wiz_" + uuid.uuid4().hex)
            self.access.validate_operation(operation)
            self.push(draft, step="preview", reason=value)
            draft["operation"] = operation
            draft["permission_revision"] = revision
            draft["operation_id"] = operation["operation_id"]
            code = secrets.token_hex(4)
            draft["confirmation"] = dict(code=code, expires=now + self.CONFIRM_TTL,
                fingerprint=digest([asdict(identity), operation, self.context(identity), code]))
        else:
            raise PolicyError("当前步骤不接受输入值，请按提示使用完整命令。")

    def confirm(self, conn, identity, draft, code, now):
        confirmation = draft.get("confirmation")
        if draft["step"] not in ("preview", "done") or not confirmation:
            raise PolicyError("当前没有可确认的预览，请按提示完成参数与原因。")
        if now >= confirmation["expires"]:
            raise ConfirmationExpired("确认已过期")
        if not re.fullmatch(r"[0-9a-f]{8}", code) or not hmac.compare_digest(confirmation["code"], code):
            raise PolicyError("确认码不匹配，请核对当前预览中的 /access confirm 命令。")
        fingerprint = digest([asdict(identity), draft["operation"], self.context(identity), code])
        if not hmac.compare_digest(fingerprint, confirmation["fingerprint"]):
            raise StateConflict("主机约束已变化")
        result = self.access.execute_sync(conn, identity, draft["operation"])
        draft["step"], draft["result"] = "done", result
        kind = "admin" if draft["action"].endswith("admin") else draft["operation"]["action"]
        change = ("已撤销在线治理授权" if draft["action"] == "revoke_admin"
                  else arguments_text(kind, draft["operation"]["arguments"]))
        admission_note = ("准入与入口白名单已同步更新，无需重载；主机显式禁用仍优先。\n"
                          if kind == "admission" else "")
        return (f"操作 {safe(result['operation_id'])} 已完成：{LABELS[draft['action']]}；"
                f"{describe(draft['target'])}。\n变更结果：{change}。\n"
                f"{admission_note}"
                f"审计编号：{result['audit_id']}；权限版本：{result['revision']}。\n"
                "使用 /access menu 开始下一项管理。")

    def render(self, conn, identity, draft):
        step = draft["step"]
        if step == "menu":
            lines = ["私聊管理菜单（30 分钟未操作失效）"]
            if self.access.privileged(identity, "super_admins"):
                lines += ["默认治理范围：全局用户、所有群及群成员，无需逐群授权。",
                          "管理入口：当前私聊。"]
            lines += [f"{i}. {LABELS[action]}" for i, action in enumerate(self.actions(identity), 1)]
            lines += ["选择：/access choose <编号>（例如 /access choose 1）"]
        elif step in ("target", "scope", "list", "audit"):
            targets = step in ("target", "scope")
            rows = self.candidates(conn, identity, draft) if targets else self.rows(conn, identity, step)
            page, pages = self.page(draft, rows)
            lines = [("选择治理范围" if step == "scope" else "选择目标") if targets else LABELS[step]]
            if targets:
                draft["choices"] = page
                lines += [f"{i}. {describe(item)}" for i, item in enumerate(page, 1)]
                lines += ["选择本页：/access choose <编号>",
                          "同平台实例、同机器人显式输入：/access input user <用户编号>；",
                          "/access input group <群编号>；/access input member <群编号> <用户编号>。",
                          "跨实例仅可选择已有配置候选，不接受手工输入。"]
            else:
                lines += page or ["暂无可见记录。"]
                if step == "list":
                    lines += [LIMITS]
            lines += [f"第 {draft['page'] + 1}/{pages} 页（每页 10 项）"]
            if draft["page"] + 1 < pages:
                lines += ["下一页：/access choose 11"]
            if draft["page"] > 0:
                lines += ["上一页：/access choose 12"]
        elif step == "quota_field":
            fields = sorted(self.access.settings.get("quota_ceilings", {}))
            lines = ["选择配额字段（输入主机允许的规则值，各层仍取严）"]
            lines += [f"{i}. {LABELS[k]}；主机写入上限 {self.access.settings['quota_ceilings'][k]}" for i, k in enumerate(fields, 1)]
            lines += ["选择：/access choose <编号>" if fields else "主机尚未开放配额字段，请联系主机维护者。"]
        elif step == "quota_value":
            maximum = self.access.settings.get("quota_ceilings", {}).get(draft["field"], 0)
            lines = [f"填写{LABELS[draft['field']]}，允许 1 至 {maximum}。", "输入：/access input <数值>"]
        elif step in ("quota_more", "scope_more"):
            lines = ["1. 继续添加；2. 填写原因", "继续：/access choose 1；完成参数：/access choose 2"]
        elif step == "reason":
            lines = ["填写本次操作原因（1 至 1000 字符）。", "输入：/access input <操作原因>"]
        elif step == "preview":
            operation = draft["operation"]
            kind = "admin" if operation["action"].endswith("admin") else operation["action"]
            previous = conn.execute("SELECT arguments FROM access_rules WHERE kind=? AND target=?",
                                    (kind, canonical(draft["target"]))).fetchone()
            old = arguments_text(kind, json.loads(previous[0])) if previous else "无在线规则"
            new = "撤销治理授权" if draft["action"] == "revoke_admin" else arguments_text(kind, draft["arguments"])
            lines = [f"变更预览：{LABELS[draft['action']]}", "目标与生效范围：" + describe(draft["target"]),
                     "原在线规则：" + old, "新在线规则：" + new]
            host = [r for r in self.access.settings.get("admissions", [])
                    if applies(r["target"], draft["target"])]
            lines += ["主机准入：" + ("；".join(arguments_text("admission", r) for r in host) or "无匹配规则")]
            if draft["action"] == "allow" and self.access.host_denied(draft["target"]):
                lines += ["该目标被主机显式禁用，当前无法提交允许；请联系主机维护者。"]
            for rule in self.rules(conn):
                if rule["kind"] in ("admission", "quota") and applies(rule["target"], draft["target"]):
                    if rule["kind"] == kind and rule["target"] == draft["target"]:
                        continue  # This rule is replaced by the previewed value.
                    lines += ["叠加在线" + LABELS[rule["kind"]] + "：" + describe(rule["target"])
                              + "；" + arguments_text(rule["kind"], rule["arguments"])]
            for key, title in (("global_quotas", "全局配额"), ("user_quotas", "用户配额"), ("group_quotas", "群配额")):
                if self.access.settings.get(key):
                    lines += ["主机" + title + "：" + arguments_text("quota", self.access.settings[key])]
            lines += ["群内使用还受所在群、用户及群成员规则共同约束。", LIMITS,
                      f"权限版本：{operation['expected_revision']}；确认 5 分钟内有效。",
                      "提交：/access confirm " + draft["confirmation"]["code"]]
        else:
            lines = ["本项操作已完成。使用 /access menu 开始下一项管理。"]
        return "\n".join(lines + [NAV])
