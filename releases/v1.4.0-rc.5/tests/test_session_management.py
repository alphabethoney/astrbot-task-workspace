import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

import test_cid_policy
import test_cid_execution
from test_windows import Event, sandbox_loop
from astrbot_plugin_task_workspace.profiles import PolicyError, StateConflict
from astrbot_plugin_task_workspace.help_guidance import help_text, TOPICS
from astrbot.core.cid_runtime import conversation_delete, conversation_write, request_scope, CONVERSATION_DELETE, DASHBOARD_ACTOR
from astrbot.core.conversation_mgr import ConversationManager


class SessionTests(unittest.IsolatedAsyncioTestCase):
    loop_factory = staticmethod(sandbox_loop)
    profile = test_cid_policy.PolicyTests.profile
    freeze = test_cid_policy.PolicyTests.freeze
    asyncTearDown = test_cid_policy.PolicyTests.asyncTearDown

    async def asyncSetUp(self):
        await test_cid_policy.PolicyTests.asyncSetUp(self)
        self.cm.delete_conversation = AsyncMock(side_effect=self.delete_history)
        self.service = self.runtime.management

    async def delete_history(self, umo, cid):
        self.assertEqual(CONVERSATION_DELETE.get(), (umo, cid))
        self.cm.items.pop(cid, None)
        if self.cm.selected.get(umo) == cid:
            self.cm.selected.pop(umo, None)

    def operation(self, profile, action='delete', args=None, op='delete-once'):
        return dict(action=action, target_cid=profile.cid, arguments={'confirm':True} if args is None else args,
                    expected_revision=profile.revision, operation_id=op)

    async def test_delete_preview_requires_explicit_confirmation(self):
        p = await self.profile()
        text = await self.service.command(self.event, 'delete', p.cid, scope='session')
        self.assertIn('--confirm', text)
        self.assertIn('长期记忆', text)
        self.cm.delete_conversation.assert_not_awaited()
        for args in ({}, {'confirm':1}, {'confirm':'yes'}):
            with self.assertRaises(PolicyError):
                await self.service.execute(self.event, self.operation(p,args=args,op='op-'+str(args)))
        self.cm.delete_conversation.assert_not_awaited()

    async def test_delete_clears_history_context_cache_and_selection_not_other_window(self):
        p = await self.profile('target')
        frozen = await self.freeze(p)
        other = await self.profile('other')
        await self.service.remember(p)
        self.cm.items[p.cid].history = '[{"role":"user","content":"private"}]'
        await self.runtime.assembler.state(p.cid)
        await self.runtime.repo.query('INSERT INTO private_cache VALUES(?,?,?,?,?,?)',('key','admin',p.cid,1,9999999999,'{}'))
        await self.runtime.repo.query('INSERT INTO context_materials VALUES(?,?,?,?,?,?,?)', (p.cid,'material','1','test','data',1,'hash'))
        result = await self.service.execute(self.event, self.operation(p))
        self.assertEqual(result['status'],'deleted')
        self.assertNotIn(p.cid,self.cm.items)
        self.assertIn(other.cid,self.cm.items)
        self.assertEqual(self.cm.selected[p.umo],other.cid)
        for table in ('private_cache','context_states','context_materials','conversation_selections'):
            self.assertEqual(await self.runtime.repo.query(f'SELECT * FROM {table} WHERE cid=?',(p.cid,)),[])
        self.assertEqual((await self.runtime.repo.get(p.cid)).title,'[已删除]')
        self.assertEqual([x.cid for x in await self.runtime.repo.list()],['other'])
        self.assertEqual(len(await self.runtime.repo.list(include_deleted=True)),2)
        with self.assertRaises(PolicyError):
            await self.runtime.policy.validate(frozen)
        with self.assertRaises(PolicyError):
            await self.service.execute(self.event,self.operation(await self.runtime.repo.get(p.cid),'restore',{},'restore-denied'))

    async def test_delete_current_selection_enters_standby(self):
        p = await self.profile()
        await self.service.execute(self.event, self.operation(p))
        self.assertNotIn(p.umo, self.cm.selected)
        self.assertIsNone(CONVERSATION_DELETE.get())
        self.event.extras.clear()
        with self.assertRaisesRegex(PolicyError, '未进入会话'):
            await self.runtime.prepare(self.event)
        self.assertEqual(len(self.cm.items), 0)

    async def test_cross_owner_umo_and_model_delete_denied(self):
        p=await self.profile()
        with self.assertRaises(PolicyError):
            await self.service.execute(Event(sender='intruder'),self.operation(p,op='intruder'))
        other=Event();other.unified_msg_origin='different:FriendMessage:2'
        with self.assertRaises(PolicyError):
            await self.service.execute(other,self.operation(p,op='other-origin'))
        with self.assertRaises(PolicyError):
            await self.service.execute(self.event,self.operation(p,op='model'),source='model')
        self.cm.delete_conversation.assert_not_awaited()

    async def test_active_and_queued_requests_block_delete(self):
        for index,status in enumerate(('queued','running')):
            p=await self.profile('busy-'+status)
            snap=await self.freeze(p)
            await self.runtime.repo.query('UPDATE request_bindings SET status=? WHERE request_id=?',(status,snap['request_id']))
            with self.assertRaises(PolicyError):
                await self.service.execute(self.event,self.operation(p,op='busy-'+status))
            self.assertEqual((await self.runtime.repo.get(p.cid)).status,'active')
        self.cm.delete_conversation.assert_not_awaited()

    async def test_delete_is_idempotent_and_cas_checked(self):
        p=await self.profile()
        stale=self.operation(p,op='stale');stale['expected_revision']=0
        with self.assertRaises(StateConflict):await self.service.execute(self.event,stale)
        operation=self.operation(p)
        first=await self.service.execute(self.event,operation)
        self.assertEqual(await self.service.execute(self.event,operation),first)
        self.cm.delete_conversation.assert_awaited_once()
        forged=dict(operation,arguments={'confirm':False})
        with self.assertRaises(PolicyError):await self.service.execute(self.event,forged)

    async def test_interrupted_delete_recovered_without_touching_other_selection(self):
        p=await self.profile('target')
        other=await self.profile('other')
        original=self.cm.delete_conversation
        self.cm.delete_conversation=AsyncMock(side_effect=RuntimeError('temporary failure'))
        operation=self.operation(p)
        with self.assertRaises(RuntimeError):await self.service.execute(self.event,operation)
        self.assertEqual((await self.runtime.repo.get(p.cid)).status,'deleting')
        self.assertEqual(await self.runtime.repo.list(owner='admin',include_archived=True),[other])
        self.cm.delete_conversation=original
        await self.service.recover_deletions()
        self.assertEqual((await self.runtime.repo.get(p.cid)).status,'deleted')
        self.assertEqual(self.cm.selected[p.umo],other.cid)
        self.assertEqual((await self.service.execute(self.event,operation))['status'],'deleted')

    async def test_same_operation_retry_finishes_pending_delete(self):
        p=await self.profile()
        operation=self.operation(p)
        with patch.object(self.cm,'delete_conversation',AsyncMock(side_effect=RuntimeError('failure'))):
            with self.assertRaises(RuntimeError):await self.service.execute(self.event,operation)
        result=await self.service.execute(self.event,operation)
        self.assertEqual(result['status'],'deleted')

    async def test_core_delete_requires_dedicated_target_scope(self):
        p=await self.profile()
        cm=ConversationManager(NS());cm._cid_runtime=self.runtime
        with request_scope(self.context,self.event):
            with self.assertRaises(RuntimeError):await cm._cid_access(p.umo,p.cid,delete=True)
            with conversation_write(p.umo,p.cid):
                with self.assertRaises(RuntimeError):await cm._cid_access(p.umo,p.cid,delete=True)
        p.status='deleting';p.revision+=1
        await self.runtime.repo.replace(p,1)
        with conversation_delete(p.umo,'other'):
            with self.assertRaises(RuntimeError):await cm._cid_access(p.umo,p.cid,delete=True)
        with conversation_delete(p.umo,p.cid):
            await cm._cid_access(p.umo,p.cid,delete=True)
            with self.assertRaises(RuntimeError):await cm._cid_access(p.umo,p.cid)

    async def test_real_core_delete_preserves_other_selection_and_clears_current(self):
        from astrbot.core import sp
        target = await self.profile('target')
        other = await self.profile('other')
        cm = ConversationManager(NS(delete_conversation=AsyncMock()))
        cm._cid_runtime = self.runtime
        self.manager.cm = cm
        cm.session_conversations[target.umo] = other.cid
        prefs = {}
        async def put(umo, key, value): prefs[(umo, key)] = value
        async def get(umo, key, default=None): return prefs.get((umo,key),default)
        async def delete(umo, key): prefs.pop((umo,key),None)
        self.enterContext(patch.object(sp, 'session_put', side_effect=put))
        self.enterContext(patch.object(sp, 'session_get', side_effect=get))
        self.enterContext(patch.object(sp, 'session_remove', side_effect=delete))
        await sp.session_put(target.umo, 'sel_conv_id', other.cid)
        await self.service.execute(self.event, self.operation(target))
        cm.db.delete_conversation.assert_awaited_once_with(cid=target.cid)
        with request_scope(self.context,self.event):
            self.assertEqual(await cm.get_curr_conversation_id(target.umo), other.cid)
        self.assertEqual(await sp.session_get(target.umo, 'sel_conv_id'), other.cid)
        await self.service.execute(self.event, self.operation(other, op='delete-current'))
        self.assertIsNone(await cm.get_curr_conversation_id(other.umo))
        self.assertIsNone((await self.runtime.entries.get(__import__('astrbot_plugin_task_workspace.access',fromlist=['Identity']).Identity.event(self.event)))['cid'] or None)

    async def test_bulk_core_delete_cannot_bypass_pending_deletion(self):
        profile = await self.profile()
        profile.status = 'deleting'
        profile.revision += 1
        await self.runtime.repo.replace(profile, 1)
        db = NS(delete_conversations_by_user_id=AsyncMock())
        cm = ConversationManager(db)
        cm._cid_runtime = self.runtime
        with self.assertRaises(RuntimeError):
            await cm.delete_conversations_by_user_id(profile.umo)
        db.delete_conversations_by_user_id.assert_not_awaited()

    async def test_dashboard_delete_requires_host_mapping_and_confirmation(self):
        profile = await self.profile()
        token = DASHBOARD_ACTOR.set(NS(username='viewer', scopes=['data']))
        try:
            with self.assertRaises(PolicyError):
                await self.runtime.dashboard.execute(self.operation(profile))
            self.runtime.access.settings['dashboard_identities'] = {'viewer': profile.identity}
            with self.assertRaises(PolicyError):
                await self.runtime.dashboard.execute(self.operation(profile, args={}, op='preview'))
            result = await self.runtime.dashboard.execute(self.operation(profile))
            self.assertEqual(result['status'], 'deleted')
        finally:
            DASHBOARD_ACTOR.reset(token)

    async def test_startup_finishes_interrupted_deletion(self):
        from astrbot_plugin_task_workspace.cid_runtime import CidRuntime
        profile = await self.profile()
        with patch.object(self.cm, 'delete_conversation', AsyncMock(side_effect=RuntimeError('failure'))):
            with self.assertRaises(RuntimeError):
                await self.service.execute(self.event, self.operation(profile))
        restarted = CidRuntime(self.manager, self.context, self.runtime.settings)
        with patch.object(restarted.zhihu, 'initialize', AsyncMock()):
            await restarted.initialize()
        self.assertTrue(restarted.ready)
        self.assertEqual((await restarted.repo.get(profile.cid)).status, 'deleted')

    async def test_session_lists_modes_filters_ownership_and_ambiguous_ids(self):
        await self.profile('consult-1')
        await self.profile('consult-2')
        linux=await self.profile('linux-1','linux_local')
        archive=await self.profile('windows-1','windows_remote')
        archive.status='archived'
        await self.runtime.repo.replace(archive,1)
        await self.profile('private','consult','someone-else')
        active=await self.service.command(self.event,'list','',scope='session')
        self.assertIn('[Linux]',active);self.assertNotIn('private',active);self.assertNotIn('windows-1',active)
        all_windows=await self.service.command(self.event,'list','windows all',scope='session')
        self.assertIn('windows-',all_windows);self.assertNotIn('consult-',all_windows)
        with self.assertRaises(PolicyError):await self.service.command(self.event,'switch','consult-',scope='session')
        with self.assertRaises(PolicyError):await self.service.command(self.event,'switch','linux-1')
        with self.assertRaises(PolicyError):await self.service.command(self.event,'list','unknown',scope='session')
        self.assertIn('/session new',await self.service.command(self.event,'','',scope='session'))

    async def test_convenient_policy_commands_reuse_validation(self):
        p=await self.profile()
        await self.service.command(self.event,'provider',p.cid+' test-provider',scope='session')
        self.assertEqual((await self.runtime.repo.get(p.cid)).provider_id,'test-provider')
        await self.service.command(self.event,'memory',p.cid+' {"read":false,"write":false,"scope":"none"}',scope='session')
        self.assertEqual((await self.runtime.repo.get(p.cid)).memory_policy['scope'],'none')
        with self.assertRaises(PolicyError):await self.service.command(self.event,'tools',p.cid+' ["astrbot_execute_shell"]',scope='session')
        with self.assertRaises(PolicyError):await self.service.command(self.event,'skills',p.cid+' invalid',scope='session')


class WorkDeletionTests(unittest.IsolatedAsyncioTestCase):
    loop_factory=staticmethod(sandbox_loop)
    asyncSetUp=test_cid_execution.CidExecutionTests.asyncSetUp
    asyncTearDown=test_cid_execution.CidExecutionTests.asyncTearDown
    fake_cli=test_cid_execution.CidExecutionTests.fake_cli
    wait_job=test_cid_execution.CidExecutionTests.wait_job

    async def test_unknown_native_executions_block_delete_and_keep_audit(self):
        self.cm.delete_conversation=AsyncMock()
        service=self.runtime.management
        for status in ('running','background','cancel_requested','needs_reconciliation'):
            profile = await self.runtime.repo.get(self.ws.conversation_id)
            frozen = await self.runtime.policy.freeze(profile, Event(self.ws))
            rid=await self.native.ledger.reserve(self.ws,'scope',8,snapshot={'cid_binding':frozen})
            await self.native.ledger.query('UPDATE native_executions SET status=? WHERE id=?',(status,rid))
            p=await self.runtime.repo.get(self.ws.conversation_id)
            operation=dict(action='delete',target_cid=p.cid,arguments={'confirm':True},expected_revision=p.revision,operation_id='native-'+status)
            with self.assertRaises(PolicyError):await service.execute(Event(self.ws),operation)
            await self.native.ledger.finish(rid,'succeeded','retained-result')
        result=await service.command(Event(self.ws),'delete',p.cid+' --confirm',scope='session')
        self.assertIn('已删除',result)
        self.assertEqual(len(await self.native.ledger.query('SELECT * FROM native_executions')),4)
        self.assertEqual(await self.manager.list_workspaces(Event(self.win)),[await self.store.get_workspace(self.win.id)])
        from astrbot_plugin_task_workspace.manager import WorkspaceError
        with self.assertRaises(WorkspaceError):await self.manager.resolve(Event(self.ws),self.ws.id)
        self.cm.delete_conversation.assert_awaited_once()

    async def test_remote_execution_states_block_delete_and_keep_completed_run(self):
        self.cm.delete_conversation = AsyncMock()
        self.manager._spawn = lambda coroutine: coroutine.close()
        self.cfg._cfg['workspace_root'] = 'C:\\tasks'
        await self.router.submit(Event(self.win), 'codex remote window')
        run = (await self.store.list_runs(self.win.id))[0]
        profile = await self.runtime.repo.get(self.win.conversation_id)
        for status in ('queued', 'submitting', 'running', 'cancel_requested', 'needs_reconciliation'):
            await self.runtime.repo.query('UPDATE runs SET status=? WHERE id=?', (status, run.id))
            operation = dict(action='delete', target_cid=profile.cid, arguments={'confirm': True},
                             expected_revision=profile.revision, operation_id='remote-'+status)
            with self.assertRaises(PolicyError):
                await self.runtime.management.execute(Event(self.win), operation)
        self.cm.delete_conversation.assert_not_awaited()
        await self.runtime.repo.query("UPDATE runs SET status='succeeded' WHERE id=?", (run.id,))
        result = await self.runtime.management.command(
            Event(self.win), 'delete', profile.cid+' --confirm', scope='session')
        self.assertIn('已删除', result)
        retained = await self.store.get_run(run.id)
        self.assertEqual(retained.input_snapshot, run.input_snapshot)
        self.assertEqual(retained.status, 'succeeded')

    async def test_task_help_and_delete_entry_and_work_admin_gate(self):
        from astrbot_plugin_task_workspace.main import TaskWorkspace
        plugin=object.__new__(TaskWorkspace)
        plugin._manager=self.manager;plugin._cfg=self.cfg;plugin.native=self.native;plugin.cid_runtime=self.runtime
        text=await plugin._dispatch(Event(self.ws),'help','run')
        self.assertIn('--executor',text)
        self.cm.delete_conversation=AsyncMock()
        text=await plugin._dispatch(Event(self.ws),'delete',self.ws.id)
        self.assertIn('--confirm',text)
        self.cm.delete_conversation.assert_not_awaited()
        event=Event(self.ws);event.sender='unapproved'
        p=await self.runtime.repo.get(self.ws.conversation_id)
        with self.assertRaises(PolicyError):
            await self.runtime.management.execute(event,dict(action='delete',target_cid=p.cid,arguments={'confirm':True},expected_revision=p.revision,operation_id='member'))
        text=await plugin._dispatch(Event(self.ws),'delete',self.ws.id+' --confirm')
        self.assertIn('已删除',text)


class HelpTests(unittest.IsolatedAsyncioTestCase):
    loop_factory=staticmethod(sandbox_loop)

    async def test_builtin_help_uses_shared_guidance_without_topic_network_call(self):
        from astrbot.builtin_stars.builtin_commands.commands.help import HelpCommand
        from astrbot.api.event import MessageEventResult
        rendered = AsyncMock(return_value=MessageEventResult().file_image('/tmp/help.png').use_t2i(False))
        context=NS(_task_workspace_service=NS(available=True,cid_runtime=NS(ready=True,entries=NS(get=AsyncMock(return_value={"state":"attached"})),management=NS(help_text=help_text,help_result=rendered))))
        from astrbot_plugin_task_workspace.access import Identity
        context._task_workspace_service.cid_runtime.access = NS(identity_type=Identity)
        command=HelpCommand(context)
        command._query_astrbot_notice=AsyncMock(return_value='')
        command._build_reserved_command_lines=AsyncMock(return_value=['/new'])
        event=Event();event.set_result=lambda value:results.append(value)
        results=[]
        await command.help(event,'session')
        self.assertIn('/session delete',rendered.await_args.args[0])
        self.assertEqual(len(results[0].chain), 1)
        self.assertEqual(results[0].chain[0].type.value, 'Image')
        command._query_astrbot_notice.assert_not_awaited()
        results.clear()
        with patch('astrbot.builtin_stars.builtin_commands.commands.help.get_dashboard_version',AsyncMock(return_value='test')):
            await command.help(event)
        self.assertIn('/help session',rendered.await_args.args[0])

    async def test_all_public_topics_and_delete_scope_documented(self):
        for name in ('new','list','switch','info','rename','archive','restore','delete','usage','provider','persona','skills','tools','memory','run','executors','status','result','amend','cancel','reconcile','context','builtin','manage','search','render','zhihu','troubleshoot'):
            text=help_text('session',name)
            self.assertNotIn('未知帮助',text,name)
            self.assertIn('/',text,name)
        self.assertIn('长期记忆',help_text('session','delete'))
        self.assertIn('Windows',help_text('task'))
        self.assertIn('未知帮助',help_text('chat','typo'))
