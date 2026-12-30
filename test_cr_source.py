"""Tests for CR source input; run with python -I test_cr_source.py -v."""

import contextlib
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
CR_URL = ('https://reviews.example.com/repos/example-org/demo-project/'
          'reviews/123456/files/base...latest/src/main/java/Demo.java')
CANONICAL = 'https://reviews.example.com/repos/example-org/demo-project/reviews/123456'
REVISION = '0123456789abcdef0123456789abcdef01234567'
BASE = 'fedcba9876543210fedcba9876543210fedcba98'
REF = 'refs/changes/56/123456/1'
SSH = 'ssh://tester@git.example.com:8235/example-org/demo-project'

def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cr = _load('cr_source', HERE / 'cr_source.py')
skill = _load('skill', HERE / 'skill.py')


def review_info():
    return {
        'project': 'example-org/demo-project',
        'revisionId': REVISION,
        'branch': 'admin3.0-v1-qa',
        'status': 'MERGED',
        'subject': 'task-1001 示例需求修复',
        'created': '2023-09-08 10:36:56',
        'updated': '2023-09-08 10:42:00',
        'changeId': 'I755f5de797d82e2055b08a2269d964fc9caba1ab',
        'revisionFirst': {
            'createdOn': '2023-09-08 10:36:56',
            'commitDetail': {
                'parents': [BASE],
                'committer': {'time': '2023-09-08 10:36:37'},
            },
        },
    }


def fetch_data():
    return {
        'project': 'example-org/demo-project',
        'change_number': 123456,
        'ref_path': REF,
        'fetch_command': f'git fetch {SSH} {REF} && git checkout FETCH_HEAD',
    }


def api_runner(info=None, fetch=None, code=0):
    responses = {
        'get_review_info': {'status': 'OK', 'data': info if info is not None else review_info()},
        'build_fetch_command': {'status': 'OK', 'data': fetch if fetch is not None else fetch_data()},
    }
    captured = []

    def runner(command, **options):
        captured.append((command, options))
        subcommand = command[2]
        payload = responses.get(subcommand, {'status': 'BAD'})
        return SimpleNamespace(returncode=code, stdout=json.dumps(payload))

    return runner, captured


class ReferenceTests(unittest.TestCase):
    """CR links are parsed to project and review identifiers."""

    def test_file_link_and_short_link(self):
        self.assertEqual(cr.parse_reference(CR_URL), ('example-org/demo-project', '123456', CANONICAL))
        short = 'https://reviews.example.com/repos/example-org/demo-project/reviews/123456'
        self.assertEqual(cr.parse_reference(short + '?tab=files'), ('example-org/demo-project', '123456', CANONICAL))

    def test_invalid_references(self):
        cases = [
            '',
            'demo-space-42',
            'https://github.com/example-org/demo-project/reviews/123456',
            CR_URL.replace('https://', 'http://'),
            'https://reviews.example.com/repos/single-segment/reviews/123456',
            'https://reviews.example.com/repos/example-org/demo-project/reviews/0',
            'https://reviews.example.com/repos/example-org/../x/reviews/123456',
            'https://reviews.example.com/repos/a/b/reviews/1 '
            'https://reviews.example.com/repos/c/d/reviews/2',
        ]
        for value in cases:
            with self.subTest(value=value), self.assertRaises(ValueError):
                cr.parse_reference(value)

    def test_repeated_same_link(self):
        self.assertEqual(cr.parse_reference(f'{CR_URL} {CANONICAL}'),
                         ('example-org/demo-project', '123456', CANONICAL))

    def test_is_reference(self):
        self.assertTrue(cr.is_reference(CR_URL))
        self.assertFalse(cr.is_reference('/tmp/repo'))
        self.assertFalse(cr.is_reference(Path('/tmp/repo')))

    def test_base_url_override(self):
        base = 'https://reviews.example.org/portal'
        url = f'{base}/repos/example-org/demo-project/reviews/123456'
        with patch.dict('os.environ', {'BUGGRAPH_REVIEW_BASE_URL': base}):
            self.assertEqual(cr.parse_reference(url),
                             ('example-org/demo-project', '123456', url))
            self.assertTrue(cr.is_reference(url))


class FetchTests(unittest.TestCase):
    """Review metadata extraction validates CLI output and fetch commands."""

    def test_fetch_review_success(self):
        runner, captured = api_runner()
        with patch.object(cr, '_executable', return_value='/fake/review-cli'):
            meta = cr.fetch_review('example-org/demo-project', '123456', runner=runner)
        self.assertEqual(meta['revision'], REVISION)
        self.assertEqual(meta['base_commit'], BASE)
        self.assertEqual(meta['created'], '2023-09-08 10:36:56')
        self.assertEqual(meta['updated'], '2023-09-08 10:42:00')
        self.assertEqual(meta['commit_time'], '2023-09-08 10:36:37')
        self.assertEqual(meta['ref_path'], REF)
        self.assertEqual(meta['ssh_url'], SSH)
        self.assertEqual(meta['status'], 'MERGED')
        self.assertEqual([command[2] for command, _ in captured],
                         ['get_review_info', 'build_fetch_command'])
        self.assertTrue(all(options['shell'] is False and options['timeout'] == 45
                            for _, options in captured))

    def test_fetch_review_rejects_mismatches_and_unsafe_commands(self):
        # project mismatch in review info
        info = review_info()
        info['project'] = 'other/repo'
        cases = [dict(info=info)]
        # invalid revision
        info = review_info()
        info['revisionId'] = 'not-a-commit'
        cases.append(dict(info=info))
        # ref belonging to another review
        data = fetch_data()
        data['ref_path'] = 'refs/changes/14/999999/1'
        cases.append(dict(fetch=data))
        # changed project in fetch data
        data = fetch_data()
        data['project'] = 'other/repo'
        cases.append(dict(fetch=data))
        # shell injection after git fetch
        data = fetch_data()
        data['fetch_command'] = f'git fetch {SSH} {REF} && rm -rf /tmp/x'
        cases.append(dict(fetch=data))
        # unexpected ssh host / project
        data = fetch_data()
        data['fetch_command'] = f'git fetch ssh://x@evil.example:22/example-org/demo-project {REF}'
        cases.append(dict(fetch=data))
        data = fetch_data()
        data['fetch_command'] = f'git fetch ssh://x@git.example.com:8235/other/repo {REF}'
        cases.append(dict(fetch=data))
        for extra in cases:
            runner, _ = api_runner(**extra)
            with self.subTest(extra=str(extra)[:80]), \
                    patch.object(cr, '_executable', return_value='/fake/review-cli'), \
                    self.assertRaises(ValueError):
                cr.fetch_review('example-org/demo-project', '123456', runner=runner)

    def test_fetch_review_error_paths(self):
        runner, _ = api_runner(code=1)
        with patch.object(cr, '_executable', return_value='/fake/review-cli'), \
                self.assertRaises(ValueError):
            cr.fetch_review('example-org/demo-project', '123456', runner=runner)

        def timeout(command, **options):
            raise subprocess.TimeoutExpired(command, 45)

        with patch.object(cr, '_executable', return_value='/fake/review-cli'), \
                self.assertRaises(ValueError):
            cr.fetch_review('example-org/demo-project', '123456', runner=timeout)

        runner, _ = api_runner()
        with patch.object(cr, '_executable', return_value='/fake/review-cli'), \
                patch.object(cr, 'MAX_CLI_OUTPUT_BYTES', 5), \
                self.assertRaises(ValueError):
            cr.fetch_review('example-org/demo-project', '123456', runner=runner)

    def test_fetch_review_bad_inputs(self):
        for repo, review in [('single', '1'), ('a/../b', '1'), ('a/b', '0'), ('a/b', 'x')]:
            with self.subTest(repo=repo, review=review), self.assertRaises(ValueError):
                cr.fetch_review(repo, review)

    def test_git_ssh_host_override(self):
        ssh = 'ssh://tester@git.example.org:8235/example-org/demo-project'
        with patch.dict('os.environ', {'BUGGRAPH_GIT_SSH_HOST': 'git.example.org'}):
            self.assertEqual(cr._ssh_for_repo(ssh, 'example-org/other'),
                             'ssh://tester@git.example.org:8235/example-org/other')

    def test_cli_env_override(self):
        with TemporaryDirectory() as tmp:
            exe = Path(tmp) / 'custom-review-cli'
            exe.write_text('#!/bin/sh\n')
            exe.chmod(0o755)
            with patch.dict('os.environ', {'BUGGRAPH_REVIEW_CLI': str(exe)}):
                self.assertEqual(cr._executable(), str(exe))


class MaterializeTests(unittest.TestCase):
    """Materialization uses shallow git commands and validates the tree."""

    def _git_runner(self, head=REVISION, files='a.py\n', fail_on=None):
        captured = []

        def runner(command, **options):
            captured.append((list(command), dict(options)))
            if fail_on and fail_on in command:
                return SimpleNamespace(returncode=1, stdout='', stderr='denied')
            stdout = ''
            if 'rev-parse' in command:
                stdout = f'{head}\n'
            elif 'ls-files' in command:
                stdout = files
            return SimpleNamespace(returncode=0, stdout=stdout, stderr='')

        return runner, captured

    def test_materialize_success(self):
        api, _ = api_runner()
        git, captured = self._git_runner()
        with patch.object(cr, '_executable', return_value='/fake/review-cli'):
            root, meta = cr.materialize('example-org/demo-project', '123456',
                                        runner=api, git_runner=git)
        try:
            self.assertTrue(root.is_dir())
            self.assertEqual(meta['snapshot'], str(root))
            self.assertIn('fetched_at', meta)
            commands = [command for command, _ in captured]
            self.assertIn(['git', 'init', '-q', '.'], commands)
            self.assertIn(['git', 'remote', 'add', 'origin', SSH], commands)
            self.assertIn(['git', 'fetch', '--depth', '1', '-q', 'origin', REF], commands)
            self.assertIn(['git', 'checkout', '-q', 'FETCH_HEAD'], commands)
            self.assertTrue(all(options['shell'] is False for _, options in captured))
            self.assertIn('BatchMode=yes', captured[0][1]['env']['GIT_SSH_COMMAND'])
            self.assertEqual(captured[0][1]['env']['GIT_TERMINAL_PROMPT'], '0')
            self.assertEqual(captured[0][1]['timeout'], 300)
        finally:
            import shutil
            shutil.rmtree(root.parent, ignore_errors=True)

    def test_normalize_sources_utf8_and_gb18030(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = 'print("中文")\n'.encode('gb18030')
            (root / 'legacy.py').write_bytes(original)
            (root / 'utf8.py').write_bytes('print("ok")\n'.encode('utf-8'))
            converted = cr._normalize_sources(root)
            self.assertEqual([item['path'] for item in converted], ['legacy.py'])
            self.assertEqual((root / 'legacy.py').read_text(encoding='utf-8'), 'print("中文")\n')
            self.assertEqual(converted[0]['original_sha256'], __import__('hashlib').sha256(original).hexdigest())
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'broken.py').write_bytes(b'\xff\xfe\x00\x80')
            with self.assertRaises(ValueError):
                cr._normalize_sources(root)

    def test_materialize_rejects_failed_or_mismatched_checkout(self):
        for kwargs in [dict(fail_on='fetch'), dict(head='0' * 40), dict(files='')]:
            api, _ = api_runner()
            git, captured = self._git_runner(**kwargs)
            with self.subTest(kwargs=kwargs), patch.object(cr, '_executable', return_value='/fake/review-cli'), \
                    self.assertRaises(ValueError):
                cr.materialize('example-org/demo-project', '123456',
                               runner=api, git_runner=git)
            work = captured[0][1].get('cwd')
            if work is not None:
                self.assertFalse(Path(work).exists(), 'failed materialize must clean temporary dir')


class SkillSourceTests(unittest.TestCase):
    """Skill input resolution accepts CR links without changing local paths."""

    def setUp(self):
        self._exec_patch = patch.object(cr, '_executable', return_value='/fake/review-cli')
        self._exec_patch.start()
        self.addCleanup(self._exec_patch.stop)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.repo = self.base / 'local-repo'
        self.repo.mkdir()
        self.meta = dict(cr.fetch_review('example-org/demo-project', '123456',
                                         runner=api_runner()[0]))
        self.snapshot = self.base / 'demo-project'
        self.snapshot.mkdir()
        (self.snapshot / 'a.py').write_text('def a():\n    return 1\n')
        self._saved_cr = skill.CR

    def tearDown(self):
        skill.CR = self._saved_cr

    def fake_cr(self, calls):
        tool = self

        class Fake:
            is_reference = staticmethod(cr.is_reference)
            parse_reference = staticmethod(cr.parse_reference)

            def fetch_review(self, repo, review):
                calls.append(('fetch', repo, review))
                return dict(tool.meta)

            def materialize(self, repo, review, *, extra_repos=()):
                calls.append(('materialize', repo, review))
                return tool.snapshot, dict(tool.meta, fetched_at='2026-01-01T00:00:00+00:00',
                                           snapshot=str(tool.snapshot))

            def resolve_scope(self, meta, *, extra_repos=()):
                return [{'project': meta['project'], 'resolution': 'cr_project', 'kind': 'change',
                         'ref': meta['ref_path'], 'branch': meta.get('branch', ''),
                         'expected_commit': meta['revision']}]

        skill.CR = Fake()

    def test_local_source_unchanged(self):
        root, meta, source = skill.resolve_source(self.repo)
        self.assertEqual(root, self.repo.resolve())
        self.assertIsNone(meta)
        self.assertEqual(source, str(self.repo.resolve()))

    def test_resolve_source_cr(self):
        calls = []
        self.fake_cr(calls)
        root, meta, source = skill.resolve_source(CR_URL)
        self.assertEqual(root, self.snapshot)
        self.assertEqual(meta['revision'], REVISION)
        self.assertEqual(source, CANONICAL)
        self.assertEqual(calls, [('materialize', 'example-org/demo-project', '123456')])

    def test_multi_inputs_preview_does_not_materialize(self):
        calls = []
        self.fake_cr(calls)
        args = SimpleNamespace(repo=[('backend', CR_URL)], reuse=[])
        roots, reuse = skill.multi_inputs(args, None)
        self.assertEqual(roots, {'backend': CANONICAL})
        self.assertEqual(calls, [('fetch', 'example-org/demo-project', '123456')])
        self.assertEqual(args.cr_meta['backend']['revision'], REVISION)

    def test_multi_inputs_mixed_local_and_cr(self):
        calls = []
        self.fake_cr(calls)
        args = SimpleNamespace(repo=[('backend', CR_URL), ('locals', str(self.repo))], reuse=[])
        out = self.base / 'fresh-out'
        roots, reuse = skill.multi_inputs(args, out)
        self.assertEqual(roots['backend'], self.snapshot)
        self.assertEqual(roots['locals'], self.repo.resolve())
        self.assertEqual(calls, [('materialize', 'example-org/demo-project', '123456')])
        self.assertEqual(args.cr_meta['backend']['snapshot'], str(self.snapshot))

    def test_preview_includes_cr_metadata(self):
        calls = []
        self.fake_cr(calls)
        md = self.base / 'prd.md'
        md.write_text('需求正文', encoding='utf-8')
        args = SimpleNamespace(action='fuse-multi', repo=[('backend', CR_URL)], reuse=[],
                               prd=[[md]], prd_dir=[], card=[], authorize_prd_model=False,
                               preview=True)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(skill.preview_inputs(args), 0)
        data = json.loads(output.getvalue())
        self.assertEqual(data['repositories'], {'backend': CANONICAL})
        self.assertEqual(data['cr']['backend']['revision'], REVISION)
        self.assertEqual(Path(data['documents'][0]['markdown']).resolve(), md.resolve())
        self.assertEqual(calls, [('fetch', 'example-org/demo-project', '123456')])

    def test_build_repo_manifest_has_cr_metadata(self):
        calls = []
        self.fake_cr(calls)
        out = self.base / 'repo-out'
        args = SimpleNamespace(source=CR_URL, out=out, workspace=None, include_web=False)
        graph_path = None

        def fake_export(src, work, log_path, runtime):
            nonlocal graph_path
            graph_path = Path(work) / 'code_graph.json'
            graph_path.write_text(json.dumps({'nodes': [], 'relationships': [], 'metadata': {}}),
                                  encoding='utf-8')
            return graph_path

        stats = dict(files=1, parsed={'.py': 1}, parse_with_errors=[], nodes=1, edges=0,
                     calls=0, cross_file_calls=0, source_sha256='abc')
        with patch.object(skill, 'snapshot_repo', return_value={'a.py': 'h'}), \
                patch.object(skill, 'export_snapshot', side_effect=fake_export), \
                patch.object(skill, 'verify_repo', return_value=stats):
            self.assertEqual(skill.build_repo(args, {'engine_versions': {}}), 0)
        manifest = json.loads((out / 'manifest.json').read_text(encoding='utf-8'))
        self.assertEqual(manifest['source'], CANONICAL)
        self.assertEqual(manifest['cr']['revision'], REVISION)
        self.assertEqual(manifest['cr']['created'], '2023-09-08 10:36:56')
        self.assertEqual(manifest['cr']['fetched_at'], '2026-01-01T00:00:00+00:00')
        self.assertEqual(calls, [('materialize', 'example-org/demo-project', '123456')])

    def test_build_repo_local_manifest_unchanged(self):
        out = self.base / 'local-out'
        args = SimpleNamespace(source=self.repo, out=out, workspace=None, include_web=False)

        def fake_export(src, work, log_path, runtime):
            graph = Path(work) / 'code_graph.json'
            graph.write_text('{}', encoding='utf-8')
            return graph

        stats = dict(files=1, parsed={'.py': 1}, parse_with_errors=[], nodes=1, edges=0,
                     calls=0, cross_file_calls=0, source_sha256='abc')
        with patch.object(skill, 'snapshot_repo', return_value={'a.py': 'h'}), \
                patch.object(skill, 'export_snapshot', side_effect=fake_export), \
                patch.object(skill, 'verify_repo', return_value=stats):
            self.assertEqual(skill.build_repo(args, {'engine_versions': {}}), 0)
        manifest = json.loads((out / 'manifest.json').read_text(encoding='utf-8'))
        self.assertEqual(manifest['source'], str(self.repo.resolve()))
        self.assertNotIn('cr', manifest)


class AutoScopeTests(unittest.TestCase):
    """Automatic scope resolution maps version repositories to code repos."""

    def setUp(self):
        self.meta = dict(
            provider='cr', project='example-org/app-versions', review='123456',
            revision=REVISION, base_commit=BASE, branch='master',
            subject='task-12345: 示例需求', created='2026-01-01 00:00:00',
            updated='2026-01-01 00:01:00', commit_time='2026-01-01 00:00:30',
            change_id='I0000000000000000000000000000000000000000',
            ssh_url='ssh://tester@git.example.com:8235/example-org/app-versions',
            ref_path='refs/changes/56/123456/2')

    def scoped_runner(self, *, diff=None, branches=None, accessible=None):
        branches = branches or {}

        def runner(command, **options):
            sub = command[2]
            if sub == 'get_diff_file':
                payload = {'status': 'OK', 'data': diff or {}}
            elif sub == 'get_person_repo':
                payload = {'status': 'OK', 'data': [{'fullName': name} for name in (accessible or [])]}
            elif sub == 'get_repo_branch':
                repo = command[command.index('--repo') + 1]
                names = branches.get(repo)
                payload = ({'status': 'OK', 'data': [{'name': name} for name in names]}
                           if names is not None else {'status': 'NOT_FOUND', 'data': None})
            else:
                payload = {'status': 'NOT_FOUND', 'data': None}
            return SimpleNamespace(returncode=0, stdout=json.dumps(payload))

        return runner

    def test_product_map_and_ticket_branch(self):
        runner = self.scoped_runner(
            diff={'src/widget/online.json': {'status': 'M'}},
            branches={'example-org/console-widget': ['master', 'dev', 'task-12345']})
        with patch.object(cr, '_executable', return_value='/fake/review-cli'):
            specs = cr.resolve_scope(self.meta, runner=runner)
        self.assertEqual(specs, [{
            'project': 'example-org/console-widget', 'resolution': 'product_map',
            'kind': 'branch', 'ref': 'refs/heads/task-12345', 'branch': 'task-12345',
            'expected_commit': ''}])

    def test_branch_falls_back_to_master(self):
        meta = dict(self.meta, subject='修复示例需求')
        runner = self.scoped_runner(
            diff={'src/widget/online.json': {'status': 'M'}},
            branches={'example-org/console-widget': ['dev', 'master']})
        with patch.object(cr, '_executable', return_value='/fake/review-cli'):
            specs = cr.resolve_scope(meta, runner=runner)
        self.assertEqual(specs[0]['branch'], 'master')
        self.assertEqual(specs[0]['ref'], 'refs/heads/master')

    def test_group_scan_then_fallback(self):
        runner = self.scoped_runner(
            diff={'src/unknown/online.json': {'status': 'A'}},
            branches={'example-org/console-widget': ['master', 'task-12345'],
                      'example-org/console-other': ['master']},
            accessible=['example-org/app-versions', 'example-org/console-widget',
                        'example-org/legacy-versions', 'other-org/demo-repo'])
        with patch.object(cr, '_executable', return_value='/fake/review-cli'):
            specs = cr.resolve_scope(self.meta, runner=runner)
        self.assertEqual([item['project'] for item in specs], ['example-org/console-widget'])
        self.assertEqual(specs[0]['resolution'], 'group_scan')
        self.assertEqual(specs[0]['branch'], 'task-12345')
        empty = self.scoped_runner(diff={}, branches={}, accessible=[])
        with patch.object(cr, '_executable', return_value='/fake/review-cli'):
            fallback = cr.resolve_scope(self.meta, runner=empty)
        self.assertEqual(fallback[0]['resolution'], 'cr_project')
        self.assertEqual(fallback[0]['ref'], 'refs/changes/56/123456/2')

    def test_explicit_override_and_append(self):
        runner = self.scoped_runner(
            diff={'src/widget/online.json': {'status': 'M'}},
            branches={'example-org/console-widget': ['master', 'task-12345'],
                      'example-org/extra-repo': ['master']})
        with patch.object(cr, '_executable', return_value='/fake/review-cli'):
            specs = cr.resolve_scope(
                self.meta, extra_repos=['example-org/console-widget@dev', 'example-org/extra-repo'],
                runner=runner)
        self.assertEqual(specs[0]['branch'], 'dev')
        self.assertEqual(specs[0]['resolution'], 'product_map+explicit')
        self.assertEqual(specs[1]['project'], 'example-org/extra-repo')
        self.assertEqual(specs[1]['resolution'], 'explicit')
        self.assertEqual(specs[1]['branch'], 'master')
        with patch.object(cr, '_executable', return_value='/fake/review-cli'), self.assertRaises(ValueError):
            cr.resolve_scope(self.meta, extra_repos=['bad'], runner=runner)

    def test_normal_cr_does_not_query_scope_apis(self):
        meta = dict(self.meta, project='example-org/demo-project', review='123456',
                    subject='task-1001', revision=REVISION,
                    ssh_url='ssh://tester@git.example.com:8235/example-org/demo-project',
                    ref_path=REF, branch='admin3.0-v1-qa')
        calls = []

        def runner(command, **options):
            calls.append(command)
            raise AssertionError('普通源码仓不应调用自动解析 API')

        with patch.object(cr, '_executable', return_value='/fake/review-cli'):
            specs = cr.resolve_scope(meta, runner=runner)
        self.assertEqual(calls, [])
        self.assertEqual(specs, [{'project': 'example-org/demo-project',
                                  'resolution': 'cr_project', 'kind': 'change', 'ref': REF,
                                  'branch': 'admin3.0-v1-qa', 'expected_commit': REVISION}])

    def test_materialize_auto_scope(self):
        meta = dict(self.meta)
        scoped = self.scoped_runner(
            diff={'src/widget/online.json': {'status': 'M'}},
            branches={'example-org/console-widget': ['master', 'task-12345']})

        def api(command, **options):
            if command[2] == 'get_review_info':
                payload = {'status': 'OK', 'data': {
                    'project': 'example-org/app-versions', 'revisionId': REVISION,
                    'branch': 'master', 'status': 'MERGED', 'subject': meta['subject'],
                    'created': meta['created'], 'updated': meta['updated'],
                    'changeId': meta['change_id'],
                    'revisionFirst': {'createdOn': meta['created'], 'commitDetail': {
                        'parents': [BASE], 'committer': {'time': meta['commit_time']}}}}}
                return SimpleNamespace(returncode=0, stdout=json.dumps(payload))
            if command[2] == 'build_fetch_command':
                payload = {'status': 'OK', 'data': {
                    'project': 'example-org/app-versions', 'change_number': 123456,
                    'ref_path': meta['ref_path'],
                    'fetch_command': f'git fetch {meta["ssh_url"]} {meta["ref_path"]} && git checkout FETCH_HEAD'}}
                return SimpleNamespace(returncode=0, stdout=json.dumps(payload))
            return scoped(command, **options)

        git, captured = MaterializeTests._git_runner(None)
        with patch.object(cr, '_executable', return_value='/fake/review-cli'):
            root, full = cr.materialize('example-org/app-versions', '123456',
                                        runner=api, git_runner=git)
        try:
            self.assertEqual(root.name, 'console-widget')
            self.assertEqual(full['original_project'], 'example-org/app-versions')
            self.assertEqual(full['code_sources'][0]['project'], 'example-org/console-widget')
            self.assertEqual(full['code_sources'][0]['branch'], 'task-12345')
            self.assertIn(['git', 'fetch', '--depth', '1', '-q', 'origin', 'refs/heads/task-12345'],
                          [item[0] for item in captured])
            self.assertIn('fetched_at', full)
        finally:
            import shutil
            shutil.rmtree(root.parent, ignore_errors=True)


if __name__ == '__main__':
    unittest.main()