"""Actual OneBot sends share a three-second destination queue and live guards."""
import asyncio
from unittest.mock import AsyncMock
import unittest
from types import SimpleNamespace as NS

from astrbot.core import cid_runtime as core
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent as QQ
import test_error_notices as fixtures
from test_windows import sandbox_loop


class MessageRateTests(unittest.IsolatedAsyncioTestCase):
    loop_factory = staticmethod(sandbox_loop)
    asyncSetUp = fixtures.ErrorNoticeTests.asyncSetUp
    asyncTearDown = fixtures.ErrorNoticeTests.asyncTearDown
    admitted = fixtures.ErrorNoticeTests.admitted
    local_event = fixtures.ErrorNoticeTests.local_event

    def limiter(self):
        self.now = 100.0
        self.sleeps = []
        async def sleep(delay):
            self.sleeps.append(delay)
            self.now += delay
        self.runtime.reply_deliveries = core.ReplyWindowLimiter(clock=lambda: self.now, sleep=sleep)
        self.runtime.message_delivery_limiter = core.MessageDeliveryLimiter(
            clock=lambda: self.now, sleep=sleep)
        return self.runtime.message_delivery_limiter

    async def test_actual_adapter_text_and_images_share_three_second_queue(self):
        self.limiter()
        sent = []
        async def record(**kw): sent.append((self.now, kw['message']))
        bot = NS(send_private_msg=AsyncMock(side_effect=record))
        event = await self.local_event(user='100')
        with core.request_scope(self.context, event):
            await QQ.send_message(bot, MessageChain().message('first'), session_id='100')
            await QQ._dispatch_send(bot, None, False, '100', [{'type':'image','data':{'file':'fixture'}}])
            await QQ.send_message(bot, MessageChain().message('last'), session_id='100')
        self.assertEqual([r[0] for r in sent], [100,103,106])
        self.assertEqual(self.sleeps, [3,3])
        self.assertEqual(sent[1][1][0]['type'], 'image')

    async def test_group_members_share_one_physical_destination_queue(self):
        self.limiter()
        sent = []
        async def send(): sent.append(self.now)
        for user in ('a','b','a'):
            event = await self.local_event(user=user,group='200')
            with core.request_scope(self.context,event):
                await core.paced_qq_send(send,is_group=True,session_id='200')
        self.assertEqual(sent,[100,103,106])

    async def test_different_destinations_do_not_delay_each_other(self):
        self.limiter()
        sent = []
        async def send(): sent.append(self.now)
        for user in ('100','101'):
            event = await self.local_event(user=user)
            with core.request_scope(self.context,event):
                await core.paced_qq_send(send,is_group=False,session_id=user)
        self.assertEqual(sent,[100,100])
        self.assertEqual(self.sleeps,[])

    async def ordinary_event(self):
        event = await self.local_event(user='100')
        await self.runtime.management.command(event,'','')
        event.extras.clear()
        event.text='synthetic request'
        await self.runtime.entries.ingress(event)
        return event

    async def test_exit_during_wait_blocks_queued_body(self):
        limiter = self.limiter()
        event = await self.ordinary_event()
        control = await self.local_event(user='100')
        send = AsyncMock()
        async def sleep(delay):
            self.now += delay
            await self.runtime.entries.exit(control)
        limiter.sleep=sleep
        with core.request_scope(self.context,event):
            await core.paced_qq_send(send,is_group=False,session_id='100')
            await core.paced_qq_send(send,is_group=False,session_id='100')
        send.assert_awaited_once()

    async def test_revocation_during_wait_blocks_queued_body(self):
        limiter = self.limiter()
        event = await self.ordinary_event()
        send=AsyncMock()
        async def sleep(delay):
            self.now += delay
            self.runtime.access.settings['admissions']=[]
        limiter.sleep=sleep
        with core.request_scope(self.context,event):
            await core.paced_qq_send(send,is_group=False,session_id='100')
            await core.paced_qq_send(send,is_group=False,session_id='100')
        send.assert_awaited_once()

    async def test_cancelled_waiter_releases_queue_without_sending(self):
        limiter=self.limiter()
        waiting=asyncio.Event()
        async def sleep(delay):
            waiting.set()
            await asyncio.Event().wait()
        send=AsyncMock()
        await limiter.run('destination',send)
        limiter.sleep=sleep
        task=asyncio.create_task(limiter.run('destination',send))
        await asyncio.wait_for(waiting.wait(),1)
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)
        self.assertEqual(limiter.states['destination']['users'],0)
        send.assert_awaited_once()
        self.now+=3
        await limiter.run('destination',send)
        self.assertEqual(send.await_count,2)

    async def test_failed_transport_is_not_retried_and_next_attempt_waits(self):
        limiter=self.limiter()
        send=AsyncMock(side_effect=RuntimeError('private transport details'))
        with self.assertRaises(RuntimeError): await limiter.run('destination',send)
        send.assert_awaited_once()
        send.side_effect=None
        await limiter.run('destination',send)
        self.assertEqual(self.now,103)
        self.assertEqual(send.await_count,2)

    async def test_mismatched_destination_is_never_sent(self):
        self.limiter()
        event=await self.local_event(user='100')
        send=AsyncMock()
        with core.request_scope(self.context,event):
            await core.paced_qq_send(send,is_group=False,session_id='101')
        send.assert_not_awaited()
        self.assertEqual(self.runtime.message_delivery_limiter.states,{})
