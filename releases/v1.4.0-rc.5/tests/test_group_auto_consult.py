"""Addressed group requests create or resume only the sender's consultation."""
import asyncio
from unittest.mock import AsyncMock, patch
import unittest

from astrbot.core.message.components import At, Reply
from astrbot_plugin_task_workspace.cid_runtime import CidRuntime
from astrbot_plugin_task_workspace.binding import get_binding
from astrbot_plugin_task_workspace.profiles import PolicyError
import test_access_boundaries as fixtures
from test_windows import sandbox_loop


class GroupAutoConsultTests(unittest.IsolatedAsyncioTestCase):
    loop_factory = staticmethod(sandbox_loop)
    asyncSetUp = fixtures.BoundaryTests.asyncSetUp
    asyncTearDown = fixtures.BoundaryTests.asyncTearDown
    admitted = fixtures.BoundaryTests.admitted
    identity = fixtures.BoundaryTests.identity
    stage_event = fixtures.BoundaryTests.stage_event
    stage = fixtures.BoundaryTests.stage

    def addressed(self, user='alice', group='g1', text='question', reply=False):
        event = self.stage_event(text, group=group, user=user)
        event.get_messages = lambda: [Reply(id='fixture', sender_id='bot')] if reply else [At(qq='bot')]
        return event

    async def test_mention_and_reply_enter_without_chat_command_and_reuse_cid(self):
        event = self.addressed()
        await self.runtime.entries.ingress(event)
        cid = await self.runtime.entries.selected(event)
        self.assertEqual(get_binding(event)['cid'], cid)
        profile = await self.runtime.repo.get(cid)
        self.assertEqual(profile.mode, 'consult')
        self.assertEqual(profile.identity, self.identity(event).__dict__)
        followup = self.addressed(reply=True)
        await self.runtime.entries.ingress(followup)
        self.assertEqual(await self.runtime.entries.selected(followup), cid)
        self.assertEqual(len(await self.runtime.repo.list()), 1)

    async def test_concurrent_first_messages_and_members_are_isolated(self):
        a, second_a, b, other_group = (self.addressed(), self.addressed(),
                                      self.addressed('bob'), self.addressed(group='g2'))
        await asyncio.gather(*(self.runtime.entries.ingress(e) for e in (a, second_a, b, other_group)))
        selected = [await self.runtime.entries.selected(e) for e in (a, second_a, b, other_group)]
        self.assertEqual(selected[0], selected[1])
        self.assertEqual(len(set(selected)), 3)
        self.assertEqual(len(await self.runtime.repo.list()), 3)

    async def test_exit_then_address_resumes_history_but_never_old_reply(self):
        first = self.addressed()
        await self.runtime.entries.ingress(first)
        cid = await self.runtime.entries.selected(first)
        await self.runtime.entries.stop_replies(self.addressed(text='/exit'))
        self.assertFalse(await self.runtime.entries.can_send(first))
        fresh = self.addressed(reply=True)
        await self.runtime.entries.ingress(fresh)
        self.assertEqual(await self.runtime.entries.selected(fresh), cid)
        self.assertFalse(await self.runtime.entries.can_send(first))
        self.assertTrue(await self.runtime.entries.can_send(fresh))

    async def test_restart_resumes_only_live_member_profile(self):
        event = self.addressed()
        await self.runtime.entries.ingress(event)
        cid = await self.runtime.entries.selected(event)
        await self.runtime.entries.exit(self.addressed(text='/chat exit'))
        restarted = CidRuntime(self.manager, self.context, self.runtime.settings)
        restarted.ready = True
        fresh = self.addressed()
        await restarted.entries.ingress(fresh)
        self.assertEqual(await restarted.entries.selected(fresh), cid)

    async def test_help_inspection_unaddressed_and_unknown_commands_create_no_cid(self):
        for text in ('/help', '/access me', '/chat help', '/session', '/chat exit'):
            await self.runtime.entries.ingress(self.addressed(text=text))
        for event in (self.stage_event(group='g1'), self.addressed(text=''),
                      self.addressed(text='/unreviewed command')):
            with self.assertRaises(PolicyError):
                await self.runtime.entries.ingress(event)
        self.assertEqual(await self.runtime.repo.list(), [])
        self.context.get_current_chat_provider_id.assert_not_awaited()

    async def test_private_still_requires_explicit_entry_and_revocation_blocks_group(self):
        with self.assertRaisesRegex(PolicyError, '未进入会话'):
            await self.runtime.entries.ingress(self.stage_event(user='alice'))
        group = self.addressed()
        self.runtime.access.settings['admissions'] = []
        with self.assertRaises(PolicyError):
            await self.runtime.entries.ingress(group)
        self.assertEqual(await self.runtime.repo.list(), [])

    async def test_exit_between_ingress_and_prepare_prevents_automatic_reentry(self):
        event = self.addressed()
        original = self.runtime.prepare
        async def race(current):
            # A concurrent exit commits before the already received message binds.
            await self.runtime.entries.stop_replies(self.addressed(text='/exit'))
            return await original(current)
        # Start attached so the exit increments the delivery epoch.
        await self.runtime.management.create(event)
        with patch.object(self.runtime, 'prepare', side_effect=race):
            with self.assertRaisesRegex(PolicyError, '入口已退出'):
                await self.runtime.entries.ingress(event)
        self.assertEqual((await self.runtime.entries.get(self.identity(event)))['state'], 'standby')
        self.assertEqual(await self.runtime.repo.query('SELECT * FROM request_bindings'), [])

    async def test_exit_while_already_standby_invalidates_an_inflight_first_message(self):
        for previously_exited in (False, True):
            event = self.addressed(user='existing' if previously_exited else 'new')
            control = self.addressed(user=event.get_sender_id(), text='/exit')
            if previously_exited:
                await self.runtime.entries.stop_replies(control)
            original = self.runtime.prepare
            async def race(current):
                await self.runtime.entries.stop_replies(control)
                return await original(current)
            with patch.object(self.runtime, 'prepare', side_effect=race):
                with self.assertRaisesRegex(PolicyError, '入口已退出'):
                    await self.runtime.entries.ingress(event)
        self.assertEqual(await self.runtime.repo.list(), [])

    async def test_real_waking_stage_auto_enters_only_directly_addressed_group(self):
        self.manager.config._cfg['group_reply_requires_direct_address'] = True
        stage = await self.stage()
        event = self.addressed()
        with patch.object(fixtures.waking.star_handlers_registry, 'get_handlers_by_event_type', return_value=[]), \
             patch.object(fixtures.waking.SessionPluginManager, 'filter_handlers_by_session', AsyncMock(return_value=[])):
            await stage.process(event)
        event.stop_event.assert_not_called()
        self.assertEqual((await self.runtime.entries.get(self.identity(event)))['state'], 'attached')

