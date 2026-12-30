"""Read a card and convert its exported HTML into deterministic Markdown.

This module deliberately uses only the standard library so that it can run in
the dedicated, isolated Python environment without changing the pinned wheels.
"""
from __future__ import annotations

import hashlib
import html
import json
import os
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

MAX_REFERENCE_CHARS = 8192
MAX_CARD_OUTPUT_BYTES = 2 * 1024 * 1024
MAX_MARKDOWN_BYTES = 1 << 20
CARD_BASE_URL = 'https://cards.example.com'
CARD_CLI = 'card-cli'
URL_TOKEN = re.compile(r'https?://[^\s<>"\']+')
URL_TRAILING = '.,;:!?，。；：！？、）)]】'
STREAM_ID = re.compile(r'/stream/(\d+)(?:[/?#]|$)')
HEADINGS = {'h1': 2, 'h2': 2, 'h3': 3, 'h4': 4, 'h5': 5, 'h6': 6}
BLOCKS = {'div', 'p'}


def _base() -> str:
    """Return the configured card base URL without a trailing slash."""
    return os.environ.get('BUGGRAPH_CARD_BASE_URL', CARD_BASE_URL).rstrip('/')


def _base_parts():
    base = _base()
    parts = urlsplit(base)
    if (parts.scheme != 'https' or not parts.hostname or parts.username is not None
            or parts.port is not None):
        raise ValueError('BUGGRAPH_CARD_BASE_URL 必须是不含凭证的 HTTPS 基址')
    return parts


def _card_path():
    prefix = _base_parts().path.rstrip('/')
    return re.compile(
        rf'^{re.escape(prefix)}/issues/'
        r'([A-Za-z0-9][A-Za-z0-9_-]{0,63})-([1-9][0-9]{0,9})/?$')


def card_url(space: str, sequence: str | int) -> str:
    """Return the canonical card URL without query parameters."""
    _base_parts()
    return f'{_base()}/issues/{space}-{sequence}'


def markdown_filename(space: str, sequence: str | int) -> str:
    """Return the stable Markdown filename used for a card."""
    return f'{space}-{sequence}.md'


def parse_reference(text: str) -> tuple[str, str, str]:
    """Extract one card reference from a "title + link" string.

    Args:
        text: User supplied text containing one card URL.

    Returns:
        A tuple of ``(space, sequence, canonical_url)``.
    """
    if not isinstance(text, str) or not text.strip():
        raise ValueError('卡片输入不能为空，格式为：标题 + 卡片链接')
    if len(text) > MAX_REFERENCE_CHARS or '\x00' in text or any(
            ord(ch) < 32 and ch not in '\t\n\r' for ch in text):
        raise ValueError('卡片输入过长或包含非法控制字符')
    base = _base_parts()
    cards = {}
    found_card_url = False
    for match in URL_TOKEN.finditer(text):
        raw = match.group(0).rstrip(URL_TRAILING)
        try:
            parts = urlsplit(raw)
        except ValueError:
            continue
        if parts.hostname != base.hostname:
            continue
        found_card_url = True
        if parts.scheme != 'https' or parts.username is not None or parts.port is not None:
            raise ValueError('卡片链接必须是不含凭证的 HTTPS 单卡链接')
        path = _card_path().fullmatch(parts.path)
        if not path:
            raise ValueError('卡片链接格式无效，需形如 '
                             f'{_base()}/issues/{{space}}-{{sequence}}')
        space, sequence = path.groups()
        cards[(space, sequence)] = card_url(space, sequence)
    if not cards and not found_card_url:
        raise ValueError('需要包含卡片链接，格式为：标题 + '
                         f'{_base()}/issues/{{space}}-{{sequence}}')
    if len(cards) != 1:
        raise ValueError('每次 --card 只能提供一张卡片；多张卡片请重复传入 --card')
    (space, sequence), url = next(iter(cards.items()))
    return space, sequence, url


def _executable() -> str:
    configured = os.environ.get('BUGGRAPH_CARD_CLI', CARD_CLI)
    candidate = shutil.which(configured) or configured
    if not candidate or not Path(candidate).is_file() or not os.access(candidate, os.X_OK):
        raise ValueError('未找到可执行的卡片 CLI（card-cli），请安装并登录或通过 BUGGRAPH_CARD_CLI 指定路径')
    return candidate


def fetch_card(space: str, sequence: str | int, *, runner=subprocess.run) -> dict:
    """Read exactly one card through the local card CLI.

    Args:
        space: Exact card space prefix code.
        sequence: Exact card sequence number.
        runner: Subprocess runner (injectable for tests).

    Returns:
        The validated card mapping returned by the CLI.
    """
    command = [_executable(), 'card', 'get', '--space', str(space),
               '--sequence', str(sequence), '--brief']
    try:
        result = runner(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL, shell=False, timeout=45, text=True,
                        encoding='utf-8')
    except subprocess.TimeoutExpired:
        raise ValueError('读取卡片超时（45 秒），请稍后重试') from None
    except (FileNotFoundError, PermissionError):
        raise ValueError('卡片 CLI 不可用，请检查安装与执行权限') from None
    except UnicodeError:
        raise ValueError('卡片返回文本编码无效') from None
    if result.returncode:
        raise ValueError('卡片读取失败，请检查卡片 CLI 登录状态或卡片访问权限')
    if len(result.stdout.encode('utf-8')) > MAX_CARD_OUTPUT_BYTES:
        raise ValueError('卡片返回内容超过 2 MiB，无法处理')
    try:
        payload = json.loads(result.stdout)
    except (ValueError, RecursionError):
        raise ValueError('卡片未返回有效 JSON') from None
    if (not isinstance(payload, dict) or payload.get('code') != 200
            or not isinstance(payload.get('cards'), list) or len(payload['cards']) != 1
            or not isinstance(payload['cards'][0], dict)):
        raise ValueError('卡片未返回有效卡片')
    card = payload['cards'][0]
    if str(card.get('space')) != str(space) or str(card.get('sequence')) != str(sequence):
        raise ValueError('卡片返回的卡片与输入链接不一致')
    return card


def _oneline(value: object) -> str:
    """Collapse all whitespace to single spaces."""
    return re.sub(r'\s+', ' ', str(value or '').replace('\xa0', ' ')).strip()


def _cell(value: str) -> str:
    """Normalize and escape one Markdown table cell."""
    return re.sub(r'\s+', ' ', value.replace('\xa0', ' ')).strip().replace('|', '\\|')


def _expand(rows: list[list[tuple[int, int, str]]]) -> list[list[str]]:
    """Expand rowspan/colspan into a rectangular grid of cell strings."""
    if not rows:
        return []
    width = max((sum(cs for _, cs, _ in row) for row in rows), default=0)
    if not width:
        return []
    grid: list[list[str | None]] = [[None] * width for _ in rows]
    for ri, row in enumerate(rows):
        ci = 0
        for rs, cs, value in row:
            while ci < width and grid[ri][ci] is not None:
                ci += 1
            for offset in range(max(1, rs)):
                if ri + offset >= len(grid):
                    break
                for k in range(max(1, cs)):
                    column = ci + k
                    if column >= width:
                        continue
                    grid[ri + offset][column] = value if k == 0 else ''
            ci += max(1, cs)
    return [['' if cell is None else cell for cell in row] for row in grid]


class _MarkdownParser(HTMLParser):
    """Convert exported card detail HTML into text blocks and image metadata."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[str] = []
        self.images: list[dict] = []
        self._inline: list[str] = []
        self._heading = 0
        self._skip = 0
        self._table: dict | None = None
        self._lists = 0

    def _flush(self) -> None:
        raw = ''.join(self._inline)
        self._inline.clear()
        if not raw.strip() or self._skip:
            self._heading = 0
            return
        lines = []
        for line in raw.split('\n'):
            line = re.sub(r'[ \t\r\f\v]+', ' ', line.replace('\xa0', ' ')).strip()
            if line:
                lines.append(line)
        if not lines:
            self._heading = 0
            return
        block = '\n'.join(lines)
        if self._heading:
            block = '#' * self._heading + ' ' + block
            self._heading = 0
        self.blocks.append(block)

    def _start_cell(self, attrs: dict) -> None:
        try:
            rs = max(1, int(attrs.get('rowspan') or 1))
            cs = max(1, int(attrs.get('colspan') or 1))
        except (TypeError, ValueError):
            rs = cs = 1
        self._table['cell'] = dict(rs=rs, cs=cs, text=[])

    def _end_cell(self) -> None:
        table = self._table
        if not table or table.get('cell') is None:
            return
        cell = table.pop('cell')
        if table.get('row') is None:
            table['row'] = []
        text = re.sub(r'\s+', ' ', ''.join(cell['text']).replace('\xa0', ' ')).strip()
        table['row'].append((cell['rs'], cell['cs'], text))

    def _end_row(self) -> None:
        table = self._table
        if not table:
            return
        self._end_cell()
        if table.get('row') is not None:
            table['rows'].append(table.pop('row'))
            table['row'] = None

    def _finish_table(self) -> None:
        table = self._table
        if not table:
            return
        self._end_row()
        grid = [row for row in _expand(table['rows']) if any(cell.strip() for cell in row)]
        if grid:
            width = max(len(row) for row in grid)
            rows = [row + [''] * (width - len(row)) for row in grid]
            lines = ['| ' + ' | '.join(_cell(cell) for cell in rows[0]) + ' |',
                     '| ' + ' | '.join('---' for _ in range(width)) + ' |']
            for row in rows[1:]:
                lines.append('| ' + ' | '.join(_cell(cell) for cell in row) + ' |')
            self.blocks.append('\n'.join(lines))
        self._table = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attributes = {key: value for key, value in attrs}
        if tag in ('script', 'style'):
            self._skip += 1
            return
        if self._skip:
            return
        if tag == 'img':
            src = (attributes.get('src') or '').strip()
            try:
                parts = urlsplit(src)
            except ValueError:
                return
            if parts.scheme in ('http', 'https') and parts.netloc:
                found = STREAM_ID.search(parts.path)
                self.images.append(dict(index=len(self.images) + 1, url=src,
                                        alt=_oneline(attributes.get('alt')),
                                        file_id=found.group(1) if found else ''))
            return
        if self._table is not None:
            if tag == 'table':
                self._table['depth'] += 1
            elif tag == 'tr' and self._table['depth'] == 1:
                self._end_row()
                self._table['row'] = []
            elif tag in ('td', 'th') and self._table['depth'] == 1:
                self._end_cell()
                self._start_cell(attributes)
            elif tag == 'br' and self._table.get('cell') is not None:
                self._table['cell']['text'].append(' ')
            elif tag == 'img':
                return
            elif tag in ('div', 'p') and self._table.get('cell') is not None:
                self._table['cell']['text'].append(' ')
            return
        if tag == 'table':
            self._flush()
            self._table = dict(rows=[], row=None, cell=None, depth=1)
            return
        if tag in HEADINGS:
            self._flush()
            self._heading = HEADINGS[tag]
            return
        if tag in BLOCKS:
            self._flush()
            return
        if tag == 'li':
            self._flush()
            self._inline.append('- ')
            return
        if tag == 'br':
            self._inline.append('\n')
            return

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag.lower() not in ('img', 'br'):
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in ('script', 'style'):
            self._skip = max(0, self._skip - 1)
            return
        if self._skip:
            return
        if self._table is not None:
            if tag == 'table':
                self._table['depth'] -= 1
                if self._table['depth'] == 0:
                    self._finish_table()
            elif tag in ('td', 'th') and self._table['depth'] == 1:
                self._end_cell()
            elif tag == 'tr' and self._table['depth'] == 1:
                self._end_row()
            return
        if tag in HEADINGS:
            self._flush()
            return
        if tag in BLOCKS or tag == 'li':
            self._flush()
            return

    def handle_data(self, data: str) -> None:
        if self._skip or not data:
            return
        if self._table is not None:
            if self._table['depth'] != 1:
                return
            cell = self._table.get('cell')
            if cell is not None:
                cell['text'].append(data)
            return
        self._inline.append(data)

    def finish(self) -> tuple[str, list[dict]]:
        """Flush remaining content and return Markdown body plus images."""
        if self._table is not None:
            self._finish_table()
        self._flush()
        body = '\n\n'.join(block for block in self.blocks if block.strip())
        return body, self.images


def html_to_markdown(detail_html: str) -> tuple[str, list[dict]]:
    """Convert exported card detail HTML into Markdown text and image metadata.

    Args:
        detail_html: The escaped HTML string stored in the card's ``detail`` field.

    Returns:
        ``(markdown_body, images)`` where images are ordered dicts with
        ``index``, ``url``, ``alt`` and ``file_id``.
    """
    if detail_html is None:
        return '', []
    if not isinstance(detail_html, str):
        raise ValueError('卡片正文不是文本')
    raw = html.unescape(detail_html)
    parser = _MarkdownParser()
    parser.feed(raw)
    parser.close()
    return parser.finish()


def to_markdown(card: dict) -> tuple[str, dict]:
    """Build deterministic Markdown for one card and return card metadata.

    Args:
        card: Validated card mapping returned by :func:`fetch_card`.

    Returns:
        ``(markdown_text, metadata)``; metadata excludes the fetch timestamp so
        the Markdown stays byte-for-byte deterministic for the same card.
    """
    if not isinstance(card, dict):
        raise ValueError('卡片格式无效')
    space = card.get('space')
    sequence = card.get('sequence')
    if not isinstance(space, str) or not space or not str(sequence or '').isdigit():
        raise ValueError('卡片缺少有效的空间或编号')
    sequence_text = str(sequence)
    title = _oneline(card.get('title')) or f'{space}-{sequence_text}'
    kind = card.get('type')
    kind_name = _oneline(kind.get('name') if isinstance(kind, dict) else kind)
    status = _oneline(card.get('status'))
    updated = _oneline(card.get('updatedAt'))
    properties = []
    for item in card.get('properties') or ():
        if not isinstance(item, dict):
            continue
        name = _oneline(item.get('name'))
        value = _oneline(item.get('value'))
        if name and value:
            properties.append((name, value))
    priority = next((value for name, value in properties if name == '优先级'), '')
    people = [_oneline(person.get('name')) for person in (card.get('owners') or ())
              if isinstance(person, dict) and _oneline(person.get('name'))]
    body, images = html_to_markdown(card.get('detail'))
    if not body.strip():
        raise ValueError('卡片正文为空，无法抽取需求；请检查卡片是否有正文，或换用包含正文的卡片')

    url = card_url(space, sequence_text)
    lines = [f'# {title}', '']
    lines.append(f'- 卡片：{space}-{sequence_text}')
    if kind_name:
        lines.append(f'- 类型：{kind_name}')
    if status:
        lines.append(f'- 状态：{status}')
    if priority:
        lines.append(f'- 优先级：{priority}')
    lines.append(f'- 链接：{url}')
    if updated:
        lines.append(f'- 最后更新：{updated}')
    if people:
        lines.append(f'- 负责人：{"、".join(people)}')
    if properties:
        lines += ['', '## 卡片属性', '', '| 属性 | 值 |', '| --- | --- |']
        lines += [f'| {_cell(name)} | {_cell(value)} |' for name, value in properties]
    lines += ['', body]
    if images:
        lines += ['', '## 图片', '']
        lines += [f'- 图片{image["index"]}：{image["url"]}' for image in images]
    text = '\n'.join(lines).strip() + '\n'
    payload = text.encode('utf-8')
    if len(payload) > MAX_MARKDOWN_BYTES:
        raise ValueError('转换后的卡片 Markdown 超过 1 MiB，请拆分卡片或精简内容')
    meta = {
        'space': space,
        'sequence': int(sequence_text),
        'url': url,
        'title': title,
        'type': kind_name,
        'status': status,
        'priority': priority,
        'updated_at': updated,
        'markdown_name': markdown_filename(space, sequence_text),
        'markdown_sha256': hashlib.sha256(payload).hexdigest(),
        'images': images,
    }
    return text, meta
