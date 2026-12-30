"""Tests for card input; run with python -I test_card_source.py -v."""

import contextlib
import hashlib
import html
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
REFERENCE = ('【示例需求】'
             'https://cards.example.com/issues/demo-space-42?source=copy-shortcut')
CARD_URL = 'https://cards.example.com/issues/demo-space-42'
SYNTHETIC_REFERENCE = ('演示需求 '
                       'https://cards.example.com/issues/demo-space-42?source=copy-shortcut')


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


skill = _load('skill', HERE / 'skill.py')
card_source = _load('card_source', HERE / 'card_source.py')


DETAIL_HTML = (
    '<h2>需求背景</h2>'
    '<div>背景一</div><div></div><div>背景二</div>'
    '<h2>需求列表</h2>'
    '<table><tbody>'
    '<tr><td>一级功能</td><td>二级功能</td><td>详细描述</td></tr>'
    '<tr><td rowspan="2">模块管理</td><td>A|B</td><td>描述一<br>续行</td></tr>'
    '<tr><td>二级B</td><td>描述二</td></tr>'
    '<tr><td colspan="2">合计</td><td>结束</td></tr>'
    '</tbody></table>'
    '<h3>需求详情</h3>'
    '<div>1. 产品介绍</div>'
    '<div><img src="https://example.com/rest/v5/attachment/file/stream/123" alt="原型图"></div>'
    '<div><img src="https://example.com/rest/v5/attachment/file/stream/456"></div>'
    '<div><img src="javascript:alert(1)"></div>'
    '<script>alert(1)</script>'
    '<h6>小标题</h6>'
)


def sample_card():
    """Return a minimal card shaped like the card CLI response."""
    return {
        'space': 'demo-space',
        'sequence': 42,
        'title': '演示需求',
        'type': {'name': 'Feature'},
        'status': '进行中',
        'updatedAt': '2025-01-02 03:04:05',
        'properties': [
            {'name': '优先级', 'value': 'P1'},
            {'name': '所属项目', 'value': '测试项目'},
            {'name': '', 'value': '忽略'},
        ],
        'owners': [{'name': '张三'}, {'name': '李四'}],
        'detail': html.escape(DETAIL_HTML),
    }


def fake_module(card=None, calls=None):
    """Build a lightweight card module used by skill integration tests."""
    card = card or sample_card()
    calls = calls if calls is not None else []

    def fetch_card(space, sequence):
        calls.append(('fetch', space, sequence))
        return card

    def to_markdown(value):
        calls.append(('convert', value['space'], value['sequence']))
        text, meta = card_source.to_markdown(value)
        calls.append(('meta', meta['markdown_sha256']))
        return text, meta

    return SimpleNamespace(parse_reference=card_source.parse_reference, fetch_card=fetch_card,
                           to_markdown=to_markdown, markdown_filename=card_source.markdown_filename)


class ReferenceTests(unittest.TestCase):
    """Reference parsing accepts the confirmed title + link input format."""

    def test_title_and_link(self):
        self.assertEqual(card_source.parse_reference(REFERENCE), ('demo-space', '42', CARD_URL))

    def test_bare_link_and_trailing_punctuation(self):
        self.assertEqual(card_source.parse_reference(f'  {CARD_URL}。 '), ('demo-space', '42', CARD_URL))
        self.assertEqual(card_source.parse_reference(f'标题 {CARD_URL}?source=copy-shortcut）'),
                         ('demo-space', '42', CARD_URL))

    def test_repeated_same_link_is_one_card(self):
        self.assertEqual(card_source.parse_reference(f'{CARD_URL} {CARD_URL}?x=1'),
                         ('demo-space', '42', CARD_URL))

    def test_base_url_override(self):
        base = 'https://tracker.example.com/portal'
        url = f'{base}/issues/demo-space-42'
        with patch.dict('os.environ', {'BUGGRAPH_CARD_BASE_URL': base}):
            self.assertEqual(card_source.parse_reference(f'标题 {url}'),
                             ('demo-space', '42', url))
            self.assertEqual(card_source.card_url('demo-space', '42'), url)

    def test_invalid_references(self):
        cases = [
            '',
            'demo-space-42 [Feature] 【示例需求】',
            '标题 https://other.example.com/issues/demo-space-42',
            '标题 http://cards.example.com/issues/demo-space-42',
            '标题 https://cards.example.com/issues/demo-space-0',
            '标题 https://cards.example.com/issues/bad',
            '标题 https://cards.example.com/issues/a-1 '
            'https://cards.example.com/issues/b-2',
            '标题\x00 https://cards.example.com/issues/a-1',
        ]
        for value in cases:
            with self.subTest(value=value), self.assertRaises(ValueError):
                card_source.parse_reference(value)


class FetchTests(unittest.TestCase):
    """Card fetching validates the CLI envelope and card identity."""

    def _run(self, payload, returncode=0):
        captured = {}

        def runner(command, **options):
            captured['command'] = command
            captured['options'] = options
            stdout = payload if isinstance(payload, str) else json.dumps(payload)
            return SimpleNamespace(returncode=returncode, stdout=stdout)

        return runner, captured

    def test_fetch_success(self):
        card = sample_card()
        runner, captured = self._run({'code': 200, 'cards': [card]})
        with patch.object(card_source, '_executable', return_value='/fake/card-cli'):
            result = card_source.fetch_card('demo-space', 42, runner=runner)
        self.assertEqual(result, card)
        self.assertEqual(captured['command'][:3], ['/fake/card-cli', 'card', 'get'])
        self.assertIn('--brief', captured['command'])
        self.assertIn('--sequence', captured['command'])
        self.assertEqual(captured['options']['timeout'], 45)
        self.assertFalse(captured['options']['shell'])

    def test_fetch_rejects_invalid_responses(self):
        card = sample_card()
        payloads = [
            ('', 1),
            ('not json', 0),
            ({'code': 500, 'cards': [card]}, 0),
            ({'code': 200, 'cards': []}, 0),
            ({'code': 200, 'cards': [card, card]}, 0),
            ({'code': 200, 'cards': [dict(card, space='other')]}, 0),
            ({'code': 200, 'cards': [dict(card, sequence=43)]}, 0),
        ]
        for payload, returncode in payloads:
            runner, _ = self._run(payload, returncode)
            with self.subTest(payload=str(payload)[:60]), \
                    patch.object(card_source, '_executable', return_value='/fake/card-cli'), \
                    self.assertRaises(ValueError):
                card_source.fetch_card('demo-space', 42, runner=runner)

    def test_fetch_timeout_and_size_limit(self):
        def timeout(command, **options):
            raise subprocess.TimeoutExpired(command, 45)

        with patch.object(card_source, '_executable', return_value='/fake/card-cli'), \
                self.assertRaises(ValueError):
            card_source.fetch_card('demo-space', 42, runner=timeout)

        runner, _ = self._run({'code': 200, 'cards': [sample_card()]})
        with patch.object(card_source, '_executable', return_value='/fake/card-cli'), \
                patch.object(card_source, 'MAX_CARD_OUTPUT_BYTES', 10), \
                self.assertRaises(ValueError):
            card_source.fetch_card('demo-space', 42, runner=runner)

    def test_missing_executable(self):
        with TemporaryDirectory() as tmp, \
                patch.dict('os.environ', {'HOME': tmp, 'BUGGRAPH_CARD_CLI': 'missing-card-cli'}), \
                patch.object(card_source.shutil, 'which', return_value=None), \
                self.assertRaises(ValueError):
            card_source.fetch_card('demo-space', 42)

    def test_cli_env_override(self):
        with TemporaryDirectory() as tmp:
            exe = Path(tmp) / 'custom-card-cli'
            exe.write_text('#!/bin/sh\n')
            exe.chmod(0o755)
            with patch.dict('os.environ', {'BUGGRAPH_CARD_CLI': str(exe)}):
                self.assertEqual(card_source._executable(), str(exe))


class ConversionTests(unittest.TestCase):
    """HTML conversion is deterministic and keeps table and image evidence."""

    def test_html_to_markdown_table_and_images(self):
        body, images = card_source.html_to_markdown(html.escape(DETAIL_HTML))
        self.assertIn('## 需求背景', body)
        self.assertIn('背景一', body)
        self.assertIn('背景二', body)
        self.assertIn('### 需求详情', body)
        self.assertIn('###### 小标题', body)
        self.assertNotIn('alert(1)', body)
        self.assertIn('| 一级功能 | 二级功能 | 详细描述 |', body)
        self.assertIn('| 模块管理 | A\\|B | 描述一 续行 |', body)
        self.assertIn('| 模块管理 | 二级B | 描述二 |', body)
        self.assertIn('| 合计 |  | 结束 |', body)
        self.assertEqual([(image['index'], image['file_id'], image['alt']) for image in images],
                         [(1, '123', '原型图'), (2, '456', '')])
        self.assertEqual(images[0]['url'],
                         'https://example.com/rest/v5/attachment/file/stream/123')
        self.assertEqual(card_source.html_to_markdown(html.escape(DETAIL_HTML)), (body, images))

    def test_to_markdown_structure_and_metadata(self):
        card = sample_card()
        text, meta = card_source.to_markdown(card)
        self.assertTrue(text.startswith('# 演示需求\n'))
        for needle in ('- 卡片：demo-space-42', '- 类型：Feature', '- 状态：进行中', '- 优先级：P1',
                       '- 链接：https://cards.example.com/issues/demo-space-42',
                       '- 最后更新：2025-01-02 03:04:05', '- 负责人：张三、李四',
                       '| 所属项目 | 测试项目 |', '## 图片', '- 图片2：'
                       'https://example.com/rest/v5/attachment/file/stream/456'):
            self.assertIn(needle, text)
        self.assertNotIn('|  | 忽略 |', text)
        self.assertEqual(meta['space'], 'demo-space')
        self.assertEqual(meta['sequence'], 42)
        self.assertEqual(meta['markdown_name'], 'demo-space-42.md')
        self.assertEqual(meta['url'], 'https://cards.example.com/issues/demo-space-42')
        self.assertEqual(len(meta['images']), 2)
        self.assertEqual(meta['markdown_sha256'], hashlib.sha256(text.encode('utf-8')).hexdigest())
        self.assertNotIn('fetched_at', meta)
        self.assertEqual(card_source.to_markdown(sample_card()), (text, meta))

    def test_empty_or_image_only_detail_fails(self):
        card = sample_card()
        card['detail'] = ''
        with self.assertRaises(ValueError):
            card_source.to_markdown(card)
        card['detail'] = '<div><img src="https://example.com/a.png"></div>'
        with self.assertRaises(ValueError):
            card_source.to_markdown(card)

    def test_markdown_size_limit(self):
        with patch.object(card_source, 'MAX_MARKDOWN_BYTES', 60), self.assertRaises(ValueError):
            card_source.to_markdown(sample_card())


class SkillInputTests(unittest.TestCase):
    """Skill input collection keeps authorization and preview boundaries."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.repo = self.base / 'repo'
        self.repo.mkdir()

    def test_preview_cli_does_not_write_or_echo_body(self):
        calls = []
        argv = ['skill.py', 'fuse-multi', '--repo', 'demo', str(self.repo),
                '--card', SYNTHETIC_REFERENCE, '--preview']
        output = io.StringIO()
        with patch.object(sys, 'argv', argv), patch.object(skill, 'CARD', fake_module(calls=calls)), \
                contextlib.redirect_stdout(output):
            self.assertEqual(skill.main(), 0)
        data = json.loads(output.getvalue())
        self.assertEqual(len(data['documents']), 1)
        row = data['documents'][0]
        self.assertEqual(row['markdown'], 'demo-space-42.md')
        self.assertEqual(row['input_graph'], None)
        self.assertEqual(row['card']['space'], 'demo-space')
        self.assertEqual(row['card']['sequence'], 42)
        self.assertEqual(row['card']['images'], 2)
        self.assertTrue(data['model_required'])
        self.assertNotIn('背景一', output.getvalue())
        self.assertEqual([item[0] for item in calls], ['fetch', 'convert', 'meta'])

    def test_build_prd_preview_accepts_only_card(self):
        argv = ['skill.py', 'build-prd', '--card', SYNTHETIC_REFERENCE, '--preview']
        output = io.StringIO()
        with patch.object(sys, 'argv', argv), patch.object(skill, 'CARD', fake_module()), \
                contextlib.redirect_stdout(output):
            self.assertEqual(skill.main(), 0)
        data = json.loads(output.getvalue())
        self.assertEqual(data['documents'][0]['card']['title'], '演示需求')

    def test_authorization_checked_before_fetch(self):
        calls = []

        def fetch_card(*args, **kwargs):
            calls.append('fetch')
            raise AssertionError('未授权时不应抓取卡片')

        module = SimpleNamespace(parse_reference=card_source.parse_reference, fetch_card=fetch_card,
                                 to_markdown=card_source.to_markdown, markdown_filename=card_source.markdown_filename)
        args = SimpleNamespace(prd=[], prd_dir=[], card=[SYNTHETIC_REFERENCE], authorize_prd_model=False,
                               preview=False)
        with patch.object(skill, 'CARD', module), self.assertRaises(SystemExit) as caught:
            skill.prd_pairs(args)
        self.assertIn('--authorize-prd-model', str(caught.exception))
        self.assertEqual(calls, [])

    def test_authorized_prd_pairs_and_persist(self):
        args = SimpleNamespace(prd=[], prd_dir=[], card=[SYNTHETIC_REFERENCE, SYNTHETIC_REFERENCE],
                               authorize_prd_model=True, preview=False)
        with patch.object(skill, 'CARD', fake_module()), patch.object(skill, 'doctor') as doctor:
            pairs = skill.prd_pairs(args)
        doctor.assert_called_once()
        self.assertEqual(len(pairs), 1)
        md, graph = pairs[0]
        self.assertIsNone(graph)
        self.assertEqual(md.name, 'demo-space-42.md')
        self.assertTrue(md.is_file())
        key = str(md.resolve())
        meta = args.card_meta[key]
        self.assertEqual(meta['title'], '演示需求')
        self.assertEqual(len(meta['images']), 2)
        self.assertIn('fetched_at', meta)
        out = self.base / 'out'
        out.mkdir()
        updated = skill.persist_cards(out, pairs, args)
        dest, graph = updated[0]
        self.assertIsNone(graph)
        self.assertEqual(dest, out / 'cards' / 'demo-space-42.md')
        self.assertEqual(dest.read_bytes(), md.read_bytes())
        self.assertEqual(args.card_meta[str(dest.resolve())]['converted_markdown'], str(dest))

    def test_duplicate_card_deduped_in_preview(self):
        args = SimpleNamespace(action='fuse-multi', repo=[('demo', self.repo)], reuse=[],
                               prd=[], prd_dir=[], card=[SYNTHETIC_REFERENCE, SYNTHETIC_REFERENCE],
                               authorize_prd_model=False, preview=True)
        output = io.StringIO()
        with patch.object(skill, 'CARD', fake_module()), contextlib.redirect_stdout(output):
            skill.preview_inputs(args)
        data = json.loads(output.getvalue())
        self.assertEqual(len(data['documents']), 1)


def _dedicated_available():
    try:
        import buggraph.cli  # noqa: F401
        import bugseed.business_relations  # noqa: F401
        return True
    except ImportError:
        return False


@unittest.skipUnless(_dedicated_available(), '需要 buggraph 专用环境才能执行完整融合集成测试')
class FusionIntegrationTests(unittest.TestCase):
    """Run the complete fuse-multi flow with a mocked model extraction."""

    def test_card_through_fuse_multi(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, out = base / 'repo', base / 'out'
            root.mkdir()
            (root / 'calculate_amount.py').write_text(
                'def calculate_amount(amount):\n    return amount * 2\n')
            card = sample_card()
            text, meta = card_source.to_markdown(card)
            rows = text.splitlines()
            line = next(i for i, row in enumerate(rows, 1) if row.strip())
            doc = dict(
                nodes=[dict(node_id=1, labels=['Requirement'], properties=dict(
                    path=meta['markdown_name'], name=card['title'], evidence=rows[line - 1],
                    source_text=rows[line - 1], start_line=line, end_line=line))],
                relationships=[],
                metadata=dict(schema='bugseed/prd-hierarchy/v2', documents=[meta['markdown_name']],
                              total_nodes=1, total_relationships=0))
            argv = ['skill.py', 'fuse-multi', '--repo', 'backend', str(root),
                    '--card', SYNTHETIC_REFERENCE, '--authorize-prd-model',
                    '--feature-relation-model-pairs', '0', '--out', str(out)]
            with patch.object(sys, 'argv', argv), patch.object(skill, 'doctor'), \
                    patch.object(skill, 'CARD', fake_module(card=card)), \
                    patch('buggraph.cli.prd_graph', return_value=doc) as extract:
                self.assertEqual(skill.main(), 0)
            extract.assert_called_once()
            converted = out / 'cards' / 'demo-space-42.md'
            self.assertTrue(converted.is_file())
            self.assertEqual(converted.read_text(encoding='utf-8'), text)
            manifest = json.loads((out / 'manifest.json').read_text(encoding='utf-8'))
            record = manifest['documents'][0]
            self.assertEqual(record['status'], 'passed')
            self.assertEqual(record['card']['space'], 'demo-space')
            self.assertEqual(record['card']['title'], '演示需求')
            self.assertEqual(len(record['card']['images']), 2)
            self.assertIn('fetched_at', record['card'])
            quality = json.loads((out / 'quality_report.json').read_text(encoding='utf-8'))
            doc_id = record['document_id']
            self.assertEqual(quality['documents'][doc_id]['card']['space'], 'demo-space')


if __name__ == '__main__':
    unittest.main()