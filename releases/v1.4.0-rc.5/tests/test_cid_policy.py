import asyncio
import copy
import json
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace as NS
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from astrbot.core.agent.tool import ToolSet
from astrbot.core.cid_runtime import DASHBOARD_ACTOR, request_scope
from astrbot.core.workspace_runtime import authorize_tool, display_prefix
from astrbot_plugin_task_workspace.binding import BINDING_EXTRA_KEY
from astrbot_plugin_task_workspace.capabilities import validate_arguments, validate_expression
from astrbot_plugin_task_workspace.cid_runtime import CidRuntime, CidScheduler
from astrbot_plugin_task_workspace.context_assembly import ContextFragment
from astrbot_plugin_task_workspace.profiles import ConversationProfile, PolicyError, canonical
from astrbot_plugin_task_workspace.access import Identity
from astrbot_plugin_task_workspace.config import TaskWorkspaceConfig
from dataclasses import asdict
from astrbot_plugin_task_workspace.store import Store
from astrbot_plugin_task_workspace.usage_ledger import estimate_cost, extract_usage
from test_windows import Event, sandbox_loop


class MemoryConversations:
    def __init__(self):
        self.items = {}
        self.selected = {}

    async def new_conversation(self, umo, platform=None, title=None, **kw):
        cid = 'cid-' + str(len(self.items))
        self.items[cid] = NS(cid=cid, user_id=umo, title=title, history='[]')
        self.selected[umo] = cid
        return cid

    async def get_curr_conversation_id(self, umo):
        return self.selected.get(umo)

    async def switch_conversation(self, umo, cid):
        self.selected[umo] = cid

    async def get_conversation(self, umo, cid):
        return self.items.get(cid)

    async def update_conversation(self, umo, cid, history=None, **kw):
        if history is not None:
            self.items[cid].history = json.dumps(history)
        for key, value in kw.items():
            if value is not None:
                setattr(self.items[cid], key, value)


class PolicyTests(unittest.IsolatedAsyncioTestCase):
    loop_factory = staticmethod(sandbox_loop)

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'cid.db')
        await self.store.migrate()
        self.cm = MemoryConversations()
        self.manager = NS(store=self.store, cm=self.cm, _sender=lambda e: e.get_sender_id(),
            _umo=lambda e: e.unified_msg_origin, check_access=lambda e: None,
            refresh_policy=AsyncMock(), policy=NS(load_profiles=lambda p: None))
        self.context = NS(persona_manager=NS(get_persona_v3_by_id=lambda _: {'name': 'default', 'tools': None},
            get_default_persona_v3=AsyncMock(return_value=None)),
            get_current_chat_provider_id=AsyncMock(return_value='test-provider'),
            get_llm_tool_manager=lambda: NS(get_func=lambda name: NS(active=True)),
            get_provider_by_id=lambda name: NS() if name == 'test-provider' else None)
        self.manager.config = TaskWorkspaceConfig({'enabled': True, 'allowed_sessions': ['p:FriendMessage:1']})
        self.runtime = CidRuntime(self.manager, self.context, {'access': {
            'admissions': [{'target': {'kind':'user','platform':'p','bot':'bot','user_id':'admin'}, 'enabled':True}],
            'workspace_owners': [{'kind':'user','platform':'p','bot':'bot','user_id':'admin'}]},
            'consult_providers': ['test-provider']})
        self.manager.cid_runtime = self.runtime
        self.runtime.ready = True
        self.native = NS(validate=AsyncMock())
        self.context._task_workspace_service = NS(cid_runtime=self.runtime, native=self.native, available=True)
        self.context._cid_policy_required = True
        self.event = Event()
        self.event.message_obj = NS(message_id='msg-1')
        self.event.get_self_id = lambda: 'bot'

    async def asyncTearDown(self):
        self.store.close()
        self.tmp.cleanup()

    async def profile(self, cid='a', mode='consult', owner='admin', tools=()):
        profile = ConversationProfile(cid=cid, umo=self.event.unified_msg_origin, owner_id=owner,
            identity=asdict(Identity.event(self.event)),
            mode=mode, tool_policy={'allowed_tools': list(tools)})
        await self.runtime.repo.create(profile)
        self.cm.items[cid] = NS(cid=cid, user_id=profile.umo, title=cid, history='[]')
        self.cm.selected[profile.umo] = cid
        identity = Identity.event(self.event)
        state = await self.runtime.entries.get(identity)
        if owner == identity.user_id:
            await self.runtime.entries.attach(identity, profile, state["revision"])
        return profile

    async def freeze(self, profile, event=None):
        event = event or self.event
        snapshot = await self.runtime.policy.freeze(profile, event)
        event.set_extra(BINDING_EXTRA_KEY, snapshot)
        return snapshot

    async def test_consult_does_not_gain_shell_from_bad_configuration(self):
        profile = await self.profile(tools=['astrbot_execute_shell'])
        await self.freeze(profile)
        with self.assertRaisesRegex(PolicyError, '模式'):
            await authorize_tool(self.context, self.event, 'astrbot_execute_shell')
        self.native.validate.assert_not_awaited()

    async def test_linux_keeps_native_tools_windows_gets_reviewed_auxiliary(self):
        profile = await self.profile(mode='linux_local', tools=['astrbot_execute_shell'])
        await self.freeze(profile)
        await authorize_tool(self.context, self.event, 'astrbot_execute_shell')
        self.native.validate.assert_awaited_once()
        win = await self.profile('win', 'windows_remote', tools=['deepseek_web_search'])
        await self.freeze(win)
        with patch.object(self.runtime.capabilities, 'readiness', return_value=(True, 'ready')):
            await authorize_tool(self.context, self.event, 'deepseek_web_search', {'query': 'public'})
        with self.assertRaises(PolicyError):
            await authorize_tool(self.context, self.event, 'astrbot_execute_shell')

    async def test_owner_forgery_snapshot_mutation_and_missing_binding_denied(self):
        profile = await self.profile()
        snapshot = await self.freeze(profile)
        forged = copy.deepcopy(snapshot)
        forged['owner'] = 'other'
        with self.assertRaises(PolicyError):
            await self.runtime.policy.validate(forged)
        with self.assertRaises(PolicyError):
            await self.runtime.policy.validate(snapshot, Event(sender='intruder'))
        with self.assertRaisesRegex(RuntimeError, '冻结绑定'):
            await authorize_tool(self.context, Event(), 'deepseek_web_search')

    async def test_revocation_immediate_in_frozen_request(self):
        profile = await self.profile(tools=['deepseek_web_search'])
        snapshot = await self.freeze(profile)
        profile.tool_policy = {'allowed_tools': []}
        profile.revision += 1
        await self.runtime.repo.replace(profile, 1)
        with self.assertRaises(PolicyError):
            await self.runtime.policy.validate(snapshot, self.event, tool='deepseek_web_search')

    async def test_permission_addition_only_applies_to_new_requests(self):
        profile = await self.profile()
        snapshot = await self.freeze(profile)
        profile.tool_policy = {'allowed_tools': ['deepseek_web_search']}
        profile.revision += 1
        await self.runtime.repo.replace(profile, 1)
        with self.assertRaises(PolicyError):
            await self.runtime.policy.validate(snapshot, self.event, tool='deepseek_web_search')
        await self.runtime.policy.validate(await self.freeze(profile), self.event, tool='deepseek_web_search')

    async def test_snapshot_survives_selection_change(self):
        profile = await self.profile()
        snapshot = await self.freeze(profile)
        await self.profile('b')
        self.assertEqual((await self.runtime.policy.validate(snapshot, self.event)).cid, 'a')
        self.assertIn('咨询', display_prefix(self.event))

    async def test_platform_redelivery_is_not_repeated_text_dedup(self):
        await self.profile()
        with patch('astrbot.core.skills.SkillManager') as manager:
            manager.return_value.list_skills.return_value = []
            await self.runtime.prepare(self.event)
            duplicate = Event()
            duplicate.message_obj = self.event.message_obj
            duplicate.get_self_id = self.event.get_self_id
            with self.assertRaisesRegex(PolicyError, '重复投递'):
                await self.runtime.prepare(duplicate)
            duplicate.message_obj = NS(message_id='msg-2')
            await self.runtime.prepare(duplicate)
        self.assertEqual(len(await self.runtime.repo.query('SELECT * FROM event_receipts')), 2)

    async def test_strict_management_idempotence_and_revision(self):
        profile = await self.profile()
        operation = dict(action='rename', target_cid='a', arguments={'title': 'next'}, expected_revision=1, operation_id='op-1')
        first = await self.runtime.management.execute(self.event, operation)
        self.assertEqual(await self.runtime.management.execute(self.event, operation), first)
        with self.assertRaises(PolicyError):
            await self.runtime.management.execute(self.event, {**operation, 'owner': 'admin'})
        with self.assertRaisesRegex(PolicyError, '不同参数'):
            await self.runtime.management.execute(self.event, {**operation, 'arguments': {'title': 'different'}})
        with self.assertRaisesRegex(PolicyError, '状态已变化'):
            await self.runtime.management.execute(self.event, {**operation, 'operation_id': 'op-2'})
        self.assertEqual((await self.runtime.repo.get(profile.cid)).title, 'next')

    async def test_active_reset_refused_before_any_history_write(self):
        profile = await self.profile()
        await self.freeze(profile)
        self.cm.items['a'].history = '[{"role":"user","content":"keep"}]'
        async with self.runtime.request_slot(self.event):
            with self.assertRaisesRegex(PolicyError, '活跃'):
                await self.runtime.management.execute(self.event, dict(action='reset', target_cid='a', arguments={}, expected_revision=1, operation_id='reset-1'))
        self.assertIn('keep', self.cm.items['a'].history)

    async def test_private_cache_scopes_and_reauthorizes(self):
        a = await self.profile()
        frozen = await self.freeze(a)
        produce = AsyncMock(return_value={'text': 'owned'})
        for _ in range(2):
            await self.runtime.policy.cached(frozen, 'query', {'q': 'same'}, 'v1', 60, produce)
        produce.assert_awaited_once()
        b = await self.profile('b')
        await self.runtime.policy.cached(await self.freeze(b), 'query', {'q': 'same'}, 'v1', 60, produce)
        self.assertEqual(produce.await_count, 2)
        a.status = 'archived'
        a.revision += 1
        await self.runtime.repo.replace(a, 1)
        with self.assertRaises(PolicyError):
            await self.runtime.policy.cached(frozen, 'query', {}, 'v1', 60, produce)

    async def test_fragment_dedup_only_when_effectively_present(self):
        profile = await self.profile()
        await self.freeze(profile)
        self.event.set_extra('_cid_base_system', 'stable persona')
        self.event.set_extra('_cid_fragments', [ContextFragment('mem', '1', 'memory', 'quoted material')])
        provider = NS(meta=lambda: NS(id='test-provider'))
        req = NS(conversation=self.cm.items['a'], system_prompt='stable persona', func_tool=ToolSet(), contexts=[])
        await self.runtime.assembler.assemble(self.event, req, provider)
        prefix = req.system_prompt
        await self.runtime.assembler.save_history(self.event, req.contexts + [{'role': 'user', 'content': 'q'}, {'role': 'assistant', 'content': 'a'}])
        await self.freeze(profile)
        req.system_prompt = 'stable persona'
        await self.runtime.assembler.assemble(self.event, req, provider)
        self.assertEqual(prefix, req.system_prompt)
        self.assertEqual(sum('quoted material' in str(m) for m in req.contexts), 1)
        self.cm.items['a'].history = '[]'
        await self.runtime.assembler.assemble(self.event, req, provider)
        self.assertEqual(sum('quoted material' in str(m) for m in req.contexts), 1)

    async def test_unknown_attempts_nullable_usage_and_distinct_repeats(self):
        profile = await self.profile()
        await self.freeze(profile)
        with request_scope(self.context, self.event):
            for _ in range(2):
                await self.runtime.usage.network(self.event, AsyncMock(return_value={'usage': {}}), 'p', 'm', {'messages': ['private']}, 'chat')
            with self.assertRaises(TimeoutError):
                await self.runtime.usage.network(self.event, AsyncMock(side_effect=TimeoutError), 'p', 'm', {}, 'chat')
        requests = await self.runtime.repo.query('SELECT * FROM model_requests')
        attempts = await self.runtime.repo.query('SELECT * FROM model_attempts')
        self.assertEqual((len(requests), len(attempts)), (3, 3))
        self.assertTrue(all(r['input_tokens'] is None and r['cost'] is None for r in attempts))
        self.assertEqual([a['status'] for a in attempts].count('unknown'), 1)
        self.assertNotIn('private', canonical(requests))
        self.assertIsNone((await self.runtime.usage.summary(profile))['cost'])

    async def test_dashboard_identity_must_be_host_mapped(self):
        profile = await self.profile()
        token = DASHBOARD_ACTOR.set(NS(username='viewer', scopes=['data']))
        try:
            with self.assertRaises(PolicyError):
                await self.runtime.dashboard.authorize(profile)
            self.runtime.access.settings['dashboard_identities'] = {'viewer': asdict(Identity.event(self.event))}
            await self.runtime.dashboard.authorize(profile)
            profile.owner_id = 'other'
            with self.assertRaises(PolicyError):
                await self.runtime.dashboard.authorize(profile)
        finally:
            DASHBOARD_ACTOR.reset(token)

    async def test_missing_cli_and_search_readiness_are_explicit(self):
        self.assertEqual(self.runtime.zhihu.readiness(), (False, 'CLI 未安装'))
        self.assertFalse(self.runtime.capabilities.readiness('deepseek_web_search')[0])
        profile = await self.profile(tools=['deepseek_web_search'])
        snapshot = await self.freeze(profile)
        self.assertEqual(await self.runtime.capabilities.effective(snapshot, self.event), [])

    async def test_retry_attempts_share_one_logical_request(self):
        from astrbot.core.provider.sources.request_retry import retry_provider_request
        class TransientError(RuntimeError):
            status_code = 500
        await self.freeze(await self.profile())
        factory = AsyncMock(side_effect=[TransientError('temporary'), {'usage': {'prompt_tokens': 30, 'completion_tokens': 4}}])
        with request_scope(self.context, self.event):
            await retry_provider_request('test', factory, max_attempts=2, cid_provider='p', cid_model='m', cid_payload={'messages': []})
        self.assertEqual(len(await self.runtime.repo.query('SELECT * FROM model_requests')), 1)
        attempts = await self.runtime.repo.query('SELECT * FROM model_attempts')
        self.assertEqual([r['status'] for r in attempts], ['unknown', 'completed'])
        self.assertEqual(attempts[-1]['input_tokens'], 30)
        self.assertIsNone(attempts[-1]['cached_tokens'])

    async def test_saved_summary_reused_by_a_new_assembler(self):
        from astrbot_plugin_task_workspace.context_assembly import ContextAssembler
        profile = await self.profile()
        await self.freeze(profile)
        original = [{'role': role, 'content': f'{role}-{i}'} for i in range(4) for role in ('user', 'assistant')]
        self.cm.items['a'].history = json.dumps(original)
        self.event.set_extra('_cid_base_system', 'stable persona')
        self.runtime.settings.update(output_reserve_tokens=0, tool_reserve_tokens=0)
        provider = NS(meta=lambda: NS(id='p'), provider_config={'max_context_tokens': 1000},
                      text_chat=AsyncMock(return_value=NS(role='assistant', completion_text='quoted summary')))
        req = NS(conversation=self.cm.items['a'], system_prompt='stable persona', func_tool=ToolSet(), contexts=[], prompt='next')
        await self.runtime.assembler.assemble(self.event, req, provider)
        with patch('astrbot.core.agent.context.token_counter.EstimateTokenCounter.count_tokens', side_effect=[1000, 100]):
            await self.runtime.assembler.compress(self.event, req, provider)
        state = await self.runtime.assembler.state('a')
        self.assertEqual((state['epoch'], state['summary_revision'], state['covered_count']), (1, 1, 6))
        self.assertEqual(json.loads(self.cm.items['a'].history), original)
        self.runtime.assembler = ContextAssembler(self.runtime)
        req.system_prompt = 'stable persona'
        await self.runtime.assembler.assemble(self.event, req, provider)
        await self.runtime.assembler.compress(self.event, req, provider)
        provider.text_chat.assert_awaited_once()
        self.assertEqual(sum('quoted summary' in str(m) for m in req.contexts), 1)

    async def test_memory_revocation_applies_to_completed_background_origin(self):
        profile = await self.profile()
        snapshot = await self.freeze(profile)
        await self.runtime.repo.query("UPDATE request_bindings SET status='completed' WHERE request_id=?", (snapshot['request_id'],))
        self.assertTrue(await self.runtime.policy.memory_allowed(snapshot, 'write'))
        profile.memory_policy['write'] = False
        profile.revision += 1
        await self.runtime.repo.replace(profile, 1)
        self.assertFalse(await self.runtime.policy.memory_allowed(snapshot, 'write'))

    async def test_core_history_writes_require_the_cid_writer_scope(self):
        from astrbot.core.cid_runtime import conversation_write
        from astrbot.core.conversation_mgr import ConversationManager
        profile = await self.profile()
        await self.freeze(profile)
        db = NS(update_conversation=AsyncMock())
        cm = ConversationManager(db)
        cm._cid_runtime = self.runtime
        with request_scope(self.context, self.event):
            with self.assertRaisesRegex(RuntimeError, '保存器'):
                await cm.update_conversation(profile.umo, profile.cid, history=[])
            with conversation_write(profile.umo, profile.cid):
                await cm.update_conversation(profile.umo, profile.cid, history=[])
        db.update_conversation.assert_awaited_once()

    async def test_live_plugin_revocation_does_not_wait_for_cache_expiry(self):
        from astrbot.core.cid_runtime import publish_capability, revoke_capability
        class Search:
            config = {'api_key': 'fixture-only'}
        search = Search()
        self.context.get_llm_tool_manager = lambda: NS(get_func=lambda name: NS(active=True))
        publish_capability(self.context, 'astrbot_plugin_deepseek_search', search, version='1.1.0+cid1')
        self.assertTrue(self.runtime.capabilities.readiness('deepseek_web_search')[0])
        revoke_capability(self.context, 'astrbot_plugin_deepseek_search', search)
        self.assertFalse(self.runtime.capabilities.readiness('deepseek_web_search')[0])

    async def test_zhihu_subprocess_receives_only_reviewed_arguments(self):
        profile = await self.profile(tools=['zhihu_query'])
        await self.freeze(profile)
        self.runtime.zhihu.binary = Path('/fixture/zhihu')
        self.runtime.zhihu.version = 'fixture-v1'
        self.runtime.zhihu._spawn = AsyncMock(return_value='public result')
        with patch.object(self.runtime.capabilities, 'readiness', return_value=(True, 'ready')):
            with request_scope(self.context, self.event):
                await self.runtime.zhihu.query(self.event, {'operation': 'search_zhihu', 'query': 'a; $(id)', 'count': 2})
        self.runtime.zhihu._spawn.assert_awaited_once_with(['/fixture/zhihu', 'search', 'zhihu', '--query', 'a; $(id)', '--count', '2'])

    async def test_log_filter_does_not_keep_prompt_or_exception_body(self):
        import io
        import logging
        from astrbot.core.cid_runtime import install_private_log_filter
        previous = logging.getLogRecordFactory()
        stream = io.StringIO()
        logger = logging.getLogger('cid-private-fixture')
        handler = logging.StreamHandler(stream)
        logger.addHandler(handler)
        try:
            install_private_log_filter()
            with request_scope(self.context, self.event):
                logger.warning('private prompt: %s', 'fixture-secret')
            self.assertNotIn('fixture-secret', stream.getvalue())
            self.assertIn('length=', stream.getvalue())
        finally:
            logging.setLogRecordFactory(previous)
            logger.removeHandler(handler)

    async def test_reload_requires_new_auxiliary_generation(self):
        from astrbot.core.cid_runtime import publish_capability
        class Search:
            config = {'api_key': 'fixture-only'}
        search = Search()
        publish_capability(self.context, 'astrbot_plugin_deepseek_search', search, version='1.1.0+cid1')
        await self.profile(tools=['deepseek_web_search'])
        with patch('astrbot.core.skills.SkillManager') as manager:
            manager.return_value.list_skills.return_value = []
            snapshot = await self.runtime.prepare(self.event)
        self.assertIn('deepseek_web_search', await self.runtime.capabilities.effective(snapshot, self.event))
        publish_capability(self.context, 'astrbot_plugin_deepseek_search', search, version='1.1.0+cid1')
        with self.assertRaisesRegex(PolicyError, '重载'):
            await self.runtime.capabilities.authorize(snapshot, self.event, 'deepseek_web_search', {'query': 'q'})

    async def test_anthropic_stream_keeps_initial_cache_usage(self):
        await self.freeze(await self.profile())
        async def stream():
            yield {'type': 'message_start', 'message': {'usage': {'input_tokens': 3, 'cache_read_input_tokens': 5, 'cache_creation_input_tokens': 0}}}
            yield {'type': 'message_delta', 'usage': {'output_tokens': 4}}
        tracked = await self.runtime.usage.network(self.event, AsyncMock(return_value=stream()), 'p', 'm', {}, 'chat', usage_format='anthropic')
        async for _ in tracked:
            pass
        row = (await self.runtime.repo.query('SELECT * FROM model_attempts'))[0]
        self.assertEqual((row['input_tokens'], row['cached_tokens'], row['output_tokens']), (8, 5, 4))


class AuxiliaryArgumentTests(unittest.TestCase):
    def test_zhihu_rejects_private_actions_flags_and_shell_payload_fields(self):
        for args in ({'operation': 'upload'}, {'operation': 'hot', 'flags': '--auth'},
                     {'operation': 'search_zhihu', 'query': 'q', 'count': True}):
            with self.assertRaises(PolicyError):
                validate_arguments('zhihu_query', args)
        validate_arguments('zhihu_query', {'operation': 'search_zhihu', 'query': 'a; $(id)', 'count': 2})

    def test_plot_and_render_reject_unsafe_inputs(self):
        for text in ("__import__('os').system('id')", 'x.__class__', 'x**999', '[x for x in range(10)]', '9'*400):
            with self.assertRaises(PolicyError):
                validate_expression(text)
        validate_expression('sin(x) + x**2')
        for text in ('<img src=x>', r'\input{/etc/passwd}', '![image](https://private.example)'):
            with self.assertRaises(PolicyError):
                validate_arguments('render_latex_formula', {'latex': text})

    def test_missing_usage_is_not_zero_and_responses_totals_are_preserved(self):
        self.assertEqual(extract_usage({}), {})
        self.assertEqual(extract_usage({'object': 'response', 'usage': {'input_tokens': 12, 'output_tokens': 4, 'input_tokens_details': {'cached_tokens': 8}}})['input_tokens'], 12)
        usage = extract_usage({'usage': {'input_tokens': 3, 'cache_read_input_tokens': 5, 'cache_creation_input_tokens': 2, 'output_tokens': 4}})
        self.assertEqual(usage['input_tokens'], 10)
        self.assertIsNone(estimate_cost(usage, {}))


class SchedulerTests(unittest.IsolatedAsyncioTestCase):
    loop_factory = staticmethod(sandbox_loop)

    async def test_consult_reserved_and_queue_cancellation_releases_capacity(self):
        scheduler = CidScheduler(global_limit=3, consult_reserve=1, user_limit=3)
        release = asyncio.Event()
        entered = asyncio.Queue()
        async def work(cid):
            async with scheduler.acquire('owner', cid, 'linux_local'):
                await entered.put(cid)
                await release.wait()
        tasks = [asyncio.create_task(work(str(i))) for i in range(3)]
        await asyncio.wait_for(entered.get(), 1)
        await asyncio.wait_for(entered.get(), 1)
        async with asyncio.timeout(1):
            async with scheduler.acquire('owner', 'consult', 'consult'):
                self.assertEqual(entered.qsize(), 0)
        tasks[2].cancel()
        await asyncio.gather(tasks[2], return_exceptions=True)
        release.set()
        await asyncio.gather(*tasks[:2])
        self.assertFalse(scheduler.pending)
        self.assertFalse(scheduler.locks)
