"""Emergency /exit wins over triggers, quota, stale requests and other members."""
import asyncio
from unittest.mock import AsyncMock, patch
import unittest

from astrbot.core import cid_runtime as core
import test_access_boundaries as fixtures
from astrbot_plugin_task_workspace.profiles import PolicyError
from test_windows import sandbox_loop


class GlobalExitTests(unittest.IsolatedAsyncioTestCase):
    loop_factory = staticmethod(sandbox_loop)
    asyncSetUp = fixtures.BoundaryTests.asyncSetUp
    asyncTearDown = fixtures.BoundaryTests.asyncTearDown
    admitted = fixtures.BoundaryTests.admitted
    identity = fixtures.BoundaryTests.identity
    stage_event = fixtures.BoundaryTests.stage_event
    stage = fixtures.BoundaryTests.stage

    async def test_exit_is_silent_without_admission_or_quota_and_never_creates_cid(self):
        stage = await self.stage()
        event = self.stage_event('/exit')
        self.runtime.access.settings['admissions']=[]
        self.runtime.reply_triggers=core.ReplyWindowLimiter()
        for _ in range(6): self.runtime.reply_triggers.claim(self.identity(event).principal)
        with patch.object(self.runtime.entries,'ingress',AsyncMock()) as ingress:
            await stage.process(event)
        ingress.assert_not_awaited()
        event.send.assert_not_awaited()
        event.stop_event.assert_called_once()
        self.assertEqual((await self.runtime.entries.get(self.identity(event)))['state'],'standby')
        self.assertEqual(await self.runtime.repo.list(),[])
        self.context.get_current_chat_provider_id.assert_not_awaited()

    async def test_unaddressed_group_exit_stops_only_its_sender(self):
        stage=await self.stage()
        self.manager.config._cfg['group_reply_requires_direct_address']=True
        alice=self.stage_event('/exit',group='g',user='a')
        bob=self.stage_event('/exit',group='g',user='b')
        a=await self.runtime.management.create(alice)
        b=await self.runtime.management.create(bob)
        sa=await self.runtime.policy.freeze(a,alice)
        sb=await self.runtime.policy.freeze(b,bob)
        await stage.process(alice)
        self.assertEqual((await self.runtime.entries.get(self.identity(alice)))['state'],'standby')
        self.assertEqual(await self.runtime.entries.selected(bob),b.cid)
        with self.assertRaises(PolicyError): await self.runtime.policy.validate(sa)
        await self.runtime.policy.validate(sb)
        alice.send.assert_not_awaited()

    async def test_exit_cancels_running_task_and_preserves_history_profile(self):
        event=self.stage_event('synthetic question',user='person')
        profile=await self.runtime.management.create(event)
        await self.runtime.entries.ingress(event)
        started=asyncio.Event()
        async def running():
            async with self.runtime.request_slot(event):
                started.set()
                await asyncio.Event().wait()
        task=asyncio.create_task(running())
        await asyncio.wait_for(started.wait(),1)
        control=self.stage_event('/exit',user='person')
        await (await self.stage()).process(control)
        await asyncio.gather(task,return_exceptions=True)
        self.assertTrue(task.cancelled())
        self.assertTrue(event.get_extra('agent_stop_requested'))
        self.assertEqual((await self.runtime.repo.query('SELECT status FROM request_bindings'))[0]['status'],'cancelled')
        self.assertIsNotNone(await self.runtime.repo.get(profile.cid))
        self.assertFalse(await self.runtime.entries.can_send(event))
        control.send.assert_not_awaited()

    async def test_exit_is_idempotent_and_explicit_reentry_does_not_replay_old_reply(self):
        event=self.stage_event('/exit',user='person')
        p=await self.runtime.management.create(event)
        old=await self.runtime.policy.freeze(p,event)
        await self.runtime.entries.stop_replies(event)
        first=await self.runtime.entries.get(self.identity(event))
        await self.runtime.entries.stop_replies(event)
        self.assertEqual(first,await self.runtime.entries.get(self.identity(event)))
        fresh=self.stage_event('/chat',user='person')
        await self.runtime.management.command(fresh,'','')
        self.assertEqual(await self.runtime.entries.selected(fresh),p.cid)
        with self.assertRaises(PolicyError): await self.runtime.policy.validate(old,allow_completed=True)

    async def test_exit_does_not_stop_same_person_in_another_entry(self):
        private=self.stage_event('/exit',user='person')
        group=self.stage_event('/help',user='person',group='g')
        p=await self.runtime.management.create(private)
        g=await self.runtime.management.create(group)
        old=await self.runtime.policy.freeze(p,private)
        other=await self.runtime.policy.freeze(g,group)
        await self.runtime.entries.stop_replies(private)
        await self.runtime.policy.validate(other)
        self.assertEqual(await self.runtime.entries.selected(group),g.cid)
        with self.assertRaises(PolicyError): await self.runtime.policy.validate(old)

    async def test_cancel_between_validation_and_queue_admission_cannot_resurrect_request(self):
        event=self.stage_event('synthetic question',user='person')
        await self.runtime.management.create(event)
        await self.runtime.entries.ingress(event)
        transaction=self.runtime.repo.transaction
        control=self.stage_event('/exit',user='person')
        async def race(callback):
            if callback.__name__=='admit':
                await self.runtime.entries.stop_replies(control)
            return await transaction(callback)
        with patch.object(self.runtime.repo,'transaction',side_effect=race):
            with self.assertRaisesRegex(PolicyError,'请求已取消'):
                async with self.runtime.request_slot(event):
                    self.fail('cancelled request resumed')
        self.assertEqual((await self.runtime.repo.query('SELECT status FROM request_bindings'))[0]['status'],'cancelled')
        self.assertFalse(self.runtime.scheduler.pending)

    async def test_exit_cancels_bound_request_waiting_for_prepare_lock(self):
        event=self.stage_event('/exit',user='person')
        p=await self.runtime.management.create(event)
        lock=self.runtime._prepare_locks.setdefault(self.identity(event).key,asyncio.Lock())
        await lock.acquire()
        stop=asyncio.create_task(self.runtime.entries.stop_replies(event))
        snapshot=await self.runtime.policy.freeze(p,event)
        lock.release()
        await stop
        with self.assertRaises(PolicyError): await self.runtime.policy.validate(snapshot)
