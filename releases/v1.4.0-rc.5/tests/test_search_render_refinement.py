"""Search readiness, bounded long articles and permission-only cached cards."""
import importlib
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from astrbot.core.cid_runtime import publish_capability
from astrbot_plugin_task_workspace.capabilities import validate_arguments
from astrbot_plugin_task_workspace.help_image import HelpImageRenderer
from astrbot_plugin_task_workspace.profiles import PolicyError
import test_access_entries as fixtures
from test_windows import sandbox_loop

ROOT = Path(__file__).resolve().parents[1]


def math_module():
    package = ModuleType('cid_long_article_math')
    package.__path__ = [str(ROOT / 'plugins/astrbot_plugin_math_render'),
                        str(ROOT.parents[1] / 'data/plugins/astrbot_plugin_math_render')]
    sys.modules[package.__name__] = package
    return importlib.import_module(package.__name__ + '.rendering')


class PermissionSearchTests(unittest.IsolatedAsyncioTestCase):
    loop_factory = staticmethod(sandbox_loop)
    asyncSetUp = fixtures.AccessEntryTests.asyncSetUp
    asyncTearDown = fixtures.AccessEntryTests.asyncTearDown
    admitted = fixtures.AccessEntryTests.admitted
    identity = fixtures.AccessEntryTests.identity

    async def test_permission_display_has_no_parameters_or_entry_details(self):
        event = self.admitted(group='fixture-group')
        self.runtime.settings['auxiliary_tools'] = {'group_consult': ['deepseek_web_search', 'render_math_solution_card']}
        text = await self.runtime.access.command(event, 'me', '')
        self.assertIn('群成员', text)
        self.assertIn('联网搜索', text)
        self.assertIn('长文', text)
        for forbidden in ('fixture-group', 'admin', 'standby', 'cid', 'revision', 'allowed_sessions', '{', '/task'):
            self.assertNotIn(forbidden, text)
        self.assertNotIn('工作区执行', text)
        self.assertEqual(await self.runtime.repo.list(), [])

    async def test_access_card_rechecks_policy_and_invalidates_cached_content(self):
        from astrbot_plugin_task_workspace.main import TaskWorkspace
        plugin = object.__new__(TaskWorkspace)
        plugin.cid_runtime = self.runtime
        event = self.admitted(group='fixture-group')
        event.plain_result = lambda text: text
        renderer = self.runtime.management.help_images
        with patch.object(renderer, '_draw', wraps=renderer._draw) as draw:
            first = [r async for r in plugin.access(event, 'me', rest='')]
            again = [r async for r in plugin.access(event, 'me', rest='')]
            self.assertEqual(draw.call_count, 1)
            self.runtime.access.settings['admissions'] = []
            revoked = [r async for r in plugin.access(event, 'me', rest='')]
            self.assertEqual(draw.call_count, 2)
        self.assertEqual(first[0].chain[0].type.value, 'Image')
        self.assertEqual(str(first[0].chain[0].file), str(again[0].chain[0].file))
        self.assertNotEqual(str(first[0].chain[0].file), str(revoked[0].chain[0].file))
        self.assertFalse(first[0].use_t2i_)

    async def test_access_card_member_cache_is_isolated_and_footer_has_no_args(self):
        renderer = self.runtime.management.help_images
        text = '本人权限\n身份：群成员\n允许：咨询'
        first = self.identity(self.admitted(user='member-a', group='group-a'))
        second = self.identity(self.admitted(user='member-b', group='group-a'))
        paths = [await renderer.render(text, 'access:' + i.key) for i in (first, second)]
        self.assertNotEqual(*paths)
        from PIL import ImageDraw
        labels = []
        original = ImageDraw.ImageDraw.text
        def record(draw, xy, value, *a, **kw):
            labels.append(value)
            return original(draw, xy, value, *a, **kw)
        with patch.object(ImageDraw.ImageDraw, 'text', record):
            await renderer.render(text + '\n允许：联网搜索', 'access:' + first.key)
        self.assertIn('权限按当前入口计算', labels)
        self.assertFalse(any('/help' in x or '<功能>' in x for x in labels))

    async def test_access_image_failure_exposes_no_payload(self):
        from astrbot_plugin_task_workspace.main import TaskWorkspace
        plugin = object.__new__(TaskWorkspace)
        plugin.cid_runtime = self.runtime
        event = self.admitted()
        event.plain_result = lambda text: text
        with patch.object(self.runtime.management, 'help_result', AsyncMock(side_effect=ValueError('MARKER token=fixture'))):
            result = [r async for r in plugin.access(event, 'me', rest='')]
        self.assertEqual(result, ['权限图片生成失败，请稍后重试。'])

    async def test_flash_search_is_unready_even_with_valid_credential(self):
        class Search:
            config = {'api_key': 'fixture-only', 'model': 'deepseek-v4-flash'}
        search = Search()
        publish_capability(self.context, 'astrbot_plugin_deepseek_search', search, version='1.1.0+cid1')
        self.assertFalse(self.runtime.capabilities.readiness('deepseek_web_search')[0])
        search.config['model'] = 'deepseek-v4-pro'
        self.assertTrue(self.runtime.capabilities.readiness('deepseek_web_search')[0])
        search.config['api_key'] = ''
        self.assertFalse(self.runtime.capabilities.readiness('deepseek_web_search')[0])

