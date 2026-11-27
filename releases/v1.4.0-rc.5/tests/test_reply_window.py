"""Rolling six-per-account limits at ingress and actual sends across entries."""
import asyncio
from unittest.mock import AsyncMock, Mock, patch
import unittest

from astrbot.core import cid_runtime as core
from astrbot.core.pipeline.waking_check import stage as waking
import test_access_boundaries as fixtures
import test_message_rate as rate_fixtures
from test_windows import sandbox_loop


class ReplyWindowTests(unittest.IsolatedAsyncioTestCase):
    loop_factory = staticmethod(sandbox_loop)
    asyncSetUp = fixtures.BoundaryTests.asyncSetUp
    asyncTearDown = fixtures.BoundaryTests.asyncTearDown
    admitted = fixtures.BoundaryTests.admitted
    identity = fixtures.BoundaryTests.identity
    stage_event = fixtures.BoundaryTests.stage_event
    stage = fixtures.BoundaryTests.stage
    local_event = rate_fixtures.MessageRateTests.local_event
    limiter = rate_fixtures.MessageRateTests.limiter

    async def test_seventh_trigger_is_silent_before_cid_filters_or_model_work(self):
        stage = await self.stage()
        with patch.object(waking.star_handlers_registry,'get_handlers_by_event_type',return_value=[]) as handlers, \
             patch.object(waking.SessionPluginManager,'filter_handlers_by_session',AsyncMock(return_value=[])):
            for i in range(7):
                event = self.stage_event('/help' if i<6 else '/chat new rejected')
                with patch.object(self.runtime.entries,'ingress',wraps=self.runtime.entries.ingress) as ingress:
                    await stage.process(event)
                    self.assertEqual(ingress.await_count,int(i<6))
                event.send.assert_not_awaited()
            self.assertEqual(handlers.call_count,6)
        event.stop_event.assert_called_once()
        self.assertEqual(await self.runtime.repo.list(),[])
        self.assertEqual(await self.runtime.repo.query('SELECT * FROM request_bindings'),[])
        self.context.get_current_chat_provider_id.assert_not_awaited()

    async def test_account_budget_is_shared_by_private_and_two_groups(self):
        stage = await self.stage()
        with patch.object(waking.star_handlers_registry,'get_handlers_by_event_type',return_value=[]), \
             patch.object(waking.SessionPluginManager,'filter_handlers_by_session',AsyncMock(return_value=[])), \
             patch.object(self.runtime.entries,'ingress',AsyncMock()) as ingress:
            for group in ('','g1','g2','','g1','g2',''):
                event = self.stage_event('/help',group=group,user='person')
                event.get_messages=lambda:[waking.At(qq='bot')]
                await stage.process(event)
            self.assertEqual(ingress.await_count,6)
            await stage.process(self.stage_event('/help',user='other-person'))
            self.assertEqual(ingress.await_count,7)

    async def test_concurrent_triggers_cannot_exceed_six(self):
        stage=await self.stage()
        with patch.object(waking.star_handlers_registry,'get_handlers_by_event_type',return_value=[]), \
             patch.object(waking.SessionPluginManager,'filter_handlers_by_session',AsyncMock(return_value=[])), \
             patch.object(self.runtime.entries,'ingress',AsyncMock()) as ingress:
            await asyncio.gather(*(stage.process(self.stage_event('/help')) for _ in range(25)))
            self.assertEqual(ingress.await_count,6)

    async def test_exit_still_commits_when_account_limit_exhausted(self):
        stage=await self.stage()
        event=self.stage_event('/chat',user='person')
        profile=await self.runtime.management.create(event)
        identity=self.identity(event)
        self.runtime.reply_triggers=core.ReplyWindowLimiter()
        for _ in range(6): self.assertTrue(self.runtime.reply_triggers.claim(identity.principal))
        for command in ('/chat exit','/session exit','/会话 exit'):
            state=await self.runtime.entries.get(identity)
            await self.runtime.entries.attach(identity,profile,state['revision'])
            event=self.stage_event(command,user='person')
            await stage.process(event)
            state=await self.runtime.entries.get(identity)
            self.assertEqual(state['state'],'standby')
            self.assertFalse(state['cid'])
            event.send.assert_not_awaited()

    async def test_rolling_window_recovers_at_sixty_seconds_not_calendar_boundary(self):
        clock=Mock(return_value=100)
        limiter=core.ReplyWindowLimiter(clock=clock,capacity=2)
        for _ in range(6): self.assertTrue(limiter.claim('account'))
        clock.return_value=159.9
        self.assertFalse(limiter.claim('account'))
        self.assertTrue(limiter.claim('other-account'))
        self.assertFalse(limiter.claim('third-account'))
        clock.return_value=160
        self.assertTrue(limiter.claim('account'))
        self.assertEqual(len(limiter.hits['account']),1)

    async def test_actual_outbound_seventh_message_waits_for_account_window(self):
        self.limiter()
        event=await self.local_event(user='100')
        sent=[]
        async def send(): sent.append(self.now)
        with core.request_scope(self.context,event):
            for _ in range(7):
                await core.paced_qq_send(send,is_group=False,session_id='100')
        self.assertEqual(sent,[100,103,106,109,112,115,160])

    async def test_outbound_account_budget_cannot_be_reset_by_switching_entries(self):
        self.limiter()
        limiter=self.runtime.reply_deliveries
        private=await self.local_event(user='100')
        group=await self.local_event(user='100',group='200')
        for _ in range(6): self.assertTrue(limiter.claim(self.identity(private).principal))
        sent=[]
        async def send(): sent.append(self.now)
        with core.request_scope(self.context,group):
            await core.paced_qq_send(send,is_group=True,session_id='200')
        self.assertEqual(sent,[160])
