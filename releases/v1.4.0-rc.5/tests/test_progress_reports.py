"""Replay long tool sequences with a deterministic clock and no transport."""
from unittest.mock import patch
import unittest

from astrbot_plugin_agent_progress.main import (
    ACTION_PREPARE, ACTION_TOOL_CALL, ACTION_TOOL_RESULT, AgentProgress,
    _category_of, _looks_like_error,
)
import test_group_progress as fixtures
from test_windows import sandbox_loop


class ProgressReportTests(unittest.IsolatedAsyncioTestCase):
    loop_factory = staticmethod(sandbox_loop)
    plugin = fixtures.GroupProgressTests.plugin

    async def trace(self, plugin, action, at, fields=None):
        with patch('astrbot_plugin_agent_progress.main.time.monotonic', return_value=at):
            await plugin._handle({'umo': 'p:FriendMessage:u', 'span_id': 'replay',
                                  'action': action, 'fields': fields or {}})

    async def test_reported_shell_poll_sequence_is_one_phase_after_start_delay(self):
        plugin = self.plugin()
        plugin._cfg = {}
        await self.trace(plugin, ACTION_PREPARE, 100)
        for elapsed, tool in ((1, 'astrbot_execute_shell'), (7, 'astrbot_execute_shell'),
                              (40, 'astrbot_shell_session'), (72, 'astrbot_execute_shell'),
                              (103, 'astrbot_shell_session'), (113, 'astrbot_execute_python'),
                              (124, 'astrbot_shell_session'), (187, 'astrbot_execute_shell'),
                              (252, 'astrbot_execute_shell'), (284, 'astrbot_shell_session'),
                              (300, 'astrbot_execute_shell'), (332, 'astrbot_shell_session')):
            await self.trace(plugin, ACTION_TOOL_CALL, 100 + elapsed, {'tool_name': tool})
        plugin.context.send_message.assert_awaited_once()
        text = plugin.context.send_message.await_args.args[1].get_plain_text()
        self.assertIn('执行命令', text)
        self.assertNotIn('其它', text)
        self.assertNotIn('astrbot_shell_session', text)
        self.assertIn('40 秒', text)

    async def test_phase_and_periodic_reports_share_cooldown_and_request_cap(self):
        plugin = self.plugin()
        plugin._cfg = {'start_after': 0, 'interval': 30, 'phase_min_interval': 0,
                       'enable_interval_report': True, 'max_progress_reports': 3}
        await self.trace(plugin, ACTION_PREPARE, 100)
        for elapsed, tool in ((0, 'astrbot_execute_shell'), (5, 'astrbot_file_read_tool'),
                              (20, 'deepseek_web_search'), (30, 'astrbot_file_read_tool'),
                              (31, 'deepseek_web_search'), (60, 'deepseek_web_search'),
                              (120, 'astrbot_execute_shell'), (180, 'astrbot_shell_session')):
            await self.trace(plugin, ACTION_TOOL_CALL, 100 + elapsed, {'tool_name': tool})
        self.assertEqual(plugin.context.send_message.await_count, 3)
        state = plugin._spans['replay']
        self.assertEqual(state['last_sent'], 160)
        self.assertEqual(state['progress_reports'], 3)

    async def test_quiet_and_disabled_progress_stay_silent_even_with_interval_enabled(self):
        for cfg in ({'quiet_mode': True}, {'max_progress_reports': 0}):
            plugin = self.plugin()
            plugin._cfg = {'start_after': 0, 'enable_interval_report': True, **cfg}
            await self.trace(plugin, ACTION_PREPARE, 100)
            await self.trace(plugin, ACTION_TOOL_CALL, 200, {'tool_name': 'astrbot_execute_shell'})
            plugin.context.send_message.assert_not_awaited()

    async def test_quoted_error_is_not_failure_and_actual_failure_reports_once(self):
        plugin = self.plugin()
        await self.trace(plugin, ACTION_PREPARE, 100)
        for text in ('Read source: error: example', 'Search results include Traceback (most recent call last)',
                     'errors: 0'):
            self.assertFalse(_looks_like_error(text))
            await self.trace(plugin, ACTION_TOOL_RESULT, 101, {'tool_result': text})
        plugin.context.send_message.assert_not_awaited()
        for at in (102, 103, 104):
            await self.trace(plugin, ACTION_TOOL_RESULT, at, {'tool_result': 'error: private detail'})
        plugin.context.send_message.assert_awaited_once()
        text = plugin.context.send_message.await_args.args[1].get_plain_text()
        self.assertIn('任务尚未结束', text)
        self.assertNotIn('private detail', text)

    def test_reviewed_search_and_render_categories_are_named(self):
        self.assertEqual(_category_of('deepseek_web_search'), 'network')
        self.assertEqual(_category_of('plot_function'), 'render')
