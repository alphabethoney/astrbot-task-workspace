"""Bounded error delivery across requests, failures, identities and entry exits."""
import asyncio
from dataclasses import dataclass
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch
import unittest

from astrbot.core import cid_runtime as core
from astrbot.core.pipeline.process_stage.method.agent_sub_stages import internal
import test_access_boundaries as fixtures
from test_windows import sandbox_loop


class ErrorNoticeTests(unittest.IsolatedAsyncioTestCase):
    loop_factory = staticmethod(sandbox_loop)
    asyncSetUp = fixtures.BoundaryTests.asyncSetUp
    asyncTearDown = fixtures.BoundaryTests.asyncTearDown
    admitted = fixtures.BoundaryTests.admitted
    identity = fixtures.BoundaryTests.identity
    stage_event = fixtures.BoundaryTests.stage_event
    stage = fixtures.BoundaryTests.stage

    async def local_event(self, user='person', group='', bot='bot'):
        event = self.admitted(user=user, group=group, bot=bot)
        event.text = '/help'
        event.send = AsyncMock()
        await self.runtime.entries.ingress(event)
        return event

    async def test_concurrent_distinct_failures_only_send_one_notice_per_entry(self):
        events = [await self.local_event() for _ in range(40)]
        results = await asyncio.gather(*(core.send_error_notice(
            self.context, e, RuntimeError(f'private payload {i}')) for i,e in enumerate(events)))
        self.assertEqual(sum(results), 1)
        self.assertEqual(sum(e.send.await_count for e in events), 1)
        self.assertTrue(all(e._has_send_oper for e in events))
        text = events[0].send.await_args.args[0].get_plain_text()
        self.assertNotIn('private payload', text)
        self.assertEqual(await self.runtime.repo.list(), [])
        self.context.get_current_chat_provider_id.assert_not_awaited()

    async def test_cooldown_expires_but_same_event_is_never_retried(self):
        clock = Mock(return_value=100)
        self.runtime.error_notices = core.ErrorNoticeGate(clock=clock)
        first = await self.local_event()
        self.assertTrue(await core.send_error_notice(self.context, first, RuntimeError()))
        clock.return_value = 131
        self.assertFalse(await core.send_error_notice(self.context, first, RuntimeError()))
        self.assertTrue(await core.send_error_notice(self.context, await self.local_event(), RuntimeError()))
        first.send.assert_awaited_once()

    async def test_members_groups_private_and_bots_have_independent_cooldowns(self):
        for options in ({'user':'a'}, {'user':'b'}, {'user':'a','group':'g'},
                        {'user':'b','group':'g'}, {'user':'a','group':'other'},
                        {'user':'a','bot':'other-bot'}):
            event = await self.local_event(**options)
            self.assertTrue(await core.send_error_notice(self.context, event, RuntimeError()))
        for options in ({'user':'a'}, {'user':'a','group':'g'}):
            event = await self.local_event(**options)
            self.assertFalse(await core.send_error_notice(self.context, event, RuntimeError()))

    async def test_failed_delivery_is_not_retried_and_does_not_escape(self):
        event = await self.local_event()
        event.send.side_effect = RuntimeError('sensitive transport parameters')
        self.assertFalse(await core.send_error_notice(self.context, event, RuntimeError()))
        self.assertFalse(await core.send_error_notice(self.context, event, RuntimeError()))
        other = await self.local_event()
        self.assertFalse(await core.send_error_notice(self.context, other, RuntimeError()))
        event.send.assert_awaited_once()
        other.send.assert_not_awaited()

    async def test_exit_blocks_late_error_and_reentry_resets_cooldown(self):
        event = await self.local_event()
        await self.runtime.management.command(event, '', '')
        event.extras.clear()
        event.text = 'synthetic question'
        await self.runtime.entries.ingress(event)
        self.assertTrue(await core.send_error_notice(self.context, event, RuntimeError()))
        await self.runtime.entries.exit(event)
        event.extras.pop('_cid_local_response', None)
        late = await self.local_event()
        late.extras = dict(event.extras)
        late._extras = late.extras
        late.extras.pop('_cid_error_notice_attempted', None)
        self.assertFalse(await core.send_error_notice(self.context, late, RuntimeError()))
        late.send.assert_not_awaited()
        fresh = await self.local_event()
        await self.runtime.management.command(fresh, '', '')
        self.assertTrue(await core.send_error_notice(self.context, fresh, RuntimeError()))

    async def test_self_echo_never_reaches_ingress_or_sends_even_when_legacy_flag_disabled(self):
        stage, event = await self.stage(), self.stage_event('/help')
        event.get_sender_id = lambda: event.get_self_id()
        self.assertFalse(stage.ignore_bot_self_message)
        with patch.object(self.runtime.entries, 'ingress', AsyncMock()) as ingress:
            await stage.process(event)
        ingress.assert_not_awaited()
        event.send.assert_not_awaited()
        event.stop_event.assert_called_once()

    async def test_actual_agent_failure_and_failed_notice_do_not_escape_or_repeat(self):
        @dataclass
        class Config:
            provider_wake_prefix: str = ''
            streaming_response: bool = False
        stage = internal.InternalAgentSubStage()
        stage.streaming_response = False
        stage.unsupported_streaming_strategy = 'turn_off'
        stage.main_agent_cfg = Config()
        stage.ctx = NS(plugin_manager=NS(context=self.context))
        event = await self.local_event()
        await self.runtime.management.command(event, '', '')
        event.extras.clear()
        event.text = 'synthetic question'
        await self.runtime.entries.ingress(event)
        event.message_str = event.text
        event.message_obj.message = []
        event.platform_meta = NS(support_streaming_message=False)
        event.send_typing = AsyncMock()
        event.stop_typing = AsyncMock()
        event.send.side_effect = RuntimeError('transport failure secret')
        event.is_stopped = lambda: False
        self.native.begin = AsyncMock()
        self.native.finish = AsyncMock()
        with patch.object(internal, 'build_main_agent', AsyncMock(side_effect=RuntimeError('provider secret'))), \
             patch.object(internal, 'call_event_hook', AsyncMock(return_value=False)):
            self.assertEqual([x async for x in stage.process(event, '')], [])
        event.send.assert_awaited_once()
        event.stop_typing.assert_awaited_once()
        self.assertEqual((await self.runtime.repo.query(
            'SELECT status FROM request_bindings'))[-1]['status'], 'completed')

    async def test_gate_is_bounded_and_recovers_without_eviction_bypass(self):
        clock = Mock(return_value=100)
        gate = core.ErrorNoticeGate(capacity=2, clock=clock)
        self.assertTrue(gate.claim('a'))
        self.assertTrue(gate.claim('b'))
        self.assertFalse(gate.claim('c'))
        self.assertFalse(gate.claim('a'))
        clock.return_value = 131
        self.assertTrue(gate.claim('c'))
        self.assertEqual(len(gate.sent), 1)
