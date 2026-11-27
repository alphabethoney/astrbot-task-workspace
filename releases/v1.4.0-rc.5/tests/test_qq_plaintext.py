import copy
import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

from astrbot.api.event import MessageChain
from astrbot.core.message.components import At, Image, Node, Nodes, Plain
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent
from astrbot.core.utils.qq_plaintext import QQ_TEXT_INSTRUCTION, qq_plain_chain, qq_plain_text
from astrbot.core.agent.tool import ToolSet

import test_cid_policy
from test_windows import sandbox_loop


class QqTextTests(unittest.TestCase):
    def test_headings_emphasis_links_and_lists_become_readable_text(self):
        source = '# 标题\n\n**重点**与 *说明*、~~旧版~~、`/task run`\n\n[来源](https://example.com/a_b?q=1&b=2)\n\n3. 第一项\n4. 第二项\n   - 子项'
        text = qq_plain_text(source)
        self.assertIn('标题\n\n重点与 说明、旧版、/task run', text)
        self.assertIn('来源（https://example.com/a_b?q=1&b=2）', text)
        self.assertIn('3）第一项\n4）第二项\n  • 子项', text)
        for marker in ('# 标题', '**', '~~', '`', '[来源]'):
            self.assertNotIn(marker, text)

    def test_tables_quotes_and_image_links_preserve_values_and_urls(self):
        source = '> **注意**\n\n| 模型 | 费用 |\n| --- | --- |\n| A | **未知** |\n\n![示意](https://example.com/image.png)'
        text = qq_plain_text(source)
        self.assertIn('引用：注意', text)
        self.assertIn('模型：A；费用：未知', text)
        self.assertIn('示意（https://example.com/image.png）', text)
        self.assertNotIn('| ---', text)

    def test_fenced_code_keeps_comments_operators_indentation_and_blank_lines(self):
        code = '# 注释\ndef f(x):\n    return x ** 2  # 原样\n\n\nprint(f(3))'
        self.assertEqual(qq_plain_text('```python\n' + code + '\n```'), code)
        self.assertEqual(qq_plain_text('~~~sh\nfind . -name "*.py"\n~~~'), 'find . -name "*.py"')

    def test_plain_commands_paths_math_json_and_source_are_unchanged(self):
        for text in (
            '/session rename abc 项目_1\nC:\\work\\x.py\nhttps://example.com/a_b?q=1&b=2',
            'x ** 2 + y * z = 3；foo_bar；a_b_c',
            '{"title":"**原始值**", "pattern":"**/*.py"}',
            '# 原始代码\nresult = "**literal**"\nprint(result)',
            '  原本的普通文字\n\n\n保留换行  ',
        ):
            with self.subTest(text=text):
                self.assertEqual(qq_plain_text(text), text)

    def test_nested_components_copied_without_rewriting_original_history_or_images(self):
        image = Image.fromBase64('aGVsbG8=')
        source = MessageChain(chain=[Plain('**一'), Plain('起**'), image,
                                     Nodes([Node([Plain('# 节点')], name='test', uin='123')])],
                              use_markdown_=True, use_t2i_=False)
        original = copy.deepcopy(source)
        output = qq_plain_chain(source)
        self.assertFalse(output.use_markdown_)
        self.assertFalse(output.use_t2i_)
        self.assertEqual(output.chain[0].text, '一起')
        self.assertIs(output.chain[1], image)
        self.assertEqual(output.chain[2].nodes[0].content[0].text, '节点')
        self.assertEqual(source, original)


class QqDeliveryTests(unittest.IsolatedAsyncioTestCase):
    loop_factory = staticmethod(sandbox_loop)

    async def test_private_and_group_sends_clean_only_outgoing_text(self):
        for group in (False, True):
            bot = NS(send_private_msg=AsyncMock(), send_group_msg=AsyncMock())
            chain = MessageChain(chain=[At(qq='123'), Plain('**正常**')])
            await AiocqhttpMessageEvent.send_message(bot, chain, is_group=group, session_id='123')
            sent = (bot.send_group_msg if group else bot.send_private_msg).await_args.kwargs
            self.assertEqual(sent['message'][-1]['data']['text'], '正常')
            self.assertEqual(sent['message'][0]['type'], 'at')
            self.assertEqual(chain.chain[-1].text, '**正常**')

    async def test_forward_send_normalizes_nested_text_with_original_routing(self):
        bot = NS(call_action=AsyncMock())
        node = Node([Plain('**转发正文**')], name='test', uin='123')
        source = MessageChain(chain=[Nodes([node])])
        await AiocqhttpMessageEvent.send_message(bot, source, is_group=True, session_id='123')
        args = bot.call_action.await_args
        self.assertEqual(args.args[0], 'send_group_forward_msg')
        self.assertEqual(args.kwargs['group_id'], '123')
        self.assertEqual(args.kwargs['messages'][0]['data']['content'][0]['data']['text'], '转发正文')
        self.assertEqual(node.content[0].text, '**转发正文**')

    async def test_streaming_chunks_wait_for_complete_markup_and_preserve_media_order(self):
        for fallback in (False, True):
            bot = NS(send_private_msg=AsyncMock())
            event = object.__new__(AiocqhttpMessageEvent)
            image = Image.fromBase64('aGVsbG8=')
            chunks = [MessageChain([Plain('**分')]), MessageChain([Plain('片**')]),
                      MessageChain([image]), MessageChain([Plain('后文')])]

            async def generate():
                for chunk in chunks:
                    yield chunk

            async def send(chain):
                await AiocqhttpMessageEvent.send_message(bot, chain, session_id='123')

            event.send = send
            with patch.object(AstrMessageEvent, 'send_streaming', AsyncMock()):
                await event.send_streaming(generate(), use_fallback=fallback)
            message = bot.send_private_msg.await_args.kwargs['message']
            self.assertEqual([part['type'] for part in message], ['text', 'image', 'text'])
            self.assertEqual(message[0]['data']['text'], '分片')
            self.assertEqual(chunks[0].chain[0].text, '**分')

    async def test_background_session_sender_uses_same_plaintext_boundary(self):
        from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import AiocqhttpAdapter
        from astrbot.core.platform.platform import Platform
        from astrbot.core.platform.message_session import MessageSession
        adapter = object.__new__(AiocqhttpAdapter)
        adapter.bot = NS(send_private_msg=AsyncMock())
        session = MessageSession.from_str('mock:FriendMessage:123')
        with patch.object(Platform, 'send_by_session', AsyncMock()):
            await adapter.send_by_session(session, MessageChain([Plain('# 后台\n\n**通知**')]))
        text = adapter.bot.send_private_msg.await_args.kwargs['message'][0]['data']['text']
        self.assertEqual(text, '后台\n\n通知')


class QqPromptTests(unittest.IsolatedAsyncioTestCase):
    loop_factory = staticmethod(sandbox_loop)
    asyncSetUp = test_cid_policy.PolicyTests.asyncSetUp
    asyncTearDown = test_cid_policy.PolicyTests.asyncTearDown
    profile = test_cid_policy.PolicyTests.profile
    freeze = test_cid_policy.PolicyTests.freeze

    async def test_qq_prompt_is_stable_and_other_platforms_keep_original_rules(self):
        profile = await self.profile()
        await self.freeze(profile)
        self.event.set_extra('_cid_base_system', 'stable persona')
        provider = NS(meta=lambda: NS(id='test-provider'))
        req = NS(conversation=self.cm.items['a'], system_prompt='stable persona', func_tool=ToolSet(), contexts=[])
        self.event.get_platform_name = lambda: 'aiocqhttp'
        await self.runtime.assembler.assemble(self.event, req, provider)
        first = req.system_prompt
        self.assertEqual(first.count(QQ_TEXT_INSTRUCTION), 1)
        await self.runtime.assembler.assemble(self.event, req, provider)
        self.assertEqual(req.system_prompt, first)
        self.event.get_platform_name = lambda: 'webchat'
        await self.runtime.assembler.assemble(self.event, req, provider)
        self.assertNotIn(QQ_TEXT_INSTRUCTION, req.system_prompt)
