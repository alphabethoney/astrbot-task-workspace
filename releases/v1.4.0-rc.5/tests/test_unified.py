import asyncio
import json
import os
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import test_windows
from test_windows import Event, workspace
from astrbot_plugin_task_workspace.task_router import TaskRouter, parse_run
from astrbot_plugin_task_workspace.manager import WorkspaceError
from astrbot_plugin_task_workspace.capabilities import prepare_tools
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.workspace_runtime import execution_key


class UnifiedTests(unittest.IsolatedAsyncioTestCase):
    loop_factory = staticmethod(test_windows.sandbox_loop)

    async def asyncTearDown(self):
        await test_windows.StoreAndServiceTests.asyncTearDown(self)

    async def asyncSetUp(self):
        await test_windows.StoreAndServiceTests.asyncSetUp(self)
        self.ws.cwd = self.tmp.name
        await self.store.update_workspace(self.ws.id, cwd=self.tmp.name)
        self.router = TaskRouter(self.manager, self.native)

    def fake_cli(self, content):
        script = Path(self.tmp.name) / 'fake_cli.py'
        script.write_text(content)
        self.cfg._cfg.update(linux_dsh_enabled=True, linux_dsh_binary=sys.executable,
                             linux_dsh_args=[str(script)])

    async def wait_job(self, rid):
        job = self.native.cli.jobs.get(rid)
        if job:
            await asyncio.wait_for(asyncio.shield(job), 4)
        return (await self.native.ledger.query('SELECT * FROM native_executions WHERE id=?', (rid,)))[0]

    async def test_cli_stdin_snapshot_switch_result(self):
        self.fake_cli('import sys,os\nprint("CWD="+os.getcwd())\nprint(sys.stdin.read())\n')
        prompt = 'literal `touch NEVER` $(touch NEVER) --option "quoted"'
        response = await self.router.submit(Event(self.ws), '--executor dsh ' + prompt)
        self.assertIn('已提交本机 dsh', response)
        row = (await self.native.ledger.query('SELECT * FROM native_executions'))[0]
        self.cm.get_curr_conversation_id.return_value = 'win-cid'
        row = await self.wait_job(row['id'])
        self.assertEqual(row['status'], 'succeeded')
        self.assertIn(prompt, row['result_text'])
        self.assertIn(self.tmp.name, row['result_text'])
        self.assertFalse((Path(self.tmp.name)/'NEVER').exists())
        snapshot = json.loads(row['input_snapshot'])
        self.assertEqual(snapshot['environment'], 'linux_local')
        result = await self.native.command(Event(self.win), 'result', row['id'])
        self.assertIn(prompt, result)
        denied = await self.native.command(Event(self.win, sender='intruder'), 'result', row['id'])
        self.assertNotIn(prompt, denied)

    async def test_cli_disable_missing_and_unsupported(self):
        self.cfg._cfg['linux_cli_enabled'] = False
        with self.assertRaisesRegex(WorkspaceError, '总开关'):
            await self.router.submit(Event(self.ws), '--executor codex test')
        self.cfg._cfg.update(linux_cli_enabled=True, linux_opencode_enabled=True,
                            linux_opencode_binary='/missing/executor')
        with self.assertRaisesRegex(WorkspaceError, '未安装'):
            await self.router.submit(Event(self.ws), 'opencode test')
        with self.assertRaisesRegex(WorkspaceError, 'Windows 当前仅支持'):
            await self.router.submit(Event(self.win), 'opencode test')
        self.assertEqual(await self.native.ledger.query('SELECT * FROM native_executions'), [])

    async def test_cli_cancellation_and_native_capacity(self):
        self.fake_cli('import sys,time\nsys.stdin.read()\ntime.sleep(30)\n')
        await self.router.submit(Event(self.ws), 'dsh slow')
        rid = (await self.native.ledger.query('SELECT id FROM native_executions'))[0]['id']
        for _ in range(100):
            if rid in self.native.cli.processes:
                break
            await asyncio.sleep(.01)
        self.assertIn(rid, self.native.cli.processes)
        process = self.native.cli.processes[rid]
        with self.assertRaisesRegex(RuntimeError, '仍有任务'):
            await self.native.begin(Event(self.ws), 'test-scope')
        message = await self.native.command(Event(self.win), 'cancel', rid)
        self.assertIn('已请求停止', message)
        row = await self.wait_job(rid)
        self.assertEqual(row['status'], 'cancelled')
        self.assertIsNotNone(process.returncode)

    async def test_cli_timeout_and_shutdown_no_replay(self):
        self.fake_cli('import sys,time\nsys.stdin.read()\ntime.sleep(30)\n')
        self.cfg._cfg['default_timeout_s'] = 1
        await self.router.submit(Event(self.ws), 'dsh timeout')
        rid = (await self.native.ledger.query('SELECT id FROM native_executions'))[0]['id']
        self.assertEqual((await self.wait_job(rid))['status'], 'timed_out')
        await self.router.submit(Event(self.ws), 'dsh stop')
        await self.native.close()
        rows = await self.native.ledger.query('SELECT status FROM native_executions')
        self.assertEqual({r['status'] for r in rows}, {'timed_out', 'interrupted'})

    async def test_flooding_cli_timeout_does_not_block_pipe_cleanup(self):
        self.fake_cli('import sys,os\nsys.stdin.read()\nwhile True: os.write(1,b"x"*8192)\n')
        self.cfg._cfg['default_timeout_s'] = 1
        rid = await self.native.cli.submit(Event(self.ws), self.ws, 'dsh', 'bounded output')
        row = await self.wait_job(rid)
        self.assertEqual(row['status'], 'timed_out')
        self.assertLessEqual(len(row['result_text']), 64000)
        self.assertNotIn(rid, self.native.cli.processes)

    async def test_shutdown_during_spawn_keeps_process_owned(self):
        self.fake_cli('import time\ntime.sleep(30)\n')
        original = asyncio.create_subprocess_exec
        spawned = asyncio.Event()
        processes = []
        async def delayed(*args, **kwargs):
            process = await original(*args, **kwargs)
            processes.append(process)
            spawned.set()
            await asyncio.sleep(.05)
            return process
        with patch('astrbot_plugin_task_workspace.local_cli.asyncio.create_subprocess_exec', side_effect=delayed):
            rid = await self.native.cli.submit(Event(self.ws), self.ws, 'dsh', 'stop during launch')
            await asyncio.wait_for(spawned.wait(), 2)
            await asyncio.wait_for(self.native.close(), 3)
        self.assertIsNotNone(processes[0].returncode)
        row = (await self.native.ledger.query('SELECT status FROM native_executions WHERE id=?', (rid,)))[0]
        self.assertEqual(row['status'], 'interrupted')

    async def test_cli_amendments_consumed_once_and_remote_routing(self):
        self.fake_cli('import sys\nprint(sys.stdin.read())\n')
        event = Event(self.ws)
        await self.manager.amend(event, 'next requirement')
        await self.router.submit(event, 'dsh explicit')
        row = (await self.native.ledger.query('SELECT * FROM native_executions'))[0]
        self.assertIn('next requirement', json.loads(row['input_snapshot'])['prompt'])
        self.assertEqual(await self.store.pending_unconsumed(self.ws.id), [])
        await self.wait_job(row['id'])
        self.manager.start_run = AsyncMock(return_value=NS(short_id='run_demo'))
        result = await self.router.submit(Event(self.win), '--executor codex remote work')
        self.assertIn('Windows', result)
        self.manager.start_run.assert_awaited_once()
        self.assertEqual(self.manager.start_run.call_args.args[1:], ('codex', 'remote work'))

    async def test_auxiliary_opt_in_and_revocation(self):
        tool = FunctionTool(name='render_latex_formula', description='render', parameters={})
        tools = ToolSet();tools.add_tool(tool)
        self.context.get_llm_tool_manager = lambda: NS(get_full_tool_set=lambda: tools)
        self.cfg._cfg['linux_auxiliary_tools'] = ['render_latex_formula', 'unlisted_tool']
        event = Event(self.ws)
        event.extras['_task_workspace_binding']['allowed_tools'].append('render_latex_formula')
        req = NS(func_tool=ToolSet(), system_prompt='', conversation=NS(cid=self.ws.conversation_id))
        await self.native.begin(event, execution_key(event))
        await self.native.restrict_request(event, req)
        self.assertIn('render_latex_formula', req.func_tool.names())
        await self.native.validate(event, tool='render_latex_formula')
        tool.active = False
        with self.assertRaisesRegex(RuntimeError, '不允许'):
            await self.native.validate(event, tool='render_latex_formula')
        prepare_tools(self.context, self.cfg, event.extras['_task_workspace_binding'], req)
        self.assertNotIn('render_latex_formula', req.func_tool.names())
        tool.active = True
        win_req = NS(func_tool=tools)
        prepare_tools(self.context, self.cfg, Event(self.win).extras['_task_workspace_binding'], win_req)
        self.assertFalse(win_req.func_tool.names())

    async def test_command_dispatch_and_revoked_before_spawn(self):
        from astrbot_plugin_task_workspace.main import TaskWorkspace
        self.fake_cli('import sys\nprint(sys.stdin.read())\n')
        plugin = object.__new__(TaskWorkspace)
        plugin._manager, plugin._cfg, plugin.native = self.manager, self.cfg, self.native
        response = await plugin._dispatch(Event(self.ws), 'run', '--executor=dsh actual route')
        self.assertIn('已提交本机', response)
        row = (await self.native.ledger.query('SELECT * FROM native_executions'))[0]
        self.assertEqual((await self.wait_job(row['id']))['status'], 'succeeded')
        # Mutation happens synchronously after reservation, before background spawn.
        reserve = self.native.ledger.reserve
        async def revoke(*args, **kwargs):
            rid = await reserve(*args, **kwargs)
            self.cfg._cfg['linux_dsh_enabled'] = False
            return rid
        with patch.object(self.native.ledger, 'reserve', side_effect=revoke):
            rid = await self.native.cli.submit(Event(self.ws), self.ws, 'dsh', 'revoked')
        row = await self.wait_job(rid)
        self.assertEqual(row['status'], 'failed')
        self.assertIn('已禁用', row['error'])

    async def test_remote_switches_and_queued_revocation(self):
        event = Event(self.win)
        for flag in ('windows_cli_enabled', 'windows_codex_enabled'):
            self.cfg._cfg[flag] = False
            with self.assertRaisesRegex(WorkspaceError, '已禁用'):
                await self.router.submit(event, '--executor codex test')
            self.cfg._cfg[flag] = True
        self.manager._spawn = lambda coro: coro.close()
        run = await self.manager.start_run(event, 'codex', 'queued', workspace=self.win)
        self.cfg._cfg['windows_cli_enabled'] = False
        self.manager.executor.submit = AsyncMock()
        await self.manager._drive_run(run.id)
        self.manager.executor.submit.assert_not_awaited()
        self.assertEqual((await self.store.get_run(run.id)).status, 'failed')

    async def test_cli_adapters_argv_stdin_and_bounded_output(self):
        script = Path(self.tmp.name) / 'adapter'
        script.write_text('#!' + sys.executable + '\n' +
            'import json,sys,os\n'
            'prompt=sys.stdin.read()\n'
            'if sys.argv[1]=="exec":\n'
            ' p=sys.argv[sys.argv.index("--output-last-message")+1]\n'
            ' open(p,"w").write(json.dumps({"argv":sys.argv[1:],"prompt":prompt}))\n'
            'else:\n'
            ' assert sys.argv[1:]==["run","--format","json"]\n'
            ' assert json.loads(os.environ["OPENCODE_PERMISSION"])["*"]=="allow"\n'
            ' for i in range(100): print(json.dumps({"type":"text","part":{"text":"x"*1000}}))\n')
        script.chmod(0o700)
        self.cfg._cfg.update(linux_codex_binary=str(script), linux_opencode_enabled=True,
                             linux_opencode_binary=str(script))
        rid = await self.native.cli.submit(Event(self.ws), self.ws, 'codex', 'literal input')
        row = await self.wait_job(rid)
        self.assertEqual(row['status'], 'succeeded')
        result = json.loads(row['result_text'])
        self.assertIn('literal input', result['prompt'])
        self.assertEqual(result['argv'][-1], '-')
        self.assertIn('approval_policy="never"', result['argv'])
        rid = await self.native.cli.submit(Event(self.ws), self.ws, 'opencode', 'bounded')
        row = await self.wait_job(rid)
        self.assertEqual(row['status'], 'succeeded')
        self.assertEqual(len(row['result_text']), 64000)
        self.assertLessEqual((Path(self.tmp.name)/rid/'answer.txt').stat().st_size, 64000)

    async def test_auxiliary_respects_session_plugin_selection(self):
        from astrbot.core.star.star import star_map
        from astrbot_plugin_task_workspace.capabilities import available_auxiliary
        tool = FunctionTool(name='render_latex_formula', description='render', parameters={})
        tool.handler_module_path = 'test.render'
        tools = ToolSet(); tools.add_tool(tool)
        self.context.get_llm_tool_manager = lambda: NS(get_full_tool_set=lambda: tools)
        self.cfg._cfg['linux_auxiliary_tools'] = [tool.name]
        event = Event(self.ws)
        metadata = NS(name='math_render', activated=True, reserved=False)
        with patch.dict(star_map, {'test.render': metadata}):
            event.plugins_name = []
            self.assertEqual(available_auxiliary(self.context, self.cfg, event), {})
            event.plugins_name = ['math_render']
            self.assertIn(tool.name, available_auxiliary(self.context, self.cfg, event))
            self.context.get_config = lambda **kw: {'plugin_set': []}
            self.assertEqual(available_auxiliary(self.context, self.cfg, event), {})


class ParserTests(unittest.TestCase):
    def test_executor_parameter_preserves_prompt(self):
        self.assertEqual(parse_run('--executor=codex hello  world', 'dsh'), ('codex', 'hello  world'))
        self.assertEqual(parse_run('plain requirement', 'opencode'), ('opencode', 'plain requirement'))
        with self.assertRaises(WorkspaceError):parse_run('--executor', 'codex')
        with self.assertRaises(WorkspaceError):parse_run('--shell test', 'codex')
