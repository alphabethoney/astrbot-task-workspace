"""Group progress is silent at ingress, watchdog and final notification send."""
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
import unittest

from astrbot_plugin_agent_progress.main import (
    AgentProgress, _allows_progress, ACTION_PREPARE, ACTION_TOOL_CALL,
    ACTION_TOOL_RESULT, ACTION_COMPLETE,
)
from test_windows import sandbox_loop


class GroupProgressTests(unittest.IsolatedAsyncioTestCase):
    loop_factory = staticmethod(sandbox_loop)

    def plugin(self):
        plugin = object.__new__(AgentProgress)
        plugin.context = NS(send_message=AsyncMock())
        plugin._cfg = {'phase_min_interval': 0, 'start_after': 0, 'result_min_steps': 0}
        plugin._spans = {}
        return plugin

    async def test_group_all_trace_actions_are_silent_and_do_not_track_spans(self):
        plugin = self.plugin()
        for action in (ACTION_PREPARE, ACTION_TOOL_CALL, ACTION_TOOL_RESULT, ACTION_COMPLETE):
            await plugin._handle({'umo': 'p:GroupMessage:g', 'span_id': 'group-span',
                                  'action': action, 'fields': {'tool_result': 'error: fixture'}})
        self.assertEqual(plugin._spans, {})
        plugin.context.send_message.assert_not_awaited()

    async def test_stale_group_span_cannot_send_through_watchdog_or_final_guard(self):
        plugin = self.plugin()
        state = plugin._new_span('p:GroupMessage:g', 0)
        plugin._spans['old-group'] = state
        await plugin._check_stuck(200)
        self.assertFalse(state['notified'])
        for text in ('阶段：测试', '异常：测试', '疑似卡住', '完成：测试'):
            await plugin._say(state['umo'], text)
        plugin.context.send_message.assert_not_awaited()

    async def test_group_snapshot_blocks_mismatched_private_destination(self):
        plugin = self.plugin()
        await plugin._say('p:FriendMessage:u', 'fixture', snapshot={'identity': {'group_id': 'g'}})
        plugin.context.send_message.assert_not_awaited()

    async def test_private_progress_still_reports_phase_error_and_summary(self):
        plugin = self.plugin()
        base = {'umo': 'p:FriendMessage:u', 'span_id': 'private-span'}
        await plugin._handle({**base, 'action': ACTION_PREPARE})
        await plugin._handle({**base, 'action': ACTION_TOOL_CALL, 'fields': {'tool_name': 'deepseek_web_search'}})
        await plugin._handle({**base, 'action': ACTION_TOOL_RESULT, 'fields': {'tool_result': 'error: unavailable'}})
        await plugin._handle({**base, 'action': ACTION_COMPLETE, 'fields': {'resp': 'done'}})
        self.assertEqual(plugin.context.send_message.await_count, 2)
        self.assertNotIn('private-span', plugin._spans)
        texts = [call.args[1].get_plain_text() for call in plugin.context.send_message.await_args_list]
        self.assertTrue(texts[0].startswith('阶段：'))
        self.assertTrue(texts[1].startswith('异常：'))
        self.assertNotIn('unavailable', texts[1])

    async def test_private_tool_error_burst_reports_once_without_raw_result(self):
        plugin = self.plugin()
        base = {'umo': 'p:FriendMessage:u', 'span_id': 'private-span'}
        await plugin._handle({**base, 'action': ACTION_PREPARE})
        for i in range(20):
            await plugin._handle({**base, 'action': ACTION_TOOL_RESULT,
                                  'fields': {'tool_result': f'error: secret argument {i}'}})
        await plugin._handle({**base, 'action': ACTION_COMPLETE,
                              'fields': {'resp': 'raw error secret'}})
        plugin.context.send_message.assert_awaited_once()
        self.assertEqual(plugin.context.send_message.await_args.args[1].get_plain_text(),
                         '异常：本次工具调用失败，任务尚未结束，请等待最终回复。')

    async def test_unknown_or_malformed_destination_is_silent(self):
        for umo in ('', 'bad', 'p:Unknown:u', 'p:GroupMessage:g:member'):
            self.assertFalse(_allows_progress(umo))
        self.assertTrue(_allows_progress('p:FriendMessage:u'))
