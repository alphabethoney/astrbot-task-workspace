"""Integration regressions for roles, durable entry state and content boundaries."""
import asyncio
import copy
import json
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
import unittest

import test_cid_policy as policy_fixtures
from test_windows import Event, sandbox_loop
from astrbot.core.cid_runtime import DASHBOARD_ACTOR, request_scope, final_send_allowed
from astrbot_plugin_task_workspace.access import Identity
from astrbot_plugin_task_workspace.cid_runtime import CidRuntime
from astrbot_plugin_task_workspace.entries import STANDBY
from astrbot_plugin_task_workspace.models import OutboxItem
from astrbot_plugin_task_workspace.notify import Notifier
from astrbot_plugin_task_workspace.profiles import ConversationProfile, PolicyError, StateConflict
from astrbot_plugin_task_workspace.store import Store, MIGRATIONS


class AccessEntryTests(unittest.IsolatedAsyncioTestCase):
    loop_factory = staticmethod(sandbox_loop)
    asyncSetUp = policy_fixtures.PolicyTests.asyncSetUp
    asyncTearDown = policy_fixtures.PolicyTests.asyncTearDown
    profile = policy_fixtures.PolicyTests.profile
    freeze = policy_fixtures.PolicyTests.freeze

    def identity(self, event=None):
        return Identity.event(event or self.event)

    def admitted(self, user='admin', group='', bot='bot', platform='p'):
        event = Event(sender=user)
        event.unified_msg_origin = f'{platform}:GroupMessage:{group}' if group else f'{platform}:FriendMessage:{user}'
        event.get_self_id = lambda: bot
        event.get_platform_id = lambda: platform
        event.get_group_id = lambda: group
        event.is_private_chat = lambda: not group
        event.message_obj = NS(message_id='')
        identity = Identity.event(event)
        self.manager.config._cfg['allowed_sessions'].append(identity.umo)
        self.runtime.access.settings['admissions'].append({'target': identity.scopes[-1], 'enabled': True})
        return event

    def superadmin(self):
        self.runtime.access.settings['super_admins'] = [self.identity().scopes[0]]
        return self.identity()

    async def operation(self, action, item, args, *, identity=None, op='op'):
        return await self.runtime.access.execute(identity or self.identity(), dict(
            action=action, target=item, arguments=args, reason='test governance',
            expected_revision=await self.runtime.access.revision(), operation_id=op))

    async def test_standby_whitelist_has_no_cid_or_model_memory_side_effects(self):
        for text in ('ordinary text', '/task run test', '/chat list', '/chat manage {}',
                     '/session usage', '/new', '/reset', '/provider x', '/wg task', '/lateximg x'):
            event = self.admitted()
            event.text = text
            with self.assertRaisesRegex(PolicyError, '未进入会话'):
                await self.runtime.entries.ingress(event)
        for text in ('/help', '/help run', '/task', '/session', '/chat help delete', '/access me', '/task exit'):
            event = self.admitted()
            event.text = text
            await self.runtime.entries.ingress(event)
            self.assertTrue(event.get_extra('task_workspace_memory_isolated'))
        self.assertEqual(await self.runtime.repo.list(), [])
        for table in ('request_bindings','model_requests','context_states','private_cache'):
            self.assertEqual(await self.runtime.repo.query(f'SELECT * FROM {table}'), [])
        self.assertEqual(self.cm.items, {})
        self.context.persona_manager.get_default_persona_v3.assert_not_awaited()
        self.context.get_current_chat_provider_id.assert_not_awaited()

    async def test_explicit_chat_enters_and_exit_is_idempotent_and_durable(self):
        self.event.message_obj.message_id = ''
        await self.runtime.management.command(self.event, '', '')
        first = await self.runtime.entries.get(self.identity())
        self.assertEqual(first['state'], 'attached')
        count = len(self.cm.items)
        await self.runtime.entries.exit(self.event)
        exited = await self.runtime.entries.get(self.identity())
        await self.runtime.entries.exit(self.event)
        self.assertEqual(await self.runtime.entries.get(self.identity()), exited)
        self.assertEqual(len(self.cm.items), count)
        restarted = CidRuntime(self.manager, self.context, self.runtime.settings)
        self.assertEqual((await restarted.entries.get(self.identity()))['state'], 'standby')
        await restarted.entries.migrate_private(self.identity())
        self.assertEqual((await restarted.entries.get(self.identity()))['state'], 'standby')
        self.event.extras.clear()
        with self.assertRaisesRegex(PolicyError, '未进入会话'):
            await restarted.entries.ingress(self.event)

    async def test_old_umo_cache_is_not_selection_authority(self):
        await self.profile('old')
        await self.runtime.entries.exit(self.event)
        self.cm.selected[self.event.unified_msg_origin] = 'old'
        with self.assertRaises(PolicyError):
            await self.runtime.entries.selected(self.event)
        with self.assertRaises(PolicyError):
            await self.runtime.prepare(Event())

    async def test_exit_keeps_request_and_capacity_but_suppresses_old_body_after_reentry(self):
        p = await self.profile()
        frozen = await self.freeze(p)
        async with self.runtime.request_slot(self.event):
            await self.runtime.entries.exit(self.event)
            self.event.extras.pop('_cid_local_response', None)
            await self.runtime.policy.validate(frozen, self.event)
            with request_scope(self.context, self.event):
                self.assertFalse(await final_send_allowed(event=self.event))
            row = (await self.runtime.repo.query('SELECT status FROM request_bindings'))[0]
            self.assertEqual(row['status'], 'running')
            entry = await self.runtime.entries.get(self.identity())
            await self.runtime.entries.attach(self.identity(), p, entry['revision'])
            with request_scope(self.context, self.event):
                self.assertFalse(await final_send_allowed(event=self.event))
        self.assertEqual((await self.runtime.repo.query('SELECT status FROM request_bindings'))[0]['status'], 'completed')

    async def test_late_notification_is_consumed_without_later_replay(self):
        p = await self.profile()
        frozen = await self.freeze(p)
        notifier = Notifier(self.store, self.context)
        from astrbot_plugin_task_workspace.models import Workspace, Run
        ws = Workspace(id='ws_notify', owner_user_id=p.owner_id, umo=p.umo, conversation_id='notify-cid', title='private')
        await self.store.insert_workspace(ws)
        run = Run(id='run_notify', workspace_id=ws.id, executor='codex', request_id='run-request',
                  input_snapshot=json.dumps({'cid_binding': frozen}), status='succeeded')
        await self.store.insert_run(run)
        await notifier.enqueue(run.id, 'finished', p.umo, 'private result')
        await self.runtime.entries.exit(self.event)
        sender = AsyncMock()
        await notifier.flush_once(sender=sender)
        sender.assert_not_awaited()
        state = await self.runtime.entries.get(self.identity())
        await self.runtime.entries.attach(self.identity(), p, state['revision'])
        await notifier.flush_once(sender=sender)
        sender.assert_not_awaited()
        self.assertEqual((await self.runtime.repo.query('SELECT status FROM outbox'))[0]['status'], 'sent')

    async def test_concurrent_stale_attach_cannot_undo_exit(self):
        p = await self.profile()
        stale = await self.runtime.entries.get(self.identity())
        await self.runtime.entries.exit(self.event)
        with self.assertRaises(StateConflict):
            await self.runtime.entries.attach(self.identity(), p, stale['revision'])
        self.assertEqual((await self.runtime.entries.get(self.identity()))['state'], 'standby')

    async def test_four_roles_group_ceiling_and_independent_workspace_owner(self):
        self.superadmin()
        self.runtime.access.settings['workspace_owners'] = []
        self.assertEqual(await self.runtime.access.role(self.identity()), ('super_admin','super_admin'))
        with self.assertRaisesRegex(PolicyError, '独立所有者'):
            await self.runtime.access.require(self.identity(), 'linux_local')
        group = self.admitted(group='g1')
        self.assertEqual(await self.runtime.access.role(self.identity(group)), ('super_admin','group_user'))
        with self.assertRaisesRegex(PolicyError, '群内'):
            await self.runtime.access.require(self.identity(group), 'windows_remote')
        user = self.admitted('person')
        self.assertEqual(await self.runtime.access.role(self.identity(user)), ('user','user'))
        user.role = 'admin'
        self.assertEqual(await self.runtime.access.role(self.identity(user)), ('user','user'))

    async def test_scope_admin_cannot_appoint_expand_or_read_content(self):
        self.superadmin()
        admin = self.admitted('manager')
        group = self.identity(self.admitted('member', group='g1')).scopes[1]
        await self.operation('grant_admin', self.identity(admin).scopes[0], {'scopes':[group]}, op='appoint')
        self.assertEqual(await self.runtime.access.role(self.identity(admin)), ('admin','admin'))
        member = {**group, 'kind':'member', 'user_id':'member'}
        await self.operation('admission', member, {'enabled':False}, identity=self.identity(admin), op='group-deny')
        with self.assertRaisesRegex(PolicyError, '范围'):
            await self.operation('admission', self.identity(self.admitted('outsider')).scopes[0], {'enabled':False}, identity=self.identity(admin), op='outside')
        with self.assertRaises(PolicyError):
            await self.operation('grant_admin', self.identity(admin).scopes[0], {'scopes':[group]}, identity=self.identity(admin), op='promote')
        audit = await self.runtime.access.audit(self.identity(admin))
        self.assertTrue(all(json.loads(row['target']) == member for row in audit))
        # The group member rule cannot revoke the same person's private admission.
        private = self.admitted('member')
        await self.runtime.access.require(self.identity(private))
        with self.assertRaises(PolicyError):
            await self.runtime.access.require(self.identity(self.admitted('member', group='g1')))

    async def test_strict_governance_revision_idempotence_and_transactional_audit(self):
        actor = self.superadmin()
        item = self.identity().scopes[0]
        operation = dict(action='admission', target=item, arguments={'enabled':True}, expected_revision=0,
                         operation_id='once', reason='test')
        result = await self.runtime.access.execute(actor, operation)
        self.assertEqual(await self.runtime.access.execute(actor, operation), result)
        for malformed in ({**operation,'owner':'forged'}, {**operation,'reason':''},
                          {**operation,'expected_revision':True}, {**operation,'arguments':{'enabled':1}},
                          {**operation,'target':{**item,'extra':'x'}}):
            with self.assertRaises(PolicyError):
                await self.runtime.access.execute(actor, malformed)
        with self.assertRaises(StateConflict):
            await self.runtime.access.execute(actor, {**operation,'operation_id':'stale'})
        with self.assertRaisesRegex(PolicyError, '不同参数'):
            await self.runtime.access.execute(actor, {**operation,'reason':'changed'})
        self.assertEqual(len(await self.runtime.repo.query('SELECT * FROM access_audit')), 1)
        with patch.object(self.runtime.repo, 'transaction', AsyncMock(side_effect=RuntimeError('audit unavailable'))):
            with self.assertRaises(RuntimeError):
                await self.operation('admission', item, {'enabled':False}, op='failed')
        await self.runtime.access.require(actor)
        self.assertEqual(await self.runtime.access.revision(), 1)

    async def test_revocation_blocks_frozen_request_even_after_readmission(self):
        self.superadmin()
        p = await self.profile()
        snapshot = await self.freeze(p)
        # An independent host super administrator performs the revoke and restore.
        governor = self.identity(self.admitted('governor'))
        self.runtime.access.settings['super_admins'].append(governor.scopes[0])
        await self.operation('admission', self.identity().scopes[0], {'enabled':False}, identity=governor, op='revoke')
        with self.assertRaises(PolicyError):
            await self.runtime.policy.validate(snapshot)
        await self.operation('admission', self.identity().scopes[0], {'enabled':True}, identity=governor, op='restore')
        with self.assertRaisesRegex(PolicyError, '撤销'):
            await self.runtime.policy.validate(snapshot)
        await self.runtime.policy.validate(await self.freeze(p))

    async def test_group_members_and_two_groups_private_and_bots_do_not_share_selection(self):
        events = [self.admitted('alice', 'g1'), self.admitted('bob', 'g1'),
                  self.admitted('alice', 'g2'), self.admitted('alice'), self.admitted('alice', 'g1', 'bot2')]
        profiles = []
        for index, event in enumerate(events):
            p = await self.runtime.management.create(event, title='private-' + str(index))
            profiles.append(p)
        self.assertEqual(len({p.cid for p in profiles}), 5)
        for event, p in zip(events, profiles):
            self.assertEqual(await self.runtime.entries.selected(event), p.cid)
            for other in profiles:
                if other.cid != p.cid:
                    with self.assertRaises(PolicyError):
                        await self.runtime.management.resolve(event, other.cid)
        await self.runtime.entries.exit(events[0])
        for event, p in zip(events[1:], profiles[1:]):
            self.assertEqual(await self.runtime.entries.selected(event), p.cid)

    async def test_group_old_history_never_adopted(self):
        event = self.admitted('alice', 'g1')
        identity = self.identity(event)
        old = ConversationProfile(cid='old-group', umo=identity.umo, owner_id='alice', title='legacy')
        await self.runtime.repo.create(old)
        self.cm.selected[identity.umo] = old.cid
        await self.runtime.entries.migrate_private(identity)
        self.assertEqual((await self.runtime.entries.get(identity))['state'], 'standby')
        with self.assertRaises(PolicyError):
            await self.runtime.management.resolve(event, old.cid)
        self.assertFalse((await self.runtime.repo.get(old.cid)).identity)

    async def test_valid_private_selection_migrates_only_under_current_authorization(self):
        event = self.admitted('legacy')
        identity = self.identity(event)
        old = ConversationProfile(cid='private-legacy', umo=identity.umo, owner_id='legacy')
        await self.runtime.repo.create(old)
        self.cm.selected[identity.umo] = old.cid
        await self.runtime.entries.migrate_private(identity)
        self.assertEqual((await self.runtime.entries.get(identity))['cid'], old.cid)
        self.assertEqual((await self.runtime.repo.get(old.cid)).identity, asdict(identity))
        other = self.admitted('revoked')
        target = self.identity(other)
        await self.runtime.repo.create(ConversationProfile(cid='revoked-old', umo=target.umo, owner_id='revoked'))
        self.cm.selected[target.umo] = 'revoked-old'
        self.runtime.access.settings['admissions'] = [r for r in self.runtime.access.settings['admissions'] if r['target'] != target.scopes[0]]
        await self.runtime.entries.migrate_private(target)
        self.assertEqual((await self.runtime.entries.get(target))['state'], 'standby')

    async def test_standby_panel_reveals_no_titles_or_results(self):
        p = await self.profile('secret-title')
        snapshot = await self.freeze(p)
        await self.runtime.repo.query("UPDATE request_bindings SET status='queued'")
        await self.runtime.entries.exit(self.event)
        panel = await self.runtime.entries.panel(self.identity())
        self.assertEqual(panel['entry_state'], 'standby')
        self.assertEqual(panel['mode'], '无')
        self.assertEqual(panel['unfinished_tasks'], 1)
        self.assertNotIn(p.cid, json.dumps(panel))
        self.assertNotIn(p.title, json.dumps(panel))

    async def test_standby_help_does_not_query_remote_announcements(self):
        from astrbot.builtin_stars.builtin_commands.commands.help import HelpCommand
        from astrbot.api.event import MessageEventResult
        command = HelpCommand(self.context)
        command._query_astrbot_notice = AsyncMock(side_effect=AssertionError('remote help'))
        command._build_reserved_command_lines = AsyncMock(side_effect=AssertionError('not local'))
        self.event.set_result = lambda value: None
        with patch.object(self.runtime.management, 'help_result', AsyncMock(return_value=MessageEventResult())):
            await command.help(self.event)
        command._query_astrbot_notice.assert_not_awaited()
        command._build_reserved_command_lines.assert_not_awaited()
        self.assertEqual(self.cm.items, {})

    async def test_dashboard_audit_before_content_read_and_no_old_mapping_bypass(self):
        self.superadmin()
        p = await self.profile()
        target = self.admitted('target')
        other = await self.runtime.management.create(target)
        self.runtime.access.settings['dashboard_identities'] = {'root': asdict(self.identity())}
        self.runtime.settings['dashboard_owners'] = {'root':[{'owner_id':'target','umo':other.umo}]}
        async def read(cid):
            rows = await self.runtime.repo.query('SELECT * FROM access_audit')
            self.assertEqual(len(rows), 1)
            self.assertEqual(cid, other.cid)
            return NS(content=[{'text':'owned', 'api_key':'sensitive'}])
        self.cm.db = NS(get_conversation_by_id=AsyncMock(side_effect=read))
        payload = dict(resource_type='chat', resource_id=other.cid, reason='investigate test', offset=0, limit=10)
        token = DASHBOARD_ACTOR.set(NS(username='root', scopes=['data']))
        try:
            with self.assertRaises(PolicyError):
                await self.runtime.dashboard.authorize(other)
            with self.assertRaises(PolicyError):
                await self.runtime.dashboard.content_read({**payload,'reason':''})
            self.cm.db.get_conversation_by_id.assert_not_awaited()
            result = await self.runtime.dashboard.content_read(payload)
            self.assertEqual(result['content'][0]['api_key'], '[REDACTED]')
            audit = await self.runtime.repo.query('SELECT * FROM access_audit')
            self.assertNotIn('owned', json.dumps(audit))
            self.assertNotIn('sensitive', json.dumps(audit))
            self.assertTrue(audit[0]['actor'].startswith('dashboard:'))
            self.assertIsNone((await self.runtime.dashboard.access_me())['entry_state'])
        finally:
            DASHBOARD_ACTOR.reset(token)

    async def test_audit_failure_prevents_any_content_return(self):
        self.superadmin()
        p = await self.profile()
        self.runtime.access.settings['dashboard_identities'] = {'root': p.identity}
        self.cm.db = NS(get_conversation_by_id=AsyncMock())
        token = DASHBOARD_ACTOR.set(NS(username='root', scopes=['data']))
        try:
            with patch.object(self.runtime.repo, 'transaction', AsyncMock(side_effect=OSError('audit failure'))):
                with self.assertRaises(OSError):
                    await self.runtime.dashboard.content_read(dict(resource_type='chat', resource_id=p.cid, reason='test', offset=0, limit=10))
            self.cm.db.get_conversation_by_id.assert_not_awaited()
        finally:
            DASHBOARD_ACTOR.reset(token)

    async def test_quota_validation_and_user_total_across_groups(self):
        self.superadmin()
        self.runtime.access.settings['quota_ceilings'] = {'max_windows':3, 'max_requests':10}
        for args in ({'max_windows':4}, {'max_windows':True}, {'unknown':1}):
            with self.assertRaises(PolicyError):
                await self.operation('quota', self.identity().scopes[0], args, op='bad')
        a, b = self.admitted('alice','a'), self.admitted('alice','b')
        await self.operation('quota', self.identity(a).scopes[0], {'max_windows':1}, op='quota')
        await self.runtime.management.create(a)
        with self.assertRaisesRegex(PolicyError, '会话数量'):
            await self.runtime.management.create(b)
        # A failed second-store creation leaves standby and cannot be auto-adopted.
        self.assertEqual((await self.runtime.entries.get(self.identity(b)))['state'], 'standby')

    async def test_unknown_cost_blocks_further_budgeted_calls(self):
        p = await self.profile()
        await self.freeze(p)
        self.runtime.access.settings['user_quotas'] = {'max_cost_micros':1000}
        await self.runtime.usage.network(self.event, AsyncMock(return_value={}), 'p', 'm', {}, 'chat')
        called = AsyncMock()
        with self.assertRaisesRegex(PolicyError, '费用未知'):
            await self.runtime.usage.network(self.event, called, 'p', 'm', {'q':'next'}, 'chat')
        called.assert_not_awaited()

    async def test_latest_schema_preserves_v5_and_is_idempotent(self):
        old = Store(Path(self.tmp.name) / 'old.db')
        try:
            with patch('astrbot_plugin_task_workspace.store.MIGRATIONS', MIGRATIONS[:5]):
                self.assertEqual(await old.migrate(), 5)
            old._connect().execute("INSERT INTO conversation_selections VALUES('old','legacy-group','kept')")
            self.assertEqual(await old.migrate(), 7)
            self.assertEqual(await old.migrate(), 7)
            self.assertEqual(tuple(old._connect().execute('SELECT * FROM conversation_selections').fetchone()), ('old','legacy-group','kept'))
            self.assertEqual(list(old._connect().execute('SELECT * FROM entry_states')), [])
        finally:
            old.close()
