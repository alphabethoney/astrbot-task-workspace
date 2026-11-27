"""Exercise actual ingress, transport and HTTP wiring with isolated identities."""
import asyncio
import builtins
import copy
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
from types import ModuleType, SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse

import test_access_entries as fixtures
from astrbot.core import cid_runtime as core_cid
from astrbot.core.cid_runtime import DASHBOARD_ACTOR, request_scope
from astrbot.core.conversation_mgr import ConversationManager
from astrbot.core.pipeline.waking_check import stage as waking
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.dashboard.api import conversations as api
from astrbot.dashboard.api.auth import AuthContext
from astrbot.dashboard.responses import ApiError
from astrbot_plugin_task_workspace.access_config import validate_access_config
from astrbot_plugin_task_workspace.native import NativeLedger, NativeService
from astrbot_plugin_task_workspace.profiles import PolicyError
from test_windows import sandbox_loop

ROOT = Path(__file__).resolve().parents[1]


class BoundaryTests(unittest.IsolatedAsyncioTestCase):
    loop_factory = staticmethod(sandbox_loop)
    asyncSetUp = fixtures.AccessEntryTests.asyncSetUp
    asyncTearDown = fixtures.AccessEntryTests.asyncTearDown
    profile = fixtures.AccessEntryTests.profile
    freeze = fixtures.AccessEntryTests.freeze
    identity = fixtures.AccessEntryTests.identity
    admitted = fixtures.AccessEntryTests.admitted
    superadmin = fixtures.AccessEntryTests.superadmin
    operation = fixtures.AccessEntryTests.operation

    def stage_event(self, text='ordinary', group='', user='admin'):
        event = self.admitted(user=user, group=group)
        event.message_str = text
        event.get_message_str = lambda: event.message_str
        event.get_messages = lambda: []
        event.get_platform_name = lambda: 'aiocqhttp'
        event._extras = event.extras
        event.get_extra = lambda name=None, default=None: event.extras.get(name, default) if name is not None else event.extras
        event.stop_event = Mock()
        event.send = AsyncMock()
        event.plain_result = lambda text: text
        return event

    async def stage(self):
        stage = waking.WakingCheckStage()
        await stage.initialize(NS(astrbot_config={
            'admins_id': [], 'wake_prefix': ['/'], 'platform_settings': {},
            'plugin_set': ['*']}, plugin_manager=NS(context=self.context)))
        return stage

    async def test_private_platform_whitelist_requires_full_session_not_raw_user_id(self):
        from astrbot.core.pipeline.whitelist_check.stage import WhitelistCheckStage
        stage = WhitelistCheckStage()
        event = self.stage_event('/help', user='ordinary-person')
        event.role = 'member'
        for allowed, blocked in (([event.get_sender_id()], True),
                                 ([event.unified_msg_origin], False)):
            await stage.initialize(NS(astrbot_config={'platform_settings': {
                'enable_id_white_list': True, 'id_whitelist': allowed,
                'wl_ignore_admin_on_group': False, 'wl_ignore_admin_on_friend': False,
                'id_whitelist_log': False}}))
            event.stop_event.reset_mock()
            await stage.process(event)
            self.assertEqual(event.stop_event.called, blocked)

    def unlisted(self, user='new-user', group=''):
        event = self.stage_event('/chat', group=group, user=user)
        event.role = 'member'
        self.manager.config._cfg['allowed_sessions'].remove(event.unified_msg_origin)
        self.runtime.access.settings['admissions'].pop()
        return event

    async def managed_transport(self, event):
        from astrbot.core.pipeline.whitelist_check.stage import WhitelistCheckStage
        stage = WhitelistCheckStage()
        await stage.initialize(NS(plugin_manager=NS(context=self.context),
            astrbot_config={'platform_settings': {
                'enable_id_white_list': True, 'id_whitelist': ['unrelated:FriendMessage:123'],
                'wl_ignore_admin_on_group': False, 'wl_ignore_admin_on_friend': False,
                'id_whitelist_log': False}}))
        event.stop_event.reset_mock()
        await stage.process(event)
        return not event.stop_event.called

    async def test_group_admission_atomically_opens_both_allowlists_without_reload(self):
        self.superadmin()
        member = self.unlisted('member-a', 'new-group')
        peer = self.unlisted('member-b', 'new-group')
        item = self.identity(member).scopes[1]
        self.assertFalse(await self.managed_transport(member))
        self.assertTrue(await self.runtime.access.decision(self.identity(member)))
        await self.operation('admission', item, {'enabled': True}, op='open-group')
        for event in (member, peer):
            self.assertTrue(await self.managed_transport(event))
            await self.runtime.access.require(self.identity(event))
            await self.runtime.repo.transaction(lambda conn: self.runtime.access.require_sync(conn, self.identity(event)))
        # Transport scope is still the full trusted platform and robot identity.
        for getter in ('get_self_id', 'get_platform_id'):
            original = getattr(peer, getter)
            setattr(peer, getter, lambda: 'other-instance')
            self.assertFalse(await self.managed_transport(peer))
            self.assertTrue(await self.runtime.access.decision(self.identity(peer)))
            setattr(peer, getter, original)
        self.assertNotIn(member.unified_msg_origin, self.manager.config.allowed_sessions)
        for table in ('conversation_profiles', 'model_requests', 'entry_states'):
            self.assertEqual(await self.runtime.repo.query(f'SELECT * FROM {table}'), [])
        # Reconstructing the service reads the same committed allowlist, no replay.
        from astrbot_plugin_task_workspace.cid_runtime import CidRuntime
        restarted = CidRuntime(self.manager, self.context, self.runtime.settings)
        self.assertTrue(await restarted.access.managed_entry_allowed(self.identity(member)))
        await self.operation('admission', item, {'enabled': False}, op='close-group')
        self.assertFalse(await self.managed_transport(member))
        self.assertFalse(await restarted.access.managed_entry_allowed(self.identity(member)))
        self.assertTrue(await self.runtime.access.decision(self.identity(member)))

    async def test_member_admission_opens_only_member_and_user_grant_only_private_entry(self):
        self.superadmin()
        member = self.unlisted('member-a', 'new-group')
        peer = self.unlisted('member-b', 'new-group')
        private = self.unlisted('member-a')
        other_group = self.unlisted('member-a', 'other-group')
        item = self.identity(member).scopes[-1]
        await self.operation('admission', item, {'enabled': True}, op='open-member')
        self.assertTrue(await self.managed_transport(member))
        await self.runtime.access.require(self.identity(member))
        for event in (peer, private, other_group):
            self.assertFalse(await self.managed_transport(event))
            self.assertTrue(await self.runtime.access.decision(self.identity(event)))
        await self.operation('admission', self.identity(private).scopes[0], {'enabled': True}, op='open-user')
        self.assertTrue(await self.managed_transport(private))
        await self.runtime.access.require(self.identity(private))
        self.assertFalse(await self.managed_transport(other_group))
        self.assertTrue(await self.runtime.access.decision(self.identity(other_group)))
        await self.operation('admission', item, {'enabled': False}, op='close-member')
        self.assertFalse(await self.managed_transport(member))
        self.assertTrue(await self.managed_transport(private))
        with self.assertRaisesRegex(PolicyError, '所有者'):
            await self.runtime.access.require(self.identity(private), 'linux_local')

    async def test_managed_allowlist_respects_host_disable_service_failure_and_audit_rollback(self):
        self.superadmin()
        event = self.unlisted('member', 'new-group')
        item = self.identity(event).scopes[1]
        self.runtime.access.settings['admissions'].append({'target': item, 'enabled': False})
        with self.assertRaisesRegex(PolicyError, '主机显式禁用'):
            await self.operation('admission', item, {'enabled': True}, op='host-denied')
        self.assertFalse(await self.managed_transport(event))
        self.runtime.access.settings['admissions'].pop()
        await self.runtime.repo.query("CREATE TRIGGER fail_admission_audit BEFORE INSERT ON access_audit BEGIN SELECT RAISE(ABORT,'synthetic audit failure'); END")
        with self.assertRaises(Exception):
            await self.operation('admission', item, {'enabled': True}, op='audit-rollback')
        self.assertEqual(await self.runtime.access.rules('admission'), [])
        self.assertFalse(await self.managed_transport(event))
        await self.runtime.repo.query('DROP TRIGGER fail_admission_audit')
        await self.operation('admission', item, {'enabled': True}, op='audit-rollback')
        self.assertTrue(await self.managed_transport(event))
        self.runtime.ready = False
        self.assertFalse(await self.managed_transport(event))
        self.runtime.ready = True
        self.manager.config._cfg['enabled'] = False
        self.assertFalse(await self.managed_transport(event))

    async def test_managed_private_entry_retains_independent_workspace_owner_gate(self):
        from astrbot_plugin_task_workspace.manager import WorkspaceManager
        self.superadmin()
        event = self.unlisted('new-owner')
        item = self.identity(event).scopes[0]
        await self.operation('admission', item, {'enabled': True}, op='open-owner')
        self.manager._shutting_down = False
        self.manager.entry_allowed = lambda e: WorkspaceManager.entry_allowed(self.manager, e)
        self.assertIn('所有者', WorkspaceManager.check_access(self.manager, event))
        self.runtime.access.settings['workspace_owners'].append(item)
        self.assertEqual(WorkspaceManager.check_access(self.manager, event), '')
        # Admission permits explicit consultation without loading any model.
        await self.runtime.entries.ingress(event)
        await self.runtime.management.command(event, '', '')
        self.assertTrue(await self.runtime.entries.selected(event))
        self.assertEqual(await self.runtime.repo.query('SELECT * FROM model_requests'), [])
        await self.operation('admission', item, {'enabled': False}, op='revoke-owner')
        self.assertTrue(WorkspaceManager.check_access(self.manager, event))

    async def test_scoped_admin_can_open_member_but_cannot_open_another_group(self):
        self.superadmin()
        admin = self.admitted('scoped-admin')
        member = self.unlisted('member', 'managed-group')
        outsider = self.unlisted('member', 'unmanaged-group')
        await self.operation('grant_admin', self.identity(admin).scopes[0],
            {'scopes': [self.identity(member).scopes[1]]}, op='appoint-scoped')
        await self.operation('admission', self.identity(member).scopes[-1], {'enabled': True},
            identity=self.identity(admin), op='scoped-allow')
        self.assertTrue(await self.managed_transport(member))
        with self.assertRaises(PolicyError):
            await self.operation('admission', self.identity(outsider).scopes[1], {'enabled': True},
                identity=self.identity(admin), op='scope-escape')
        self.assertFalse(await self.managed_transport(outsider))

    async def test_ordinary_private_user_help_entry_reply_and_work_denial(self):
        from astrbot.builtin_stars.builtin_commands.commands.help import HelpCommand
        from astrbot_plugin_task_workspace.main import TaskWorkspace
        stage = await self.stage()
        event = self.stage_event('/help', user='ordinary-person')
        event.role = 'member'
        event.set_result = Mock()
        helper = HelpCommand(self.context)
        helper._query_astrbot_notice = AsyncMock(side_effect=AssertionError('remote notice'))
        with patch.object(waking.star_handlers_registry, 'get_handlers_by_event_type', return_value=[]), \
             patch.object(waking.SessionPluginManager, 'filter_handlers_by_session', AsyncMock(return_value=[])):
            await stage.process(event)
        await helper.help(event)
        result = event.set_result.call_args.args[0]
        self.assertTrue(result.chain)
        self.assertTrue(await self.runtime.entries.can_send(event))
        self.assertEqual(await self.runtime.repo.list(), [])
        self.assertEqual(await self.runtime.access.role(self.identity(event)), ('user', 'user'))
        event.extras.clear()
        event.message_str = '/chat'
        await self.runtime.entries.ingress(event)
        plugin = object.__new__(TaskWorkspace)
        plugin.cid_runtime = self.runtime
        self.assertEqual(len([x async for x in plugin.chat(event, '', rest='')]), 1)
        cid = await self.runtime.entries.selected(event)
        self.assertTrue(await self.runtime.entries.can_send(event))
        event.extras.clear()
        event.message_str = 'synthetic consultation question'
        await self.runtime.entries.ingress(event)
        async with self.runtime.request_slot(event):
            self.assertTrue(await self.runtime.entries.can_send(event))
        self.assertEqual(await self.runtime.entries.selected(event), cid)
        self.assertTrue(await self.runtime.access.decision(self.identity(event), 'linux_local'))
        self.assertTrue(await self.runtime.access.decision(self.identity(event), 'windows_remote'))

    async def test_unwoken_group_skips_ingress_and_passive_filter_evaluation(self):
        stage, event = await self.stage(), self.stage_event(group='g1')
        with patch.object(self.runtime.entries, 'ingress', AsyncMock()) as ingress, \
             patch.object(waking.star_handlers_registry, 'get_handlers_by_event_type') as handlers:
            await stage.process(event)
        event.stop_event.assert_called_once()
        ingress.assert_not_awaited()
        handlers.assert_not_called()
        self.assertEqual(await self.runtime.repo.list(), [])

    async def test_group_task_commands_are_silent_before_entry_or_handlers(self):
        for private in (False, True):
            for text in ('/task', '/task help', '/task exit', '/task run payload', '/TASK info'):
                stage = await self.stage()
                event = self.stage_event(text, group='' if private else 'g1')
                if not private:
                    event.get_messages = lambda: [waking.At(qq='bot')]
                with patch.object(self.runtime.entries, 'ingress', AsyncMock()) as ingress, \
                     patch.object(self.runtime.access, 'role', AsyncMock(return_value=('super_admin', 'super_admin'))), \
                     patch.object(waking.star_handlers_registry, 'get_handlers_by_event_type', return_value=[]) as handlers, \
                     patch.object(waking.SessionPluginManager, 'filter_handlers_by_session', AsyncMock(return_value=[])):
                    await stage.process(event)
                self.assertEqual(ingress.await_count, int(private))
                self.assertEqual(handlers.call_count, int(private))
                event.send.assert_not_awaited()
        self.assertEqual(await self.runtime.repo.list(), [])

    async def test_private_user_task_is_silent_even_with_existing_attachment_or_platform_admin(self):
        for role in ('user', 'group_user'):
            for text in ('/task', '/task help', '/task exit', '/task run payload'):
                stage, event = await self.stage(), self.stage_event(text)
                event.role = 'admin'
                with patch.object(self.runtime.access, 'role', AsyncMock(return_value=('user', role))), \
                     patch.object(self.runtime.entries, 'ingress', AsyncMock()) as ingress, \
                     patch.object(waking.star_handlers_registry, 'get_handlers_by_event_type') as handlers:
                    await stage.process(event)
                event.stop_event.assert_called_once()
                event.send.assert_not_awaited()
                ingress.assert_not_awaited()
                handlers.assert_not_called()
        from astrbot_plugin_task_workspace.main import TaskWorkspace
        plugin = object.__new__(TaskWorkspace)
        plugin.cid_runtime = self.runtime
        plugin._dispatch = AsyncMock()
        with patch.object(self.runtime.access, 'role', AsyncMock(return_value=('user','user'))):
            self.assertEqual([x async for x in plugin.task(event, 'help', rest='')], [])
        plugin._dispatch.assert_not_awaited()

    async def test_group_help_has_no_private_task_commands_for_any_topic(self):
        from astrbot.builtin_stars.builtin_commands.commands.help import HelpCommand
        from astrbot_plugin_task_workspace.help_guidance import TOPICS, group_help_text
        helper = HelpCommand(self.context)
        helper._query_astrbot_notice = AsyncMock(side_effect=AssertionError('remote notice'))
        helper._build_reserved_command_lines = AsyncMock(side_effect=AssertionError('private command list'))
        event = self.stage_event('/help', group='g1')
        event.set_result = Mock()
        with patch.object(self.runtime.management, 'help_result', AsyncMock(return_value='group image')) as render:
            for topic in ('', 'task', '/task', *TOPICS):
                await helper.help(event, topic)
                text, scope = render.await_args.args
                self.assertNotIn('/task', text.lower())
                self.assertEqual(text, group_help_text(topic))
                self.assertEqual(scope, 'group_help')
        helper._query_astrbot_notice.assert_not_awaited()
        helper._build_reserved_command_lines.assert_not_awaited()

    async def test_group_task_handler_cannot_bypass_silent_ingress(self):
        from astrbot_plugin_task_workspace.main import TaskWorkspace
        plugin = object.__new__(TaskWorkspace)
        plugin._dispatch = AsyncMock(side_effect=AssertionError('work command'))
        event = NS(is_private_chat=lambda: False, stop_event=Mock())
        self.assertEqual([x async for x in plugin.task(event, 'help', rest='')], [])
        plugin._dispatch.assert_not_awaited()
        event.stop_event.assert_called_once()

    async def direct_address_case(self, text, messages, *, private=False, permitted=False):
        stage = await self.stage()
        self.manager.config._cfg['group_reply_requires_direct_address'] = True
        event = self.stage_event(text, group='' if private else 'g1')
        event.get_messages = lambda: messages
        # Pre-existing wake flags (e.g. plugins or a waiting session) confer no exception.
        event.is_wake = event.is_at_or_wake_command = True
        with patch.object(self.runtime.entries, 'ingress', AsyncMock()) as ingress, \
             patch.object(waking.star_handlers_registry, 'get_handlers_by_event_type', return_value=[]) as handlers, \
             patch.object(waking.SessionPluginManager, 'filter_handlers_by_session', AsyncMock(return_value=[])):
            await stage.process(event)
        if permitted:
            ingress.assert_awaited_once_with(event)
            handlers.assert_called_once()
            event.stop_event.assert_not_called()
        else:
            ingress.assert_not_awaited()
            handlers.assert_not_called()
            event.send.assert_not_awaited()
            event.stop_event.assert_called_once()
            self.assertFalse(event.is_wake)
        return event

    async def test_direct_address_blocks_plain_and_prefix_group_messages(self):
        for text in ('ordinary', '/access me', '/help', '/chat', '/session exit'):
            await self.direct_address_case(text, [])

    async def test_direct_address_blocks_other_mentions_all_and_other_replies(self):
        for messages in ([waking.At(qq='other')], [waking.AtAll()],
                         [waking.Reply(id='test', sender_id='other')]):
            await self.direct_address_case('/help', messages)

    async def test_direct_address_accepts_bot_mention_and_strips_command_prefix(self):
        event = await self.direct_address_case('/access me', [waking.At(qq='bot')], permitted=True)
        self.assertEqual(event.message_str, 'access me')
        self.assertTrue(event.get_extra('_cid_command_prefix'))

    async def test_direct_address_accepts_reply_to_bot_without_mention(self):
        await self.direct_address_case('/chat', [waking.Reply(id='test', sender_id='bot')], permitted=True)

    async def test_direct_address_checks_all_segments_and_preserves_private_chat(self):
        await self.direct_address_case('/help', [waking.At(qq='other'), waking.At(qq='bot')], permitted=True)
        await self.direct_address_case('/access me', [], private=True, permitted=True)

    async def test_direct_address_is_per_message_after_previous_bot_mention(self):
        await self.direct_address_case('/chat', [waking.At(qq='bot')], permitted=True)
        await self.direct_address_case('next message without mention', [])

    async def test_core_history_read_uses_loaded_runtime_without_top_level_plugin_import(self):
        profile = await self.profile()
        manager = ConversationManager(NS())
        manager._cid_runtime = self.runtime
        manager.get_conversation = AsyncMock(return_value=profile)
        original = builtins.__import__
        def deployed_import(name, *args, **kwargs):
            if name.startswith('astrbot_plugin_task_workspace'):
                raise ModuleNotFoundError(name)
            return original(name, *args, **kwargs)
        with patch('builtins.__import__', side_effect=deployed_import), request_scope(self.context, self.event):
            await manager._cid_access(profile.umo, profile.cid)
            self.assertEqual(await manager.get_conversations(), [profile])

    async def test_core_delivery_and_local_help_need_no_top_level_plugin_import(self):
        import weakref
        from astrbot.builtin_stars.builtin_commands.commands.help import HelpCommand
        profile = await self.profile()
        snapshot = await self.freeze(profile)
        original = builtins.__import__
        def deployed_import(name, *args, **kwargs):
            if name.startswith('astrbot_plugin_task_workspace'):
                raise ModuleNotFoundError(name)
            return original(name, *args, **kwargs)
        with patch('builtins.__import__', side_effect=deployed_import), \
             patch.object(core_cid, '_ACTIVE_RUNTIME', weakref.ref(self.runtime)), \
             core_cid.delivery_scope(snapshot):
            self.assertTrue(await core_cid.final_send_allowed(session=profile.umo))
            await self.runtime.entries.exit(self.event)
            self.assertFalse(await core_cid.final_send_allowed(session=profile.umo))
            helper = HelpCommand(self.context)
            helper._query_astrbot_notice = AsyncMock(side_effect=AssertionError('remote notice'))
            helper._help_result = AsyncMock(return_value='local help')
            self.event.set_result = Mock()
            await helper.help(self.event)
            self.event.set_result.assert_called_once_with('local help')
            helper._query_astrbot_notice.assert_not_awaited()

    async def test_group_consult_uses_reviewed_tools_without_expanding_private_defaults(self):
        from astrbot_plugin_task_workspace.capabilities import AUXILIARY_TOOLS
        self.runtime.settings['auxiliary_tools'] = {'consult': [], 'group_consult': sorted(AUXILIARY_TOOLS)}
        event = self.stage_event('/chat', group='g1')
        profile = await self.runtime.management.create(event)
        self.assertEqual(set(profile.tool_policy['allowed_tools']), AUXILIARY_TOOLS)
        self.assertEqual(self.runtime.default_tools('consult'), [])
        frozen = await self.runtime.policy.freeze(profile, event)
        for name in AUXILIARY_TOOLS:
            await self.runtime.policy.validate(frozen, event, tool=name)
        for name in ('shell', 'astrbot_execute_shell', 'astrbot_execute_python', 'read_file', 'task_run'):
            with self.assertRaisesRegex(PolicyError, '不提供此工具'):
                await self.runtime.policy.validate(frozen, event, tool=name)
        self.runtime.settings['auxiliary_tools']['group_consult'] = ['astrbot_execute_shell']
        with self.assertRaisesRegex(PolicyError, '未经审核'):
            self.runtime.default_tools('consult', group=True)

    async def test_public_errors_never_echo_arguments_paths_or_tracebacks(self):
        payload = 'MARKER secret_key=fixture-token arguments={"query":"private"} /private/file Traceback'
        for error in (RuntimeError(payload), ValueError(payload), PolicyError('权限拒绝 ' + payload)):
            text = core_cid.public_error_message(error)
            for secret in ('MARKER', 'fixture-token', 'arguments', '/private/file', 'Traceback'):
                self.assertNotIn(secret, text)
        from astrbot_plugin_task_workspace.entries import STANDBY
        self.assertEqual(core_cid.public_error_message(PolicyError(STANDBY)), STANDBY)

    async def test_chat_session_access_and_task_errors_hide_exception_arguments(self):
        from astrbot_plugin_task_workspace.main import TaskWorkspace
        plugin = object.__new__(TaskWorkspace)
        plugin.cid_runtime = self.runtime
        payload = 'MARKER arguments={"token":"fixture-token"}'
        self.runtime.management.command = AsyncMock(side_effect=RuntimeError(payload))
        self.runtime.access.command = AsyncMock(side_effect=RuntimeError(payload))
        event = NS(plain_result=lambda text: text, get_message_str=lambda: '/access',
                   get_extra=lambda name, default=None: default)
        for handler in (plugin.chat, plugin.session, plugin.access):
            results = [text async for text in handler(event, 'info', rest='input')]
            self.assertEqual(len(results), 1)
            self.assertNotIn('MARKER', results[0])
            self.assertNotIn('fixture-token', results[0])
        run = NS(workspace_id='workspace', short_id='run', executor='codex', status='failed',
                 remote_task_id='', connectivity_error=payload, error=payload)
        self.assertNotIn('MARKER', plugin._fmt_run(run))

    @unittest.skipUnless((ROOT / 'plugins/astrbot_plugin_math_render/main.py').is_file(),
                         'Optional Math Render integration is not bundled')
    async def test_render_send_failure_hides_paths_parameters_and_raw_errors(self):
        package = ModuleType('cid_error_math')
        package.__path__ = [str(ROOT / 'plugins/astrbot_plugin_math_render'),
                            str(ROOT.parents[1] / 'data/plugins/astrbot_plugin_math_render')]
        with patch.dict(sys.modules, {'cid_error_math': package}):
            cls = __import__('cid_error_math.main', fromlist=['MathRenderPlugin']).MathRenderPlugin
        plugin = object.__new__(cls)
        plugin.context = NS(send_message=AsyncMock(return_value=False))
        plugin._debug = Mock()
        plugin._image_chain_for_send = Mock(return_value=(NS(), Path('/private/MARKER.png')))
        event = NS(get_extra=lambda *a, **kw: {}, unified_msg_origin='test:GroupMessage:g1',
                   send=AsyncMock(side_effect=RuntimeError('MARKER arguments={"token":"fixture-token"}')))
        message = await plugin._send_image_from_tool(event, '/private/MARKER.png')
        self.assertIn('发送失败', message)
        for value in ('MARKER', '/private', 'fixture-token', 'arguments', 'send_message_to_user'):
            self.assertNotIn(value, message)

    async def test_tool_handler_errors_hide_parameter_names_and_defaults(self):
        from astrbot.core.astr_agent_tool_exec import call_local_llm_tool
        context = NS(context=NS(event=NS()))
        def handler(event, secret_parameter='MARKER-default'):
            raise ValueError('MARKER arguments={"token":"fixture"}')
        for args in ({}, {'unknown': 'MARKER'}):
            with self.assertRaises(RuntimeError) as captured:
                _ = [x async for x in call_local_llm_tool(context, handler, 'run', **args)]
            self.assertNotIn('MARKER', str(captured.exception))
            self.assertNotIn('secret_parameter', str(captured.exception))
        async def coroutine(event):
            raise RuntimeError('MARKER secret_parameter=fixture')
        async def generator(event):
            raise RuntimeError('MARKER secret_parameter=fixture')
            yield
        for callback in (coroutine, generator):
            with self.assertRaises(RuntimeError) as captured:
                _ = [x async for x in call_local_llm_tool(context, callback, 'run')]
            self.assertNotIn('MARKER', str(captured.exception))
            self.assertNotIn('secret_parameter', str(captured.exception))

    async def test_standby_is_checked_before_command_and_passive_filters(self):
        self.superadmin()
        stage, event = await self.stage(), self.stage_event('/task run private')
        with patch.object(waking.star_handlers_registry, 'get_handlers_by_event_type') as handlers:
            await stage.process(event)
        handlers.assert_not_called()
        self.assertTrue(event.get_extra('_cid_command_prefix'))
        self.assertEqual(event.message_str, 'task run private')
        self.assertIn('未进入会话', event.send.await_args.args[0].get_plain_text())
        self.assertEqual(await self.runtime.repo.query('SELECT * FROM request_bindings'), [])
        self.assertEqual(await self.runtime.repo.list(), [])

    async def test_reviewed_handler_filter_whitelist_runs_before_filter(self):
        stage, event = await self.stage(), self.stage_event('/access me')
        bad_filter, good_filter = Mock(), Mock()
        good_filter.filter.return_value = True
        bad = NS(handler_module_path='unreviewed.passive', event_filters=[bad_filter])
        good = NS(handler_module_path='data.plugins.astrbot_plugin_task_workspace.main',
                  handler_name='access', handler_full_name='access', event_filters=[good_filter])
        with patch.object(waking.star_handlers_registry, 'get_handlers_by_event_type', return_value=[bad, good]), \
             patch.object(waking.SessionPluginManager, 'filter_handlers_by_session', AsyncMock(side_effect=lambda e, h: h)):
            await stage.process(event)
        bad_filter.filter.assert_not_called()
        good_filter.filter.assert_called_once()
        self.assertEqual(event.get_extra('activated_handlers'), [good])
        event.send.assert_not_awaited()

    async def test_slash_command_stays_recognized_after_prefix_stripped(self):
        stage, event = await self.stage(), self.stage_event('/unreviewed payload')
        p = await self.profile()
        # This synthetic transport identity must own its own attached profile.
        self.assertNotEqual(p.umo, event.unified_msg_origin)
        await self.runtime.management.create(event)
        await stage.process(event)
        self.assertIn('未接入', event.send.await_args.args[0].get_plain_text())
        self.assertEqual(await self.runtime.repo.query('SELECT * FROM request_bindings'), [])

    async def test_revoked_identity_still_has_local_help_me_and_all_exit_aliases(self):
        self.runtime.access.settings['admissions'] = []
        for text in ('/help', '/task', '/session', '/chat help', '/access me',
                     '/chat exit', '/task exit', '/session exit', '/会话 exit'):
            event = self.stage_event(text)
            self.runtime.access.settings['admissions'] = []
            await self.runtime.entries.ingress(event)
            self.assertTrue(await self.runtime.entries.can_send(event))
        panel = await self.runtime.access.command(self.event, 'me', '')
        self.assertIn('未获应用准入', panel)
        for scope in ('session', 'chat'):
            self.assertTrue(await self.runtime.management.command(self.event, 'help', '', scope=scope))
            self.assertIn('已退出', await self.runtime.management.command(self.event, 'exit', '', scope=scope))
        for text in ('/chat', '/session new consult', '/task new linux title'):
            self.event.text = text
            with self.assertRaises(PolicyError):
                await self.runtime.entries.ingress(self.event)
        self.assertEqual(await self.runtime.repo.list(), [])

    async def test_adapter_override_checks_identity_before_actual_send(self):
        p = await self.profile()
        await self.freeze(p)
        class Adapter(AstrMessageEvent):
            async def send(self, chain):
                self.transported.append(chain)
        adapter = object.__new__(Adapter)
        adapter.get_extra = self.event.get_extra
        adapter.get_sender_id = self.event.get_sender_id
        adapter.get_self_id = self.event.get_self_id
        adapter.get_group_id = self.event.get_group_id
        adapter.get_platform_id = self.event.get_platform_id
        adapter.is_private_chat = self.event.is_private_chat
        adapter.unified_msg_origin = self.event.unified_msg_origin
        adapter.transported = []
        with request_scope(self.context, self.event):
            await adapter.send('allowed')
            adapter.get_self_id = lambda: 'other-bot'
            await adapter.send('foreign-bot')
            adapter.get_self_id = self.event.get_self_id
            await self.runtime.entries.exit(self.event)
            self.event.extras.pop('_cid_local_response', None)
            await adapter.send('late body')
        self.assertEqual(adapter.transported, ['allowed'])

    async def test_adapter_stream_aborts_buffer_flush_on_exit_between_chunks(self):
        p = await self.profile()
        await self.freeze(p)
        class Adapter(AstrMessageEvent):
            async def send_streaming(self, generator, use_fallback=False):
                buffer = []
                async for chain in generator:
                    buffer.append(chain)
                self.transported.extend(buffer)
        adapter = object.__new__(Adapter)
        for key in ('get_extra', 'get_sender_id', 'get_self_id', 'get_group_id', 'get_platform_id', 'is_private_chat'):
            setattr(adapter, key, getattr(self.event, key))
        adapter.unified_msg_origin = self.event.unified_msg_origin
        adapter.transported = []
        async def chunks():
            yield 'buffered before exit'
            await self.runtime.entries.exit(self.event)
            self.event.extras.pop('_cid_local_response', None)
            yield 'after exit'
        with request_scope(self.context, self.event):
            await adapter.send_streaming(chunks())
        self.assertEqual(adapter.transported, [])
        self.assertTrue(adapter._has_send_oper)

    async def test_http_routes_require_auth_mapping_scope_and_strict_operations(self):
        app = FastAPI()
        app.include_router(api.router, prefix='/api/v1')
        app.state.services = NS(conversations=NS(conv_mgr=NS(_cid_runtime=self.runtime)))
        @app.exception_handler(ApiError)
        async def api_error(request, exc):
            return JSONResponse({'status':'error', 'message':exc.message}, status_code=exc.status_code)
        actor = AuthContext(username='tester', scopes=['data'])
        async def authenticated():
            return actor
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            self.assertEqual((await client.get('/api/v1/access/me')).status_code, 401)
            app.dependency_overrides[api.require_data_scope] = authenticated
            self.assertEqual((await client.get('/api/v1/access/me')).status_code, 400)
            self.runtime.access.settings['dashboard_identities'] = {'tester': p_identity(self)}
            me = await client.get('/api/v1/access/me')
            self.assertEqual(me.status_code, 200)
            self.assertIsNone(me.json()['data']['entry_state'])
            self.assertEqual((await client.get('/api/v1/access/grants')).status_code, 400)
            self.superadmin()
            result = await client.get('/api/v1/access/grants')
            self.assertEqual(result.json()['data']['revision'], 0)
            operation = dict(action='admission', target=self.identity().scopes[0], arguments={'enabled':True},
                             expected_revision=0, operation_id='http-once', reason='test HTTP')
            for payload in ({**operation, 'role':'super_admin'}, {**operation,'expected_revision':True}, [], None):
                self.assertEqual((await client.post('/api/v1/access/operations', json=payload)).status_code, 400)
            first = await client.post('/api/v1/access/operations', json=operation)
            self.assertEqual(first.status_code, 200)
            self.assertEqual((await client.post('/api/v1/access/operations', json=operation)).json(), first.json())
            self.assertEqual((await client.get('/api/v1/access/audit?limit=101')).status_code, 422)
            self.assertEqual(len((await client.get('/api/v1/access/audit')).json()['data']), 1)
            actor = AuthContext(username='tester', scopes=['profile'])
            self.assertEqual((await client.get('/api/v1/access/me')).status_code, 400)
        self.assertIsNone(DASHBOARD_ACTOR.get())

    @unittest.skipUnless((Path(__file__).resolve().parents[1] / 'plugins/astrbot_plugin_livingmemory/core/task_workspace_isolation.py').is_file(), 'Optional integration is not bundled in the public package')
    async def test_actual_memory_reader_uses_cid_namespace_after_durable_audit(self):
        module = load_module('_staged_isolation_reader', ROOT / 'plugins/astrbot_plugin_livingmemory/core/task_workspace_isolation.py')
        self.superadmin()
        p = await self.profile()
        self.runtime.access.settings['dashboard_identities'] = {'root': p.identity}
        database = Path(self.tmp.name) / 'memory.db'
        with sqlite3.connect(database) as db:
            db.execute('CREATE TABLE documents(id TEXT,text TEXT,metadata TEXT)')
            for key, scope, text in [('one', 'livingmemory:cid:' + p.cid, 'own'),
                                     ('two', 'livingmemory:cid:other', 'foreign'),
                                     ('three', p.umo, 'legacy shared')]:
                db.execute('INSERT INTO documents VALUES(?,?,?)', (key, text, json.dumps({'session_id': scope})))
        plugin = NS(memory_engine=NS(db_path=str(database)))
        async def read(scope, offset, limit):
            self.assertEqual(len(await self.runtime.repo.query('SELECT * FROM access_audit')), 1)
            return await module.read_audited_memory(plugin, scope, offset, limit)
        self.context._cid_memory_content_reader = read
        token = DASHBOARD_ACTOR.set(AuthContext(username='root', scopes=['data']))
        try:
            result = await self.runtime.dashboard.content_read(dict(resource_type='memory', resource_id=p.cid,
                reason='test scoped memory', offset=0, limit=10))
        finally:
            DASHBOARD_ACTOR.reset(token)
        self.assertEqual([row['text'] for row in result['content']], ['own'])

    @unittest.skipUnless((Path(__file__).resolve().parents[1] / 'plugins/astrbot_plugin_livingmemory/core/task_workspace_isolation.py').is_file(), 'Optional integration is not bundled in the public package')
    async def test_old_memory_page_routes_deny_before_read_or_export(self):
        package_name = '_staged_memory_page'
        package = ModuleType(package_name)
        package.__path__ = []
        handlers = ModuleType(package_name + '.page_api_modules')
        for name in ('BackupHandler','ConsolidationHandler','GraphHandler','MemoryHandler',
                     'PageApiUtils','PromptHandler','RecallHandler','StatsHandler'):
            setattr(handlers, name, Mock())
        with patch.dict(sys.modules, {package_name:package, handlers.__name__:handlers}):
            module = load_module(package_name + '.page_api', ROOT / 'plugins/astrbot_plugin_livingmemory/core/page_api.py')
        routes = {}
        context = NS(_cid_policy_required=True,
            register_web_api=lambda path, handler, *a: routes.__setitem__(path, handler))
        page = object.__new__(module.PluginPageApi)
        page.plugin = NS(context=context)
        page.utils = NS(error=lambda message: {'status':'error','message':message})
        page.register_routes()
        with patch.object(page, 'list_memories', AsyncMock()) as read:
            for name in ('memories', 'memories/export', 'memories/update'):
                response = await routes[module.PAGE_API_PREFIX + '/' + name]()
                self.assertEqual(response['status'], 'error')
            read.assert_not_awaited()

    async def test_dashboard_config_cannot_change_or_remove_host_roles(self):
        from astrbot.dashboard.services import config_service
        service = config_service.ConfigFileService(NS(plugin_manager=NS(reload=AsyncMock())))
        class Config(dict):
            schema = {}
            save_config = Mock()
        config = Config(cid_policy={'access': {'workspace_owners': []}})
        service.get_plugin_metadata_by_name = lambda name: NS(config=config)
        with patch.object(config_service, 'validate_config', side_effect=lambda c, *a, **kw: ([], c)):
            for replacement in ({}, {'cid_policy': {'access': {'workspace_owners': [self.identity().scopes[0]]}}}):
                with self.assertRaisesRegex(ValueError, '主机配置'):
                    await service.save_plugin_configs(replacement, 'astrbot_plugin_task_workspace')
            config.save_config.assert_not_called()
            await service.save_plugin_configs(copy.deepcopy(config), 'astrbot_plugin_task_workspace')
            config.save_config.assert_called_once()

    async def test_delete_acknowledgement_survives_own_tombstone_and_recovery_rechecks_revoke(self):
        p = await self.profile()
        await self.freeze(p)
        self.cm.delete_conversation = AsyncMock()
        operation = dict(action='delete', target_cid=p.cid, arguments={'confirm':True},
                         expected_revision=p.revision, operation_id='confirmed-delete')
        await self.runtime.management.execute(self.event, operation)
        self.assertTrue(await self.runtime.entries.can_send(self.event))
        self.assertEqual((await self.runtime.entries.get(self.identity()))['state'], 'standby')
        pending = await self.profile('pending')
        self.cm.delete_conversation.side_effect = OSError('core history unavailable')
        with self.assertRaises(OSError):
            await self.runtime.management.execute(self.event, {**operation, 'target_cid':pending.cid,
                'operation_id':'pending-delete', 'expected_revision':pending.revision})
        self.runtime.access.settings['admissions'] = []
        self.cm.delete_conversation.reset_mock()
        with self.assertRaises(PolicyError):
            await self.runtime.management.recover_deletions()
        self.cm.delete_conversation.assert_not_awaited()
        self.assertEqual((await self.runtime.repo.get(pending.cid)).status, 'deleting')

    async def test_native_legacy_binding_cannot_fall_back_with_access_runtime(self):
        native = object.__new__(NativeService)
        native.manager = self.manager
        self.event.set_extra('_task_workspace_binding', {'managed':True, 'ws_id':'legacy'})
        with self.assertRaisesRegex(RuntimeError, '旧绑定回退'):
            await native.validate(self.event)

    async def test_malformed_host_identity_and_quota_config_fails_closed(self):
        for value in (None, [], {'super_admins':{}}, {'workspace_owners':[{'kind':'group'}]},
                      {'admissions':{}}, {'user_quotas':{'max_windows':True}},
                      {'dashboard_identities':{'root':{'user_id':'root'}}}, {'unknown':True}):
            with self.assertRaises(ValueError):
                validate_access_config(value)
        self.assertEqual(validate_access_config('{}'), {})

    async def test_core_cid_creation_and_broad_legacy_delete_require_authorized_path(self):
        database = NS(create_conversation=AsyncMock(return_value=NS(conversation_id='new-scoped')),
                      delete_conversations_by_user_id=AsyncMock())
        manager = ConversationManager(database)
        manager._cid_runtime = self.runtime
        with self.assertRaisesRegex(RuntimeError, '统一授权'):
            await manager.new_conversation(self.event.unified_msg_origin)
        database.create_conversation.assert_not_awaited()
        with self.assertRaises(RuntimeError):
            await manager.delete_conversations_by_user_id('legacy:GroupMessage:unowned')
        database.delete_conversations_by_user_id.assert_not_awaited()
        with core_cid.conversation_create(self.identity(), 'consult'):
            self.assertEqual(await manager.new_conversation(self.event.unified_msg_origin), 'new-scoped')
        self.assertEqual(manager.session_conversations, {})

    async def test_history_read_rechecks_revoke_after_database_await(self):
        p = await self.profile()
        async def read(**kw):
            self.runtime.access.settings['admissions'] = []
            return NS(user_id=p.umo, content=['must not return'])
        manager = ConversationManager(NS(get_conversation_by_id=AsyncMock(side_effect=read)))
        manager._cid_runtime = self.runtime
        with request_scope(self.context, self.event):
            with self.assertRaises(PolicyError):
                await manager.get_conversation(p.umo, p.cid)

    async def test_group_and_global_request_caps_apply_across_members(self):
        group_events = [self.admitted('alice', 'g1'), self.admitted('bob', 'g1')]
        profiles = [await self.runtime.management.create(event) for event in group_events]
        self.runtime.access.settings['group_quotas'] = {'max_requests':1}
        await self.freeze(profiles[0], group_events[0])
        with self.assertRaisesRegex(PolicyError, '累计请求'):
            await self.freeze(profiles[1], group_events[1])
        self.runtime.access.settings['global_quotas'] = {'max_requests':1}
        private = await self.runtime.management.create(self.event)
        with self.assertRaisesRegex(PolicyError, '累计请求'):
            await self.freeze(private)

    async def test_parallel_window_creation_commits_only_one_under_cap(self):
        self.runtime.access.settings['user_quotas'] = {'max_windows':1}
        results = await asyncio.gather(self.runtime.management.create(self.event, 'first'),
                                       self.runtime.management.create(self.event, 'second'),
                                       return_exceptions=True)
        self.assertEqual(sum(not isinstance(value, BaseException) for value in results), 1)
        self.assertEqual(sum(isinstance(value, PolicyError) for value in results), 1)
        self.assertEqual(len(await self.runtime.repo.list()), 1)

    async def test_exit_state_survives_old_selection_cleanup_failure(self):
        await self.profile()
        with patch.object(self.cm, 'switch_conversation', AsyncMock(side_effect=OSError('legacy unavailable'))), \
             patch.object(self.cm, 'get_curr_conversation_id', AsyncMock(side_effect=OSError('legacy unavailable'))):
            await self.runtime.entries.exit(self.event)
            self.assertEqual((await self.runtime.entries.get(self.identity()))['state'], 'standby')
            with self.assertRaisesRegex(PolicyError, '未进入会话'):
                await self.runtime.prepare(self.event)

    async def quota_workspace(self, cid, mode='linux_local'):
        from astrbot_plugin_task_workspace.models import Workspace
        identity = self.identity()
        ws = Workspace(id='ws-' + cid, title='test', owner_user_id=identity.user_id,
                       umo=identity.umo, conversation_id=cid, environment=mode)
        await self.store.insert_workspace(ws, identity=identity)
        profile = await self.runtime.repo.get(cid)
        state = await self.runtime.entries.get(identity)
        await self.runtime.entries.attach(identity, profile, state['revision'])
        return ws, await self.freeze(profile)

    async def test_native_and_remote_reservations_share_scoped_concurrency_cap(self):
        from astrbot_plugin_task_workspace.models import Run
        ledger = NativeLedger(self.store)
        first, frozen = await self.quota_workspace('cap-first')
        self.runtime.access.settings['user_quotas'] = {'max_concurrent':1}
        await ledger.reserve(first, 'scope', 5, executor='dsh', snapshot={'cid_binding':frozen})
        second, frozen_second = await self.quota_workspace('cap-second')
        with self.assertRaisesRegex(PolicyError, '并发数量'):
            await ledger.reserve(second, 'scope', 5, executor='dsh', snapshot={'cid_binding':frozen_second})
        windows, remote_binding = await self.quota_workspace('cap-remote', 'windows_remote')
        run = Run(id='run-cap-remote', workspace_id=windows.id, executor='codex', request_id='remote-request',
                  input_snapshot=json.dumps({'cid_binding':remote_binding}), status='queued')
        with self.assertRaisesRegex(PolicyError, '并发数量'):
            await self.store.reserve_run(run, [])
        self.assertEqual(len(await self.runtime.repo.query('SELECT * FROM native_executions')), 1)
        self.assertEqual(await self.runtime.repo.query('SELECT * FROM runs'), [])

    async def test_native_runner_and_parent_request_use_one_scoped_slot(self):
        ws, snapshot = await self.quota_workspace('cap-natural')
        await self.runtime.repo.query("UPDATE request_bindings SET status='running'")
        self.runtime.access.settings['user_quotas'] = {'max_concurrent':1}
        await NativeLedger(self.store).reserve(ws, 'scope', 5, snapshot={'cid_binding':snapshot})
        await self.runtime.repo.transaction(lambda conn: self.runtime.access.enforce(
            conn, self.identity(), stage='model', mode='linux_local'))
        with self.assertRaisesRegex(PolicyError, '并发数量'):
            await self.runtime.repo.transaction(lambda conn: self.runtime.access.enforce(
                conn, self.identity(), stage='request', mode='consult'))


def p_identity(test):
    from dataclasses import asdict
    return asdict(test.identity())


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
