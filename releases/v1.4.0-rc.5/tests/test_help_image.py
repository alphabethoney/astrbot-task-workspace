import asyncio
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image, ImageFont

from astrbot_plugin_task_workspace.help_image import HelpImageRenderer, WIDTH
from astrbot_plugin_task_workspace.help_guidance import help_text
from test_windows import sandbox_loop


class HelpImageTests(unittest.IsolatedAsyncioTestCase):
    loop_factory = staticmethod(sandbox_loop)

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.renderer = HelpImageRenderer(Path(self.tmp.name))

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_task_help_single_png_and_long_help_grows_without_pagination(self):
        short = await self.renderer.result(help_text('task'), 'task')
        self.assertEqual(len(short.chain), 1)
        self.assertEqual(short.chain[0].type.value, 'Image')
        self.assertFalse(short.use_t2i_)
        path = next(Path(self.tmp.name).glob('*.png'))
        with Image.open(path) as picture:
            self.assertEqual(picture.width, WIDTH)
            short_height = picture.height
            picture.verify()
        long = await self.renderer.render('完整帮助\n' + '\n'.join(['/task run <需求>：完整保留说明'] * 100))
        with Image.open(long) as picture:
            self.assertGreater(picture.height, short_height)
        font = ImageFont.truetype(str(self.renderer._font_paths()[0]), 25)
        original = '中文与 /task run --executor codex ' * 20
        lines = self.renderer._wrap(original, font, 400)
        self.assertEqual(''.join(lines), original)
        self.assertTrue(all(font.getlength(line) <= 400 for line in lines))

    async def test_disk_cache_coalesces_concurrent_requests_and_survives_restart(self):
        with patch.object(self.renderer, '_draw', wraps=self.renderer._draw) as draw:
            paths = await asyncio.gather(*[self.renderer.render(help_text('task'), 'task') for _ in range(5)])
        self.assertEqual(len(set(paths)), 1)
        draw.assert_called_once()
        restarted = HelpImageRenderer(Path(self.tmp.name))
        with patch.object(restarted, '_draw', side_effect=AssertionError('cache missed')):
            self.assertEqual(await restarted.render(help_text('task'), 'task'), paths[0])

    async def test_content_scope_and_style_changes_invalidate_cache(self):
        first = await self.renderer.render(help_text('task'), 'task')
        changed = await self.renderer.render(help_text('task') + '\n新增说明', 'task')
        scope = await self.renderer.render(help_text('task'), 'help')
        with patch('astrbot_plugin_task_workspace.help_image.STYLE_VERSION', 999):
            style = await self.renderer.render(help_text('task'), 'task')
        self.assertEqual(len({first, changed, scope, style}), 4)

    async def test_corrupt_cache_is_rebuilt_and_stale_files_are_pruned(self):
        path = await self.renderer.render(help_text('task'), 'task')
        path.write_bytes(b'broken png')
        with patch.object(self.renderer, '_draw', wraps=self.renderer._draw) as draw:
            await self.renderer.render(help_text('task'), 'task')
        draw.assert_called_once()
        stale = Path(self.tmp.name) / 'old.png'
        stale.write_bytes(path.read_bytes())
        os.utime(stale, (1, 1))
        await self.renderer.render(help_text('task'), 'task')
        self.assertFalse(stale.exists())
        with patch('astrbot_plugin_task_workspace.help_image.MAX_FILES', 2):
            for index in range(3):
                await self.renderer.render(f'帮助\n/task info：说明 {index}')
        self.assertEqual(len(list(Path(self.tmp.name).glob('*.png'))), 2)

    async def test_help_entrypoints_return_one_image_and_actions_keep_text(self):
        from astrbot_plugin_task_workspace.main import TaskWorkspace
        from astrbot.api.event import MessageEventResult
        plugin = object.__new__(TaskWorkspace)
        renderer = self.renderer
        management = NS(command=AsyncMock(return_value=help_text('session')),
                        help_result=renderer.result)
        access = NS(identity_type=NS(event=lambda event: None), role=AsyncMock(return_value=('super_admin','super_admin')))
        plugin.cid_runtime = NS(management=management, access=access)
        plugin._dispatch = AsyncMock(return_value=help_text('task'))
        event = NS(plain_result=lambda text: MessageEventResult().message(text), is_private_chat=lambda: True)
        for handler, sub, rest in ((plugin.task, 'help', ''), (plugin.task, 'help', 'run'),
                                   (plugin.session, '', ''), (plugin.chat, 'help', 'delete')):
            results = [r async for r in handler(event, sub, rest=rest)]
            self.assertEqual(len(results), 1)
            self.assertEqual(len(results[0].chain), 1)
            self.assertEqual(results[0].chain[0].type.value, 'Image')
            self.assertFalse(results[0].use_t2i_)
        plugin._dispatch.return_value = '执行状态：succeeded'
        result = [r async for r in plugin.task(event, 'status', rest='local_test')]
        self.assertEqual(result[0].get_plain_text(), '执行状态：succeeded')

    async def test_render_failure_returns_brief_error_not_uncached_help(self):
        from astrbot_plugin_task_workspace.main import TaskWorkspace
        plugin = object.__new__(TaskWorkspace)
        access = NS(identity_type=NS(event=lambda event: None), role=AsyncMock(return_value=('super_admin','super_admin')))
        plugin.cid_runtime = NS(management=NS(help_result=AsyncMock(side_effect=OSError('error'))), access=access)
        plugin._dispatch = AsyncMock(return_value=help_text('task'))
        result = [r async for r in plugin.task(NS(is_private_chat=lambda: True), 'help', rest='')]
        self.assertIn('图片生成失败', result[0].get_plain_text())
        self.assertNotIn('/task run', result[0].get_plain_text())
        self.assertFalse(result[0].use_t2i_)
