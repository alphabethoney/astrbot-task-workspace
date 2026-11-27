"""Private wizard regressions use synthetic identities and temporary SQLite only."""
import asyncio
import copy
import json
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import test_access_entries as fixtures
from test_windows import sandbox_loop
from astrbot_plugin_task_workspace.access import AccessService
from astrbot_plugin_task_workspace.profiles import PolicyError, ProfileRepository, canonical
from astrbot_plugin_task_workspace.store import MIGRATIONS, Store


class WizardTests(unittest.IsolatedAsyncioTestCase):
    loop_factory = staticmethod(sandbox_loop)
    asyncSetUp = fixtures.AccessEntryTests.asyncSetUp
    asyncTearDown = fixtures.AccessEntryTests.asyncTearDown
    identity = fixtures.AccessEntryTests.identity
    admitted = fixtures.AccessEntryTests.admitted
    superadmin = fixtures.AccessEntryTests.superadmin
    operation = fixtures.AccessEntryTests.operation

    async def command(self, sub="", value="", event=None):
        return await self.runtime.access.command(event or self.event, sub, value)

    async def draft(self, event=None):
        rows = await self.runtime.repo.query("SELECT payload FROM access_drafts WHERE entry_key=?",
                                             (self.identity(event).key,))
        return json.loads(rows[0]["payload"])

    async def preview(self, action=2, item="user 222", event=None):
        await self.command("menu", event=event)
        await self.command("choose", str(action), event)
        await self.command("input", item, event)
        return await self.command("input", "synthetic acceptance reason", event)

    async def submit(self, event=None):
        draft = await self.draft(event)
        return await self.command("confirm", draft["confirmation"]["code"], event)

    async def test_superadmin_admission_quota_appointment_revocation_and_redacted_audit(self):
        self.superadmin()
        user = self.admitted("222")
        menu = await self.command()
        self.assertIn("任命管理员", menu)
        self.assertIn("默认治理范围：全局用户、所有群及群成员，无需逐群授权。", menu)
        self.assertIn("管理入口：当前私聊。", menu)
        self.assertIn("所有用户、所有群及群成员，无需逐群授权", await self.command("me"))
        preview = await self.preview()
        self.assertNotIn("平台 p", preview)
        self.assertNotIn("机器人 bot", preview)
        for text in ("原在线规则", "新在线规则", "allowed_sessions", "累计口径", "不按日自动重置", "不授予工作区执行权"):
            self.assertIn(text, preview)
        success = await self.submit()
        self.assertIn("操作 wiz_", success)
        self.assertIn("审计编号：1", success)
        self.assertNotIn("{", success)
        self.assertNotIn("平台 p", success)
        self.assertNotIn("机器人 bot", success)
        await self.preview(3)
        self.assertIn("已完成", await self.submit())
        self.assertTrue(await self.runtime.access.decision(self.identity(user)))
        # Grant only governance over a chosen group, independent of admission/work.
        await self.command("menu")
        await self.command("choose", "5")
        await self.command("input", "user 222")
        self.assertIn("选择治理范围", await self.command("input", "bad format"))
        await self.command("input", "group 444")
        await self.command("choose", "2")
        await self.command("input", "appoint synthetic user")
        self.assertIn("已完成", await self.submit())
        self.assertEqual((await self.runtime.access.role(self.identity(user)))[0], "admin")
        self.assertFalse(self.runtime.access.privileged(self.identity(user), "workspace_owners"))
        await self.preview(6)
        self.assertIn("撤销治理授权", await self.command("bogus"))
        self.assertIn("已完成", await self.submit())
        self.assertEqual((await self.runtime.access.role(self.identity(user)))[0], "user")
        self.assertTrue(await self.runtime.access.decision(self.identity(user)))
        self.runtime.access.settings["quota_ceilings"] = {"max_windows": 5, "max_requests": 50}
        await self.command("menu")
        await self.command("choose", "4")
        await self.command("input", "user 222")
        await self.command("choose", "1")
        self.assertIn("1 至 50", await self.command("input", "51"))
        await self.command("input", "10")
        await self.command("choose", "1")
        await self.command("choose", "2")
        await self.command("input", "2")
        await self.command("choose", "2")
        await self.command("input", "quota acceptance")
        self.assertIn("已完成", await self.submit())
        rules = await self.runtime.access.rules("quota")
        self.assertEqual(rules[0]["arguments"], {"max_windows": 2, "max_requests": 10})
        await self.runtime.repo.query(
            "INSERT INTO access_audit(actor,action,target,reason,revision,created_ts,outcome) VALUES(?,?,?,?,?,?,?)",
            ("dashboard:SECRET_ACTOR", "content_read:chat", canonical(self.identity(user).scopes[0]),
             "SECRET_REASON /secret/path", 5, 1, "completed:SECRET_CID"))
        audit = await self.command("audit")
        self.assertIn("后台内容审计", audit)
        self.assertNotIn("平台 p", audit)
        self.assertNotIn("机器人 bot", audit)
        for secret in ("SECRET", "/secret/path", "{", "dashboard:"):
            self.assertNotIn(secret, audit)
        grants = await self.command("list")
        self.assertIn("在线准入", grants)
        self.assertNotIn("平台 p", grants)
        self.assertNotIn("机器人 bot", grants)

    async def test_standby_management_never_prepares_or_migrates_a_conversation(self):
        self.superadmin()
        # An old selected CID must remain untouched throughout management.
        self.cm.selected[self.event.unified_msg_origin] = "old-cid"
        original = copy.deepcopy(self.cm.selected)
        with patch.object(self.runtime, "prepare", AsyncMock()) as prepare, \
             patch.object(self.runtime.entries, "migrate_private", AsyncMock()) as migrate, \
             patch.object(self.cm, "new_conversation", AsyncMock()) as create, \
             patch.object(self.cm, "get_conversation", AsyncMock()) as history, \
             patch.object(self.runtime.policy, "freeze", AsyncMock()) as freeze:
            for index, (sub, value) in enumerate([
                ("", ""), ("choose", "2"), ("input", "user 222"), ("input", "acceptance reason"),
                ("confirm", "CURRENT"), ("list", ""), ("audit", ""), ("manage", "{}"),
                ("cancel", ""), ("unknown", ""),
            ]):
                if value == "CURRENT":
                    value = (await self.draft())["confirmation"]["code"]
                self.event.text = "/access " + sub + " " + value
                self.event.message_obj.message_id = f"management-{index}"
                await self.runtime.entries.ingress(self.event)
                self.assertTrue(self.event.get_extra("_cid_local_response"))
                try:
                    await self.command(sub, value)
                except PolicyError:  # Invalid compatibility JSON is locally rejected.
                    self.assertEqual(sub, "manage")
            for mocked in (prepare, migrate, create, history, freeze):
                mocked.assert_not_awaited()
        self.assertEqual(original, self.cm.selected)
        self.assertEqual(self.cm.items, {})
        state = await self.runtime.entries.get(self.identity())
        self.assertEqual((state["state"], state["cid"], state["revision"]), ("standby", "", 0))
        for table in ("conversation_profiles", "request_bindings", "model_requests", "model_attempts", "context_materials"):
            self.assertEqual(await self.runtime.repo.query(f"SELECT * FROM {table}"), [])
        self.context.persona_manager.get_default_persona_v3.assert_not_awaited()

    async def test_scoped_admin_cannot_forge_choices_targets_or_old_confirmations(self):
        self.superadmin()
        admin = self.admitted("222")
        group = dict(kind="group", platform="p", bot="bot", group_id="444")
        await self.operation("grant_admin", self.identity(admin).scopes[0], {"scopes": [group]})
        menu = await self.command(event=admin)
        self.assertNotIn("任命管理员", menu)
        self.assertNotIn("撤销管理员", menu)
        self.assertIn("编号不在", await self.command("choose", "6", admin))
        await self.command("choose", "2", admin)
        self.assertIn("越范围", await self.command("input", "user 333", admin))
        self.assertIn("越范围", await self.command("input", "member 555 333", admin))
        await self.command("input", "member 444 333", admin)
        await self.command("input", "scope reason", admin)
        old = (await self.draft(admin))["confirmation"]["code"]
        # Narrowing to a different group keeps the admin role but removes this target.
        await self.operation("grant_admin", self.identity(admin).scopes[0],
                             {"scopes": [{**group, "group_id": "555"}]}, op="narrow")
        rejection = await self.command("confirm", old, admin)
        self.assertIn("权限已变化", rejection)
        self.assertNotIn("333", rejection)
        self.assertEqual(await self.runtime.access.rules("admission"), [])
        # A valid current preview also fails once the entire role is revoked.
        await self.preview(item="member 555 333", event=admin)
        old = (await self.draft(admin))["confirmation"]["code"]
        await self.operation("revoke_admin", self.identity(admin).scopes[0], {}, op="revoke")
        self.assertIn("没有治理权限", await self.command("confirm", old, admin))

    async def test_return_edit_cancel_and_normal_chat_cannot_reuse_confirmation(self):
        self.superadmin()
        await self.preview()
        old = (await self.draft())["confirmation"]["code"]
        await self.command("back")
        self.assertIn("没有可确认", await self.command("confirm", old))
        await self.command("input", "changed reason")
        new = (await self.draft())["confirmation"]["code"]
        self.assertNotEqual(new, old)
        self.assertIn("不匹配", await self.command("confirm", old))
        self.assertIn("不匹配", await self.command("confirm", "错误确认码"))
        # Bare text is blocked by standby and does not change the draft.
        before = await self.draft()
        self.event.text = "222"
        with self.assertRaisesRegex(PolicyError, "未进入会话"):
            await self.runtime.entries.ingress(self.event)
        self.assertEqual(before, await self.draft())
        await self.command("cancel")
        self.assertIn("没有有效", await self.command("confirm", new))
        self.assertEqual(await self.runtime.access.rules("admission"), [])

    async def test_expiry_version_conflict_and_host_change_require_a_new_preview(self):
        self.superadmin()
        await self.preview()
        draft = await self.draft()
        with patch("astrbot_plugin_task_workspace.access_wizard.time.time", return_value=draft["confirmation"]["expires"]):
            expired = await self.submit()
            self.assertIn("旧确认已作废", expired)
            self.assertIn("超过 5 分钟有效期", expired)
        self.assertNotIn("confirmation", await self.draft())
        await self.command("input", "fresh reason")
        await self.operation("admission", {**self.identity().scopes[0], "user_id": "333"}, {"enabled": True})
        self.assertIn("旧确认已作废", await self.submit())
        await self.command("input", "fresh again")
        self.runtime.access.settings["user_quotas"] = {"max_windows": 1}
        self.assertIn("旧确认已作废", await self.submit())
        await self.command("input", "idle draft")
        rows = await self.runtime.repo.query("SELECT updated_ts FROM access_drafts")
        with patch("astrbot_plugin_task_workspace.access_wizard.time.time", return_value=rows[0]["updated_ts"] + 1800):
            self.assertIn("没有有效", await self.submit())

    async def test_restart_and_concurrent_confirmation_commit_exactly_once(self):
        self.superadmin()
        await self.preview()
        draft = await self.draft()
        settings = copy.deepcopy(self.runtime.access.settings)
        # Separate connection and service simulate a second process/restart.
        second_store = Store(self.store.db_path)
        try:
            await second_store.migrate()
            from types import SimpleNamespace as NS
            service = AccessService(NS(repo=ProfileRepository(second_store), manager=self.manager,
                                       settings={"access": settings}))
            results = await asyncio.gather(
                self.submit(), service.command(self.event, "confirm", draft["confirmation"]["code"]))
            self.assertEqual(results[0], results[1])
            self.assertIn("已完成", results[0])
            self.assertEqual(len(await self.runtime.repo.query("SELECT * FROM access_audit")), 1)
            self.assertEqual(len(await self.runtime.repo.query("SELECT * FROM access_operations")), 1)
            self.assertEqual(await self.runtime.access.revision(), 1)
            self.assertEqual(results[0], await service.command(self.event, "confirm", draft["confirmation"]["code"]))
        finally:
            second_store.close()

    async def test_drafts_bind_full_identity_and_parallel_entry_menus_are_isolated(self):
        self.superadmin()
        other = self.admitted("admin", bot="bot-2")
        self.runtime.access.settings["super_admins"].append(self.identity(other).scopes[0])
        await self.preview()
        old = (await self.draft())["confirmation"]["code"]
        self.assertIn("没有有效", await self.command("confirm", old, other))
        await asyncio.gather(self.command("menu", event=other), self.command("audit", event=other))
        self.assertEqual(len(await self.runtime.repo.query("SELECT * FROM access_drafts")), 2)
        self.assertIn("已完成", await self.command("confirm", old))
        self.assertNotEqual((await self.draft())["step"], (await self.draft(other))["step"])
        # Same principal, different trusted delivery UMO must also remain isolated.
        changed = copy.copy(self.event)
        changed.unified_msg_origin = "p:FriendMessage:alternate"
        self.manager.config._cfg["allowed_sessions"].append(changed.unified_msg_origin)
        self.assertIn("没有有效", await self.command("confirm", old, changed))

    async def test_candidate_pagination_manual_input_and_cross_instance_restrictions(self):
        self.superadmin()
        for index in range(25):
            scope = dict(kind="user", platform="other", bot="remote", user_id=str(1000 + index))
            self.runtime.access.settings["admissions"].append(dict(target=scope, enabled=True))
        await self.command("menu")
        page = await self.command("choose", "2")
        self.assertIn("下一页：/access choose 11", page)
        self.assertEqual(len((await self.draft())["choices"]), 10)
        page = await self.command("choose", "11")
        self.assertIn("第 2/3 页", page)
        self.assertNotIn("other", page)
        self.assertNotIn("remote", page)
        self.assertIn("上一页：/access choose 12", page)
        chosen = (await self.draft())["choices"][0]
        await self.command("choose", "1")
        self.assertEqual((await self.draft())["target"], chosen)
        self.assertEqual(chosen["platform"], "other")
        preview = await self.command("input", "hidden metadata acceptance")
        self.assertNotIn("other", preview)
        self.assertNotIn("remote", preview)
        await self.command("back")
        await self.command("back")
        self.assertIn("格式", await self.command("input", "user other remote 123"))
        self.assertIn("编号须", await self.command("input", "user invalid"))
        self.assertNotIn("target", await self.draft())
        await self.command("input", "user 777")
        chosen = (await self.draft())["target"]
        self.assertEqual((chosen["platform"], chosen["bot"], chosen["user_id"]), ("p", "bot", "777"))

    async def test_host_disables_and_stricter_quota_survive_online_allow_and_quota(self):
        self.superadmin()
        user = self.admitted("222")
        self.runtime.access.settings["admissions"].append(dict(target=self.identity(user).scopes[0], enabled=False))
        self.assertIn("当前无法提交允许", await self.preview())
        self.assertIn("主机显式禁用", await self.submit())
        self.assertEqual(await self.runtime.access.rules("admission"), [])
        self.assertTrue(await self.runtime.access.decision(self.identity(user)))
        # A managed allow opens the entry without an independent config edit.
        self.manager.config._cfg["allowed_sessions"].remove(user.unified_msg_origin)
        self.runtime.access.settings["admissions"].pop()
        self.assertTrue(await self.runtime.access.decision(self.identity(user)))
        await self.preview()
        self.assertIn("无需重载", await self.submit())
        self.assertFalse(await self.runtime.access.decision(self.identity(user)))
        self.runtime.access.settings["quota_ceilings"] = {"max_windows": 5}
        self.runtime.access.settings["user_quotas"] = {"max_windows": 1}
        await self.command("menu")
        await self.command("choose", "4")
        await self.command("input", "user 222")
        await self.command("choose", "1")
        await self.command("input", "5")
        await self.command("choose", "2")
        await self.command("input", "stricter host quota test")
        self.assertIn("主机用户配额：会话数 1", await self.command("unknown"))
        await self.submit()
        await self.runtime.management.create(user)
        with self.assertRaisesRegex(PolicyError, "会话数量"):
            await self.runtime.management.create(user)

    async def test_old_release_preview_cannot_expand_entry_allowlists_after_upgrade(self):
        from dataclasses import asdict
        from astrbot_plugin_task_workspace.profiles import digest
        self.superadmin()
        await self.preview()
        draft = await self.draft()
        legacy_context = digest([self.runtime.access.settings, self.manager.config.enabled,
                                 self.manager.config.session_allowed(self.identity().umo)])
        code = draft['confirmation']['code']
        draft['confirmation']['fingerprint'] = digest([
            asdict(self.identity()), draft['operation'], legacy_context, code])
        await self.runtime.repo.query('UPDATE access_drafts SET payload=? WHERE entry_key=?',
                                      (canonical(draft), self.identity().key))
        self.assertIn('旧确认已作废', await self.command('confirm', code))
        self.assertEqual(await self.runtime.access.rules('admission'), [])

    async def test_group_and_unprivileged_commands_remain_local_and_do_not_read_rules(self):
        self.superadmin()
        group = self.admitted("admin", "444")
        self.assertIn("仅限获准私聊", await self.command(event=group))
        user = self.admitted("222")
        self.assertIn("本人权限", await self.command(event=user))
        self.assertNotIn("无需逐群授权", await self.command(event=user))
        for sub in ("choose", "input", "confirm", "list", "audit"):
            self.assertIn("没有治理权限", await self.command(sub, "1", user))
        self.assertEqual(await self.runtime.repo.query("SELECT * FROM access_drafts"), [])
        self.runtime.access.settings["admissions"] = []
        self.assertIn("准入已撤销", await self.command("confirm", "123"))

    async def test_handler_requires_explicit_access_command_and_bare_access_opens_menu(self):
        from astrbot_plugin_task_workspace.main import TaskWorkspace
        self.superadmin()
        plugin = object.__new__(TaskWorkspace)
        plugin.cid_runtime = self.runtime
        self.event.plain_result = lambda text: text
        self.event.text = "/access"
        results = [result async for result in plugin.access(self.event, rest="")]
        self.assertIn("私聊管理菜单", results[0])
        before = await self.draft()
        self.event.text = "access choose 2"
        results = [result async for result in plugin.access(self.event, "choose", rest="2")]
        self.assertIn("命令请以 /access 开头", results[0])
        self.assertEqual(before, await self.draft())
        # Waking may have stripped '/', retaining its trusted marker.
        self.event.set_extra("_cid_command_prefix", True)
        results = [result async for result in plugin.access(self.event, "choose", rest="2")]
        self.assertIn("选择目标", results[0])

    async def test_legacy_json_management_succeeds_in_standby_without_attaching(self):
        self.superadmin()
        operation = dict(action="admission", target={**self.identity().scopes[0], "user_id": "222"},
                         arguments={"enabled": True}, expected_revision=0, operation_id="legacy-test",
                         reason="compatibility acceptance")
        self.event.text = "/access manage " + canonical(operation)
        await self.runtime.entries.ingress(self.event)
        result = json.loads(await self.command("manage", canonical(operation)))
        self.assertEqual((result["status"], result["operation_id"], result["audit_id"]),
                         ("completed", "legacy-test", 1))
        self.assertEqual((await self.runtime.entries.get(self.identity()))["state"], "standby")
        self.assertEqual(self.cm.items, {})

    async def test_scope_filtered_rules_and_audit_never_show_other_groups(self):
        self.superadmin()
        admin = self.admitted("222")
        scope = dict(kind="group", platform="p", bot="bot", group_id="444")
        await self.operation("grant_admin", self.identity(admin).scopes[0], {"scopes": [scope]})
        for group in ("444", "555"):
            await self.operation("admission", {**scope, "kind": "member", "group_id": group, "user_id": "333"},
                                 {"enabled": True}, op="allow-" + group)
        for command in ("list", "audit"):
            text = await self.command(command, event=admin)
            self.assertIn("444", text)
            self.assertNotIn("555", text)
        await self.command("menu", event=admin)
        text = await self.command("choose", "2", admin)
        self.assertIn("444", text)
        self.assertNotIn("555", text)

    async def test_audit_failure_rolls_back_rule_operation_and_preserves_retry(self):
        self.superadmin()
        await self.preview()
        await self.runtime.repo.query("CREATE TRIGGER reject_audit BEFORE INSERT ON access_audit BEGIN SELECT RAISE(ABORT, 'secret-path'); END")
        result = await self.submit()
        self.assertIn("暂未完成", result)
        self.assertNotIn("secret-path", result)
        self.assertEqual(await self.runtime.access.rules("admission"), [])
        self.assertEqual(await self.runtime.access.revision(), 0)
        self.assertEqual((await self.draft())["step"], "preview")
        await self.runtime.repo.query("DROP TRIGGER reject_audit")
        self.assertIn("已完成", await self.submit())

    async def test_migration_seven_preserves_six_and_draft_survives_reopening(self):
        path = Path(self.tmp.name) / "schema-six.db"
        old = Store(path)
        try:
            with patch("astrbot_plugin_task_workspace.store.MIGRATIONS", MIGRATIONS[:6]):
                self.assertEqual(await old.migrate(), 6)
            old._connect().execute("INSERT INTO entry_states VALUES('entry','identity','standby','',3,4)")
            self.assertEqual(await old.migrate(), 7)
            self.assertEqual(await old.migrate(), 7)
            self.assertEqual(tuple(old._connect().execute("SELECT * FROM entry_states").fetchone()),
                             ("entry", "identity", "standby", "", 3, 4))
            old._connect().execute("INSERT INTO access_drafts VALUES('entry','identity','{}',1)")
        finally:
            old.close()
        reopened = Store(path)
        try:
            self.assertEqual(await reopened.migrate(), 7)
            self.assertEqual(reopened._connect().execute("SELECT payload FROM access_drafts").fetchone()[0], "{}")
        finally:
            reopened.close()
