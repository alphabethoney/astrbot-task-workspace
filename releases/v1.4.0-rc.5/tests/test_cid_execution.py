import asyncio
import json
from pathlib import Path
import unittest
import sys
import importlib
from types import ModuleType
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from astrbot_plugin_task_workspace.cid_runtime import CidRuntime
from astrbot_plugin_task_workspace.profiles import PolicyError, ProfileRepository
from astrbot_plugin_task_workspace.store import Store, MIGRATIONS
from astrbot_plugin_task_workspace.window_policy import LINUX_TOOLS
from test_windows import Event, sandbox_loop
import test_windows
import test_unified


class CidExecutionTests(unittest.IsolatedAsyncioTestCase):
    loop_factory = staticmethod(sandbox_loop)
    fake_cli = test_unified.UnifiedTests.fake_cli
    wait_job = test_unified.UnifiedTests.wait_job
    asyncTearDown = test_windows.StoreAndServiceTests.asyncTearDown

    async def asyncSetUp(self):
        await test_unified.UnifiedTests.asyncSetUp(self)
        self.runtime = CidRuntime(self.manager, self.context, self.cfg._raw("cid_policy"))
        self.runtime.ready = True
        self.manager.cid_runtime = self.runtime
        self.context._task_workspace_service.cid_runtime = self.runtime
        profile = await self.runtime.repo.get(self.ws.conversation_id)
        from astrbot_plugin_task_workspace.access import Identity
        from dataclasses import asdict
        identity = Identity.event(Event(self.ws))
        self.runtime.access.settings['admissions'] = [{'target': identity.scopes[0], 'enabled': True}]
        for candidate in await self.runtime.repo.list():
            candidate.identity = asdict(identity)
            await self.runtime.repo.replace(candidate, candidate.revision)
        profile = await self.runtime.repo.get(self.ws.conversation_id)
        entry = await self.runtime.entries.get(identity)
        await self.runtime.entries.attach(identity, profile, entry['revision'])
        profile = await self.runtime.repo.get(self.ws.conversation_id)
        profile.cwd = self.tmp.name
        await self.runtime.repo.replace(profile, profile.revision)
        self.fake_cli('import sys\nprint(sys.stdin.read())\n')

    async def test_cli_keeps_frozen_cid_and_unknown_usage_after_switch(self):
        event = Event(self.ws)
        await self.router.submit(event, 'dsh original window input')
        row = (await self.native.ledger.query('SELECT * FROM native_executions'))[0]
        self.cm.get_curr_conversation_id.return_value = 'win-cid'
        row = await self.wait_job(row['id'])
        self.assertEqual(row['status'], 'succeeded')
        frozen = json.loads(row['input_snapshot'])['cid_binding']
        self.assertEqual(frozen['cid'], self.ws.conversation_id)
        usage = (await self.runtime.repo.query('SELECT * FROM model_requests'))[0]
        self.assertEqual((usage['cid'], usage['execution_id'], usage['purpose']),
                         (self.ws.conversation_id, row['id'], 'local_cli'))
        attempt = (await self.runtime.repo.query('SELECT * FROM model_attempts'))[0]
        self.assertEqual((attempt['status'], attempt['sent']), ('completed', 1))
        self.assertIsNone(attempt['input_tokens'])
        self.assertIsNone(attempt['cost'])
        result = await self.native.command(Event(self.win), 'result', row['id'])
        self.assertIn('original window input', result)

    async def test_fake_cli_continues_after_exit_and_result_requires_explicit_reentry(self):
        from astrbot_plugin_task_workspace.access import Identity
        from astrbot_plugin_task_workspace.notify import Notifier
        self.fake_cli('import sys,time\ntext=sys.stdin.read()\ntime.sleep(.15)\nprint(text)\n')
        self.manager.notifier = notifier = Notifier(self.store, self.context)
        event = Event(self.ws)
        rid = await self.native.cli.submit(event, self.ws, 'dsh', 'retained task body')
        await self.runtime.entries.exit(event)
        total, _ = await self.runtime.repo.transaction(lambda conn: self.store.cid_counts(conn, self.ws.owner_user_id))
        self.assertEqual(total, 1)
        result = await self.wait_job(rid)
        self.assertEqual(result['status'], 'succeeded')
        self.assertIn('retained task body', result['result_text'])
        sender = AsyncMock()
        await notifier.flush_once(sender=sender)
        sender.assert_not_awaited()
        with self.assertRaisesRegex(PolicyError, '未进入会话'):
            await self.native.command(Event(self.ws), 'result', rid)
        identity = Identity.event(event)
        state = await self.runtime.entries.get(identity)
        await self.runtime.entries.attach(identity, await self.runtime.repo.get(self.ws.conversation_id), state['revision'])
        response = await self.native.command(Event(self.ws), 'result', rid)
        self.assertIn('retained task body', response)
        await notifier.flush_once(sender=sender)
        sender.assert_not_awaited()

    async def test_cid_revocation_between_reservation_and_launch(self):
        reserve = self.native.ledger.reserve
        async def revoke(*args, **kwargs):
            rid = await reserve(*args, **kwargs)
            profile = await self.runtime.repo.get(self.ws.conversation_id)
            profile.status = 'archived'
            profile.revision += 1
            await self.runtime.repo.replace(profile, profile.revision-1)
            return rid
        with patch.object(self.native.ledger, 'reserve', side_effect=revoke):
            with self.assertRaisesRegex(PolicyError, '归档'):
                await self.native.cli.submit(Event(self.ws), self.ws, 'dsh', 'denied')
        row = (await self.native.ledger.query('SELECT * FROM native_executions'))[0]
        self.assertEqual(row['status'], 'failed')
        self.assertFalse(self.native.cli.processes)
        self.assertEqual(await self.runtime.repo.query('SELECT * FROM model_attempts'), [])

    async def test_cli_occupies_durable_quota_and_cancel_uses_original_window(self):
        self.fake_cli('import sys,time\nsys.stdin.read()\ntime.sleep(30)\n')
        rid = await self.native.cli.submit(Event(self.ws), self.ws, 'dsh', 'slow')
        for _ in range(100):
            if rid in self.native.cli.processes:
                break
            await asyncio.sleep(.01)
        total, owned = await self.runtime.repo.transaction(
            lambda c: self.store.cid_counts(c, self.ws.owner_user_id))
        self.assertEqual((total, owned), (1, 1))
        response = await self.native.command(Event(self.win), 'cancel', rid)
        self.assertIn('已请求停止', response)
        self.assertEqual((await self.wait_job(rid))['status'], 'cancelled')
        total, _ = await self.runtime.repo.transaction(
            lambda c: self.store.cid_counts(c, self.ws.owner_user_id))
        self.assertEqual(total, 0)
        attempt = (await self.runtime.repo.query('SELECT * FROM model_attempts'))[0]
        self.assertEqual(attempt['status'], 'unknown')
        self.assertIsNone(attempt['cost'])

    async def test_linux_auxiliary_configuration_is_inherited_and_revocable(self):
        self.cfg._cfg['linux_auxiliary_tools'] = ['render_latex_formula', 'plot_multiple']
        self.runtime.settings['auxiliary_tools'] = {'linux_local': []}
        tools = self.runtime.default_tools('linux_local')
        self.assertTrue(LINUX_TOOLS <= set(tools))
        self.assertIn('render_latex_formula', tools)
        self.assertIn('plot_multiple', tools)
        windows_tools = self.runtime.default_tools('windows_remote')
        self.assertIn('render_latex_formula', windows_tools)
        self.assertIn('zhihu_query', windows_tools)
        self.assertFalse(LINUX_TOOLS & set(windows_tools))
        self.assertNotIn('plot_multiple', windows_tools)
        profile = await self.runtime.repo.get(self.ws.conversation_id)
        profile.tool_policy = {'allowed_tools': tools}
        await self.runtime.repo.replace(profile, profile.revision)
        frozen = await self.runtime.policy.freeze(profile, Event(self.ws))
        await self.runtime.policy.validate(frozen, tool='plot_multiple')
        self.cfg._cfg['linux_auxiliary_tools'] = []
        with self.assertRaisesRegex(PolicyError, '撤销'):
            await self.runtime.policy.validate(frozen, tool='plot_multiple')
        await self.runtime.policy.validate(frozen, tool='astrbot_execute_shell')

    async def test_migrations_v3_and_v4_preserve_execution_and_linux_grants(self):
        for version in (3, 4):
            old = Store(Path(self.tmp.name) / f'old-{version}.sqlite')
            try:
                with patch('astrbot_plugin_task_workspace.store.MIGRATIONS', MIGRATIONS[:version]):
                    await old.migrate()
                conn = old._connect()
                conn.execute("INSERT INTO workspaces(id,id_prefix,owner_user_id,umo,conversation_id,title,created_ts,updated_ts,environment) VALUES('old','old','admin','p:FriendMessage:1','old-cid','legacy',1,1,'linux_local')")
                conn.execute("INSERT INTO native_executions(id,workspace_id,owner,scope,status,created_ts) VALUES('local_old','old','admin','scope','succeeded',1)")
                if version == 4:
                    conn.execute("UPDATE native_executions SET executor='codex',input_snapshot='{\"prompt\":\"legacy\"}'")
                self.assertEqual(await old.migrate(), 7)
                self.cfg._cfg['linux_auxiliary_tools'] = ['render_latex_formula']
                repo = ProfileRepository(old)
                await repo.import_workspaces(self.runtime.default_tools)
                profile = await repo.get('old-cid')
                self.assertIn('render_latex_formula', profile.tool_policy['allowed_tools'])
                self.assertTrue(LINUX_TOOLS <= set(profile.tool_policy['allowed_tools']))
                row = conn.execute('SELECT * FROM native_executions').fetchone()
                self.assertEqual(row['status'], 'succeeded')
                self.assertEqual(row['executor'], 'codex' if version == 4 else 'native')
                if version == 4:
                    self.assertEqual(json.loads(row['input_snapshot']), {'prompt': 'legacy'})
            finally:
                old.close()

    async def test_remote_submission_ledger_does_not_invent_token_usage(self):
        profile = await self.runtime.repo.get(self.win.conversation_id)
        snapshot = await self.runtime.policy.freeze(profile, Event(self.win))
        attempt, logical = await self.runtime.usage.plan_execution(
            snapshot, 'run_test', 'codex', 'remote request', 'remote_cli')
        await self.runtime.usage.dispatch_execution(snapshot, attempt, logical)
        await self.runtime.usage.finish_execution('run_test', 'succeeded')
        row = (await self.runtime.repo.query('SELECT * FROM model_attempts'))[0]
        self.assertEqual(row['status'], 'completed')
        self.assertEqual(row['sent'], 1)
        self.assertIsNone(row['input_tokens'])
        self.assertIsNone(row['cost'])

    async def test_windows_router_keeps_permission_and_records_remote_boundary(self):
        self.manager._spawn = lambda coroutine: coroutine.close()
        self.cfg._cfg['workspace_root'] = 'C:\\tasks'
        await self.router.submit(Event(self.win), 'codex remote window')
        run = (await self.store.list_runs(self.win.id))[0]
        await self.manager._drive_run(run.id)
        completed = await self.store.get_run(run.id)
        self.assertEqual(completed.status, 'succeeded')
        self.assertEqual(self.manager.executor.submitted[0]['permission'], 'workspace-write')
        request = (await self.runtime.repo.query('SELECT * FROM model_requests'))[0]
        self.assertEqual((request['cid'], request['purpose']), (self.win.conversation_id, 'remote_cli'))
        attempt = (await self.runtime.repo.query('SELECT * FROM model_attempts'))[0]
        self.assertEqual((attempt['status'], attempt['sent']), ('completed', 1))
        self.assertIsNone(attempt['cost'])

    @unittest.skipUnless((Path(__file__).resolve().parents[1] / 'plugins/astrbot_plugin_math_render/main.py').is_file(), 'Optional integration is not bundled in the public package')
    async def test_legacy_linux_plot_stays_usable_and_windows_cannot_gain_it(self):
        # Load unchanged support modules alongside the staged Math Render entry.
        package = ModuleType('cid_test_math')
        root = Path(__file__).resolve().parents[1]
        package.__path__ = [str(root / 'plugins/astrbot_plugin_math_render'),
                            str(root.parents[1] / 'data/plugins/astrbot_plugin_math_render')]
        with patch.dict(sys.modules, {'cid_test_math': package}):
            MathRenderPlugin = importlib.import_module('cid_test_math.main').MathRenderPlugin
        from astrbot.core.agent.tool import FunctionTool, ToolSet
        from astrbot.core.cid_runtime import request_scope
        tools = ToolSet()
        tool = FunctionTool(name='plot_multiple', description='legacy', parameters={})
        tools.add_tool(tool)
        self.context.get_llm_tool_manager = lambda: NS(get_full_tool_set=lambda: tools)
        self.cfg._cfg['linux_auxiliary_tools'] = ['plot_multiple']
        profile = await self.runtime.repo.get(self.ws.conversation_id)
        profile.tool_policy['allowed_tools'].append('plot_multiple')
        await self.runtime.repo.replace(profile, profile.revision)
        event = Event(self.ws)
        frozen = await self.runtime.policy.freeze(profile, event)
        event.set_extra('_task_workspace_binding', frozen)
        plugin = object.__new__(MathRenderPlugin)
        plugin.context = self.context
        plugin._plot_lock = None
        expected = NS(path='legacy-image')
        plugin.plotter = NS(plot_multiple=lambda *a, **kw: expected)
        with request_scope(self.context, event):
            actual = await plugin._run_plotter('plot_multiple', 'x;x*x')
        self.assertIs(actual, expected)
        windows = await self.runtime.repo.get(self.win.conversation_id)
        windows.tool_policy['allowed_tools'].append('plot_multiple')
        await self.runtime.repo.replace(windows, windows.revision)
        event = Event(self.win)
        event.set_extra('_task_workspace_binding', await self.runtime.policy.freeze(windows, event))
        with request_scope(self.context, event):
            with self.assertRaises(PolicyError):
                await plugin._run_plotter('plot_multiple', 'x;x*x')

    async def test_remote_switch_revoked_during_ledger_write_prevents_dispatch(self):
        self.manager._spawn = lambda coroutine: coroutine.close()
        self.cfg._cfg['workspace_root'] = 'C:\\tasks'
        await self.router.submit(Event(self.win), 'codex revoked before submit')
        run = (await self.store.list_runs(self.win.id))[0]
        plan = self.runtime.usage.plan_execution
        async def revoke(*args, **kwargs):
            result = await plan(*args, **kwargs)
            self.cfg._cfg['windows_cli_enabled'] = False
            return result
        with patch.object(self.runtime.usage, 'plan_execution', side_effect=revoke):
            await self.manager._drive_run(run.id)
        self.assertEqual(self.manager.executor.submitted, [])
        self.assertEqual((await self.store.get_run(run.id)).status, 'failed')
        attempt = (await self.runtime.repo.query('SELECT * FROM model_attempts'))[0]
        self.assertEqual((attempt['status'], attempt['sent']), ('interrupted', 0))
        self.assertIsNone(attempt['cost'])
