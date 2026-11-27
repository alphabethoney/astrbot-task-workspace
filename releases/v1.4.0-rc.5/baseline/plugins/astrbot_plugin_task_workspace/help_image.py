"""Local, single-image help cards with a content-addressed disk cache."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time

from PIL import Image, ImageDraw, ImageFont


STYLE_VERSION = 1
WIDTH = 1200
MAX_FILES = 128
MAX_BYTES = 64 * 1024 * 1024
MAX_AGE = 14 * 86400


class HelpImageRenderer:
    def __init__(self, cache_dir: Path):
        self.cache_dir = Path(cache_dir)
        self._lock = asyncio.Lock()

    async def render(self, text: str, scope: str = 'help') -> Path:
        # One render at a time also coalesces concurrent misses for the same card.
        async with self._lock:
            return await asyncio.to_thread(self._render_cached, text, scope)

    async def result(self, text: str, scope: str = 'help'):
        from astrbot.api.event import MessageEventResult
        path = await self.render(text, scope)
        return MessageEventResult().file_image(str(path)).use_t2i(False)

    @staticmethod
    def _font_paths():
        for regular, bold in (
            ('/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc',
             '/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc'),
            ('/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf',
             '/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf'),
        ):
            if Path(regular).is_file() and Path(bold).is_file():
                return Path(regular), Path(bold)
        raise RuntimeError('本地中文字体不可用')

    def _render_cached(self, text, scope):
        regular, bold = self._font_paths()
        font_signature = [(str(p), p.stat().st_size, p.stat().st_mtime_ns)
                          for p in (regular, bold)]
        signature = json.dumps([STYLE_VERSION, WIDTH, font_signature, scope, text],
                               ensure_ascii=False, separators=(',', ':'))
        key = hashlib.sha256(signature.encode()).hexdigest()
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        target = self.cache_dir / (key + '.png')
        try:
            with Image.open(target) as cached:
                cached.verify()
            target.touch()
            self._prune(target)
            return target
        except (OSError, SyntaxError, ValueError):
            target.unlink(missing_ok=True)
        picture = self._draw(text, scope, regular, bold)
        fd, temporary = tempfile.mkstemp(prefix='.help-', suffix='.tmp', dir=self.cache_dir)
        try:
            with os.fdopen(fd, 'wb') as stream:
                picture.save(stream, format='PNG', optimize=True)
            os.replace(temporary, target)
        finally:
            Path(temporary).unlink(missing_ok=True)
            picture.close()
        self._prune(target)
        return target

    def _prune(self, current):
        now = time.time()
        files = []
        for path in self.cache_dir.glob('*.png'):
            if path == current:
                continue
            try:
                stat = path.stat()
                if now - stat.st_mtime > MAX_AGE:
                    path.unlink(missing_ok=True)
                else:
                    files.append((stat.st_mtime, stat.st_size, path))
            except FileNotFoundError:
                continue
        remaining = MAX_BYTES - current.stat().st_size
        for index, (_, size, path) in enumerate(sorted(files, reverse=True)):
            if index >= MAX_FILES - 1 or size > remaining:
                path.unlink(missing_ok=True)
            else:
                remaining -= size

    @staticmethod
    def _wrap(text, font, width):
        """Wrap every character without truncation, including long commands."""
        if not text:
            return ['']
        lines = []
        while text:
            low, high = 1, len(text)
            while low < high:
                middle = (low + high + 1) // 2
                if font.getlength(text[:middle]) <= width:
                    low = middle
                else:
                    high = middle - 1
            cut = low
            if cut < len(text):
                space = text.rfind(' ', 0, cut)
                if space >= cut // 2:
                    cut = space + 1
            lines.append(text[:cut])
            text = text[cut:]
        return lines

    def _draw(self, text, scope, regular, bold):
        title_font = ImageFont.truetype(str(bold), 40)
        command_font = ImageFont.truetype(str(bold), 26)
        body_font = ImageFont.truetype(str(regular), 25)
        label_font = ImageFont.truetype(str(bold), 21)
        lines = text.splitlines() or ['帮助']
        title = self._wrap(lines[0], title_font, WIDTH - 152)
        # Layout first, then allocate the exact canvas height. No pages or crop.
        y = 106 + len(title) * 60 + 38
        body_top = y
        rows = []
        for line in lines[1:]:
            if not line.strip():
                y += 16
                continue
            is_command = line.lstrip().startswith('/')
            parts = line.split('：', 1) if is_command else [line]
            row_top = y
            for index, part in enumerate(parts):
                font = command_font if is_command and index == 0 else body_font
                color = '#126b64' if is_command and index == 0 else '#475569'
                for wrapped in self._wrap(part, font, WIDTH - 168):
                    rows.append((y, wrapped, font, color))
                    y += 43
            y = max(y, row_top + 43) + 22
        height = y + 124
        picture = Image.new('RGB', (WIDTH, height), '#edf3f4')
        draw = ImageDraw.Draw(picture)
        draw.rounded_rectangle((40, 36, WIDTH - 40, height - 36), radius=28, fill='white')
        draw.rounded_rectangle((76, 74, 84, 100), radius=4, fill='#1d8278')
        is_access = scope.startswith('access:')
        label = '权限' if is_access else {'task': '/task help', 'chat': '/chat help', 'session': '/session help'}.get(scope, '/help')
        draw.text((100, 68), 'ASTRBOT  /  ' + label, font=label_font, fill='#64748b')
        for index, line in enumerate(title):
            draw.text((76, 114 + index * 60), line, font=title_font, fill='#172b3a')
        draw.line((76, body_top - 18, WIDTH - 76, body_top - 18), fill='#dfe9e8', width=2)
        for row_y, line, font, color in rows:
            draw.text((84, row_y), line, font=font, fill=color)
        draw.line((76, height - 103, WIDTH - 76, height - 103), fill='#e7eded', width=2)
        footer = '权限按当前入口计算' if is_access else '查看具体用法：' + label + ' <功能>'
        draw.text((84, height - 86), footer, font=body_font, fill='#64748b')
        return picture
