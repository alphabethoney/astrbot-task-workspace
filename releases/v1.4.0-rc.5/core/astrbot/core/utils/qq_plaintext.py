"""QQ display policy. Convert formatting on copied outgoing components only."""
from __future__ import annotations

import ast
import copy
from functools import lru_cache
import json


QQ_TEXT_INSTRUCTION = (
    'QQ 文字输出规则：面向用户的文字直接使用纯文本，不使用 Markdown 标题、'
    '粗体、斜体、删除线、代码围栏、链接标签或表格。用自然段、普通序号和换行组织内容；'
    '链接直接写完整网址。代码、命令、JSON 和文件路径保留原内容及缩进。'
    '此规则只限制 QQ 文字排版，不改变工具参数、结构化输出、图片或文件内容。'
)


@lru_cache(maxsize=1)
def _parser():
    from markdown_it import MarkdownIt
    return MarkdownIt('commonmark', {'html': False}).enable(['table', 'strikethrough'])


def _literal_payload(text):
    # Never rewrite a complete JSON value or executable Python source as prose.
    try:
        json.loads(text)
        return True
    except (ValueError, RecursionError):
        pass
    try:
        tree = ast.parse(text)
        return any(not isinstance(node, ast.Expr) or isinstance(node.value, ast.Call)
                   for node in tree.body)
    except (SyntaxError, ValueError, RecursionError):
        return False


def _inline(tokens):
    output = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.type == 'link_open':
            depth, end = 1, index + 1
            while end < len(tokens):
                depth += (tokens[end].type == 'link_open') - (tokens[end].type == 'link_close')
                if not depth:
                    break
                end += 1
            label = _inline(tokens[index + 1:end])
            url = token.attrGet('href') or ''
            output.append(label if not url or label == url else f'{label}（{url}）')
            index = end
        elif token.type == 'image':
            label = _inline(token.children or []) or token.content or '图片'
            url = token.attrGet('src') or ''
            output.append(f'{label}（{url}）' if url else label)
        elif token.type in ('softbreak', 'hardbreak'):
            output.append('\n')
        elif token.type in ('text', 'code_inline', 'html_inline'):
            output.append(token.content)
        index += 1
    return ''.join(output)


def qq_plain_text(text: str) -> str:
    if not text or _literal_payload(text):
        return text
    tokens = _parser().parse(text)
    formatting = {'heading_open', 'bullet_list_open', 'ordered_list_open',
                  'blockquote_open', 'fence', 'hr', 'table_open'}
    inline_formatting = {'strong_open', 'em_open', 's_open', 'code_inline', 'link_open', 'image'}
    if not any(t.type in formatting or
               (t.type == 'inline' and any(c.type in inline_formatting for c in t.children or []))
               for t in tokens):
        return text

    lines, lists, items = [], [], []
    quotes = 0
    table = None
    row = None
    headers = None

    def blank():
        if lines and lines[-1] != '':
            lines.append('')

    def emit(content):
        prefix = '引用：' * quotes
        if items:
            item = items[-1]
            prefix += '  ' * (len(lists) - 1)
            if item['pending']:
                prefix += item['label']
                item['pending'] = False
            else:
                prefix += '  '
        parts = content.split('\n')
        lines.append(prefix + parts[0])
        lines.extend(('引用：' * quotes + '  ' * len(lists) + part) if part else ''
                     for part in parts[1:])

    for token in tokens:
        kind = token.type
        if kind in ('bullet_list_open', 'ordered_list_open'):
            lists.append({'ordered': kind == 'ordered_list_open',
                          'next': int(token.attrGet('start') or 1)})
        elif kind in ('bullet_list_close', 'ordered_list_close'):
            lists.pop()
            if not lists:
                blank()
        elif kind == 'list_item_open':
            current = lists[-1]
            label = f"{current['next']}）" if current['ordered'] else '• '
            current['next'] += 1
            items.append({'pending': True, 'label': label})
        elif kind == 'list_item_close':
            items.pop()
        elif kind == 'blockquote_open':
            quotes += 1
        elif kind == 'blockquote_close':
            quotes -= 1
            blank()
        elif kind == 'table_open':
            table, headers = [], None
        elif kind == 'tr_open':
            row = []
        elif kind == 'tr_close':
            if headers is None:
                headers = row
                emit('；'.join(headers))
            else:
                emit('；'.join(f'{name}：{value}' for name, value in zip(headers, row)))
            table.append(row)
            row = None
        elif kind == 'table_close':
            table = None
            blank()
        elif kind == 'inline':
            content = _inline(token.children or [])
            if table is not None:
                row.append(content)
            else:
                emit(content)
        elif kind in ('fence', 'code_block'):
            # Remove the fence/language label, preserve code and inner blank lines.
            emit(token.content.removesuffix('\n'))
            blank()
        elif kind in ('heading_close', 'hr') or (kind == 'paragraph_close' and not items):
            blank()
    return '\n'.join(lines).strip('\n')


def qq_plain_chain(chain):
    """Keep caller-owned/history components untouched, including nested forwards."""
    from astrbot.core.message.components import Node, Nodes, Plain

    def components(source):
        result = []
        pending = []

        def flush():
            if pending:
                # Components use pydantic.v1: copy.copy shares their __dict__.
                plain = pending[0].copy(update={
                    'text': qq_plain_text(''.join(part.text for part in pending))})
                result.append(plain)
                pending.clear()

        for segment in source:
            if isinstance(segment, Plain):
                pending.append(segment)
                continue
            flush()
            if isinstance(segment, Node):
                segment = segment.copy(update={'content': components(segment.content)})
            elif isinstance(segment, Nodes):
                segment = segment.copy(update={'nodes': components(segment.nodes)})
            result.append(segment)
        flush()
        return result

    result = copy.copy(chain)
    result.chain = components(chain.chain)
    result.use_markdown_ = False
    return result
