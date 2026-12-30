"""Run with the dedicated interpreter: python -I test_repo.py -v."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).with_name('skill.py')
spec = importlib.util.spec_from_file_location('skill', SCRIPT)
skill = importlib.util.module_from_spec(spec)
spec.loader.exec_module(skill)


class RepositoryTests(unittest.TestCase):
    """Regression tests for repository build and fusion entry points."""

    def setUp(self):
        """Create isolated temporary directories for each test."""
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / 'sample project'
        self.root.mkdir()
        self.out = self.base / 'out'

    def test_hybrid_repository(self):
        """Build a hybrid code graph and refuse to overwrite an existing output."""
        (self.root / 'Caller.java').write_text(
            'class Caller {\n  int start() { return Target.answer(); }\n}\n')
        (self.root / 'Target.java').write_text(
            'class Target {\n  static int answer() { return 42; }\n}\n')
        (self.root / 'report.py').write_text('def report():\n    return 42\n')
        (self.root / 'target').mkdir()
        (self.root / 'target' / 'Ignore.java').write_text('ignored')
        (self.root / 'link.py').symlink_to(self.root / 'report.py')
        (self.root / 'private.md').write_text('ignored')
        command = [sys.executable, '-I', SCRIPT, 'build-repo', '--source', self.root, '--out', self.out]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        stages = json.loads((self.out / 'manifest.json').read_text())['stages']
        self.assertEqual(stages['code']['parsed'], {'.java': 2, '.py': 1})
        self.assertGreater(stages['code']['cross_file_calls'], 0)
        self.assertEqual(stages['prd']['status'], 'skipped')
        self.assertEqual(stages['fusion']['status'], 'skipped')
        graph = self.out / 'code_graph.json'
        original = graph.read_bytes()
        self.assertNotEqual(subprocess.run(command, capture_output=True).returncode, 0)
        self.assertEqual(graph.read_bytes(), original)

    def test_go_repository(self):
        (self.root / 'api.go').write_text(
            'package shop\n'
            'type Saver interface { Save() }\n'
            'func Run() { s := &Store{}; s.Save() }\n'
            'func Shadow(helper func()) { helper() }\n'
            'func Unknown(s Saver) { s.Save() }\n'
            'func (s *Store) Save() { s.flush() }\n')
        (self.root / 'store.go').write_text(
            'package shop\ntype Store struct { count int }\n'
            'func (s Store) flush() { helper() }\nfunc helper() {}\n')
        (self.root / 'api_test.go').write_text('package shop\nfunc TestRun() { Run() }\n')
        (self.root / 'other').mkdir()
        (self.root / 'other/helper.go').write_text('package shop\nfunc helper() {}\n')
        (self.root / 'vendor').mkdir()
        (self.root / 'vendor/ignore.go').write_bytes(b'\xff')
        result = subprocess.run([sys.executable, '-I', SCRIPT, 'build-repo', '--source', self.root,
                                 '--out', self.out], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        graph = json.loads((self.out / 'code_graph.json').read_text())
        self.assertEqual(graph['metadata']['parsed'], {'.go': 4})
        self.assertEqual(graph['metadata']['parse_with_errors'], [])
        nodes = {n['node_id']: n['properties'] for n in graph['nodes']}
        def edges(kind):
            return {(nodes[e['from_id']]['name'], nodes[e['to_id']]['name'],
                     nodes[e['to_id']]['path']) for e in graph['relationships'] if e['type'] == kind}
        self.assertEqual(edges('CALLS'), {('TestRun', 'Run', 'api.go'), ('Run', 'Save', 'api.go'),
                                          ('Save', 'flush', 'store.go'), ('flush', 'helper', 'store.go')})
        self.assertIn(('Store', 'Save', 'api.go'), edges('DEFINES_METHOD'))
        self.assertIn(('Saver', 'Save', 'api.go'), edges('DEFINES_METHOD'))
        self.assertIn(('Store', 'count', 'store.go'), edges('DEFINES_FIELD'))

    def test_go_single_file(self):
        from buggraph import cli
        source, md = self.root / 'amount.go', self.base / 'spec.md'
        source.write_text('package shop\nfunc CalculateAmount(amount int) int { return amount * 2 }\n')
        md.write_text('CalculateAmount')
        doc = dict(nodes=[dict(node_id=1, labels=['Requirement'], properties=dict(
            path=md.name, name='CalculateAmount', evidence='CalculateAmount',
            source_text='CalculateAmount', start_line=1, end_line=1))], relationships=[],
            metadata=dict(schema='bugseed/prd-hierarchy/v2', documents=[md.name],
                          total_nodes=1, total_relationships=0))
        with patch.object(cli, 'prd_graph', return_value=doc):
            self.assertEqual(cli.main(['build', '--source', str(source), '--prd', str(md),
                                       '--out', str(self.out)]), 0)
        run = json.loads((self.out / 'manifest.json').read_text())
        self.assertEqual(run['stages']['fusion']['status'], 'passed')
        self.assertEqual(run['unmatched'], 0)

    def test_no_sources(self):
        """Reject a snapshot when no supported source files exist."""
        with self.assertRaises(ValueError):
            skill.snapshot_repo(self.root, self.out)

    def test_optional_prd_graph_requires_authorization(self):
        """Require model authorization only when no PRD graph JSON is supplied."""
        from types import SimpleNamespace
        md = self.base / 'first.md'
        md.write_text('a requirement')
        args = SimpleNamespace(prd=[[md]], authorize_prd_model=False)
        with patch.object(skill, 'doctor') as doctor:
            with self.assertRaises(SystemExit):
                skill.prd_pairs(args)
            doctor.assert_not_called()
        args.authorize_prd_model = True
        with patch.object(skill, 'doctor') as doctor:
            self.assertEqual(skill.prd_pairs(args), [(md, None)])
            doctor.assert_called_once()

    def test_directory_preview_is_offline_and_scoped(self):
        docs = self.base / 'docs'
        nested = docs / 'nested'
        nested.mkdir(parents=True)
        first, second = docs / 'A.MD', nested / 'B.markdown'
        first.write_text('private text')
        second.write_text('another requirement')
        for name in ('.draft', 'node_modules', 'vendor', 'dist'):
            (docs / name).mkdir()
            (docs / name / 'ignored.md').write_text('ignored')
        (docs / '.private.md').write_text('ignored')
        (docs / 'link.md').symlink_to(first)
        (docs / 'linked').symlink_to(self.root, target_is_directory=True)
        (self.root / 'external.md').write_text('external')
        cmd = [sys.executable, '-I', SCRIPT, 'fuse-multi', '--repo', 'app', self.root,
               '--prd-dir', docs, '--prd-dir', nested, '--out', self.out]
        preview = subprocess.run([*cmd, '--preview'], capture_output=True, text=True, check=True)
        data = json.loads(preview.stdout)
        self.assertEqual([d['markdown'] for d in data['documents']], [str(first.resolve()), str(second.resolve())])
        self.assertTrue(data['model_required'])
        self.assertNotIn('private text', preview.stdout)
        denied = subprocess.run(cmd, capture_output=True, text=True)
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn('--authorize-prd-model', denied.stderr)
        self.assertFalse(self.out.exists())

    def test_invalid_directory_inputs(self):
        cmd = [sys.executable, '-I', SCRIPT, 'build-prd', '--preview']
        link = self.base / 'link'
        link.symlink_to(self.root, target_is_directory=True)
        for extra in ([], ['--prd-dir', self.root], ['--prd-dir', link]):
            self.assertNotEqual(subprocess.run([*cmd, *extra], capture_output=True).returncode, 0)
        (self.root / 'invalid.md').write_bytes(b'\xff')
        invalid = subprocess.run([*cmd, '--prd-dir', self.root], capture_output=True, text=True)
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn('UTF-8', invalid.stderr)

    def test_directory_fusion_and_quality(self):
        (self.root / 'backend.py').write_text('def calculate_amount(amount):\n    return amount * 2\n')
        docs = self.base / 'docs'
        docs.mkdir()
        md = docs / 'a.MD'
        md.write_text('calculate_amount\nunknown_field_xyz')
        (docs / 'copy.md').write_bytes(md.read_bytes())
        nodes = [dict(node_id=i, labels=['Requirement'], properties=dict(
            path=md.name, name=text, source_text=text, evidence=text, start_line=i, end_line=i))
            for i, text in enumerate(md.read_text().splitlines(), 1)]
        doc = dict(nodes=nodes, relationships=[], metadata=dict(schema='bugseed/prd-hierarchy/v2',
                   documents=[md.name], total_nodes=2, total_relationships=0, unassigned_sections=[2],
                   table_field_coverage=dict(total=4, covered=3, rate=0.75)))
        argv = ['skill.py', 'fuse-multi', '--repo', 'backend', str(self.root), '--prd-dir', str(docs),
                '--authorize-prd-model', '--feature-relation-model-pairs', '0', '--out', str(self.out)]
        with patch.object(sys, 'argv', argv), patch.object(skill, 'doctor'), \
                patch('buggraph.cli.prd_graph', return_value=doc) as extract:
            self.assertEqual(skill.main(), 0)
            extract.assert_called_once()
        manifest = json.loads((self.out / 'manifest.json').read_text())
        self.assertEqual(manifest['documents'][1]['status'], 'duplicate')
        self.assertEqual(manifest['quality_report']['status'], 'passed')
        quality = json.loads(Path(manifest['quality_report']['path']).read_text())
        self.assertEqual(set(quality['graphs']), {'prd', 'code', 'fusion'})
        self.assertEqual(quality['table_field_coverage'], dict(total=4, covered=3, rate=0.75))
        self.assertEqual(quality['matching']['match_rate'], 0.5)
        self.assertEqual(quality['matching']['eligible'], 2)
        missing, = quality['unmatched']
        self.assertEqual(missing['markdown'], str(md.resolve()))
        self.assertEqual(missing['start_line'], 2)
        self.assertEqual(missing['original_node_id'], 2)
        self.assertEqual(quality['documents'][missing['document_id']]['unassigned_sections'], [2])
        self.assertEqual([missing['node_id']], manifest['stages']['fusion']['unmatched'])

    def test_first_time_extraction_with_fake_model(self):
        """Extract a missing PRD graph with a stubbed client and complete fusion."""
        from types import SimpleNamespace
        source = self.root / 'example.py'
        source.write_text('def calculate_amount(amount):\n    return amount * 2\n')
        md = self.base / 'spec.md'
        md.write_text('calculate_amount')
        doc = dict(nodes=[dict(node_id=1, labels=['Requirement'], properties=dict(
            path='spec.md', name='calculate_amount', evidence='calculate_amount',
            source_text='calculate_amount', start_line=1, end_line=1))],
            relationships=[], metadata=dict(schema='bugseed/prd-hierarchy/v2', documents=['spec.md'],
                                            total_nodes=1, total_relationships=0))
        args = SimpleNamespace(source=self.root, code_graph=None, prd=[[md]],
                               authorize_prd_model=True, include_web=False,
                               out=self.out, workspace=None)
        runtime = skill.repo_runtime()
        with patch.object(skill, 'doctor'), patch('buggraph.cli.prd_graph', return_value=doc) as extract:
            self.assertEqual(skill.fuse_repo(args, runtime), 0)
            extract.assert_called_once()
        stages = json.loads((self.out / 'manifest.json').read_text())['stages']
        self.assertTrue(all(stage['status'] == 'passed' for stage in stages.values()))
        self.assertTrue((self.out / 'prd-001' / 'prd_graph.json').is_file())

    def test_offline_fusion(self):
        """Fuse reusing existing graphs and detect stale code and invalid PRD citations."""
        source = self.root / 'example.py'
        source.write_text('def calculate_amount(amount):\n    return amount * 2\n')
        cmd = [sys.executable, '-IB', SCRIPT]
        subprocess.run([*cmd, 'build-repo', '--source', self.root, '--out', self.out], check=True)
        code = self.out / 'code_graph.json'
        args = [*cmd, 'fuse-repo', '--source', self.root, '--code-graph', code]
        text = 'calculate_amount'
        doc = dict(nodes=[dict(node_id=1, labels=['Requirement'], properties=dict(
            path='spec.md', name=text, evidence=text, source_text=text, start_line=1, end_line=1))],
            relationships=[], metadata=dict(schema='bugseed/prd-hierarchy/v2', documents=['spec.md'],
                                            total_nodes=1, total_relationships=0))
        for name in ('one', 'bad', 'two'):
            folder = self.base / name
            folder.mkdir()
            md, graph = folder / 'spec.md', folder / 'spec.json'
            md.write_text('changed' if name == 'bad' else text)
            graph.write_text(json.dumps(doc))
            args.extend(['--prd', md, graph])
        result = self.base / 'fusion'
        self.assertEqual(subprocess.run([*args, '--out', result]).returncode, 2)
        report = json.loads((result / 'manifest.json').read_text())
        self.assertEqual(report['stages']['fusion']['status'], 'partial')
        self.assertEqual(report['documents'][1]['prd']['status'], 'failed')
        self.assertEqual(report['documents'][1]['fusion']['status'], 'skipped')
        for index in (1, 3):
            merged = json.loads((result / f'prd-{index:03}' / 'merged_graph.json').read_text())
            ids = {n['node_id'] for n in merged['nodes']}
            self.assertEqual(len(ids), len(merged['nodes']))
            self.assertEqual(merged['metadata']['fusion_mode'], 'local')
            self.assertTrue(all(e['from_id'] in ids and e['to_id'] in ids for e in merged['relationships']))
        self.assertNotEqual(subprocess.run([*args, '--out', result], capture_output=True).returncode, 0)
        source.write_text('def changed():\n    return 0\n')
        stale = self.base / 'stale'
        self.assertEqual(subprocess.run([*args, '--out', stale]).returncode, 2)
        self.assertEqual(json.loads((stale / 'manifest.json').read_text())['stages']['code']['status'],
                         'failed')

    def test_reject_dangling_edges_and_wrong_hashes(self):
        """Reject code graphs with invalid hashes or dangling edge endpoints."""
        graph = {'metadata': {'parser': 'hybrid', 'versions': {}, 'parsed': {'.py': 1}},
                 'nodes': [{'node_id': 1, 'labels': ['File'],
                            'properties': {'path': 'a.py', 'sha256': 'abc'}}],
                 'relationships': [{'type': 'CALLS', 'from_id': 1, 'to_id': 2}]}
        runtime = {'engine_versions': {}}
        with self.assertRaises(ValueError):
            skill.verify_repo(graph, {'a.py': 'other'}, runtime)
        with self.assertRaises(KeyError):
            skill.verify_repo(graph, {'a.py': 'abc'}, runtime)

    def test_multi_repo_fusion(self):
        """Fuse multiple languages and PRDs into one graph without inventing cross-repo calls."""
        backend, web = self.base / 'backend', self.base / 'web'
        (backend / 'src').mkdir(parents=True)
        (web / 'src').mkdir(parents=True)
        (backend / 'src' / 'calculate_amount.py').write_text(
            'def calculate_amount(amount):\n    return amount * 2\n')
        (backend / 'src' / 'amount.go').write_text(
            'package shop\nfunc CalculateAmount(amount int) int { return amount * 2 }\n')
        (web / 'src' / 'calculate_amount.ts').write_text(
            'export function calculate_amount(amount: number): number {\n'
            '  return amount * 2;\n}\n')
        (web / 'src' / 'util.js').write_text('export function helper(x) { return x + 1; }\n')
        (web / 'src' / 'View.jsx').write_text('export function View() { return <div>ok</div>; }\n')
        (web / 'src' / 'Panel.tsx').write_text('export function Panel() { return <div>ok</div>; }\n')
        folder = self.base / 'prd'
        folder.mkdir()
        md, prd = folder / 'spec.md', folder / 'spec.json'
        md.write_text('calculate_amount')
        doc = dict(nodes=[dict(node_id=1, labels=['Requirement'], properties=dict(
            path='spec.md', name='calculate_amount', evidence='calculate_amount',
            source_text='calculate_amount', start_line=1, end_line=1))],
            relationships=[], metadata=dict(schema='bugseed/prd-hierarchy/v2', documents=['spec.md'],
                                            total_nodes=1, total_relationships=0))
        prd.write_text(json.dumps(doc))
        other = self.base / 'other'
        other.mkdir()
        md2, prd2 = other / 'spec.md', other / 'spec.json'
        md2.write_text('helper')
        second = dict(nodes=[dict(node_id=1, labels=['Requirement'], properties=dict(
            path='spec.md', name='helper', evidence='helper', source_text='helper',
            start_line=1, end_line=1))], relationships=[], metadata=doc['metadata'])
        prd2.write_text(json.dumps(second))
        cmd = [sys.executable, '-IB', SCRIPT]
        reused = self.base / 'reused'
        subprocess.run([*cmd, 'build-repo', '--source', backend,
                        '--out', reused, '--include-web'], check=True)
        args = [*cmd, 'fuse-multi', '--repo', 'backend', backend, '--repo', 'web', web,
                '--reuse', 'backend', reused / 'code_graph.json', '--prd', md, prd,
                '--prd', md2, prd2, '--prd-dir', folder, '--prd-dir', other, '--prd', md]
        result = self.base / 'multi'
        self.assertEqual(subprocess.run([*args, '--out', result]).returncode, 0)
        report = json.loads((result / 'manifest.json').read_text())
        self.assertEqual(report['repositories']['backend']['parsed'], {'.go': 1, '.py': 1})
        self.assertEqual(report['repositories']['web']['parsed'],
                         {'.ts': 1, '.js': 1, '.jsx': 1, '.tsx': 1})
        self.assertEqual(report['stages']['prd']['unique'], 2)
        self.assertEqual(len(report['documents']), 2)
        quality = json.loads((result / 'quality_report.json').read_text())
        self.assertEqual(quality['matching']['matched'], report['stages']['fusion']['matched'])
        self.assertEqual(quality['matching']['eligible'], 2)
        self.assertGreater(quality['matching']['multi_repo_matches'], 0)
        self.assertIsNone(quality['table_field_coverage']['rate'])
        self.assertEqual(len(quality['documents']), 2)
        graph = json.loads((result / 'merged_graph.json').read_text())
        nodes = {n['node_id']: n for n in graph['nodes']}
        doc_ids = set(graph['metadata']['document_node_ids'])
        links = graph['relationships'][report['repositories']['backend']['edges']
                                      + report['repositories']['web']['edges']
                                      + len(doc['relationships']):]
        cross = [e for e in links if e['properties']['prd_node_id'] in doc_ids]
        cross_repo_docs = {e['from_id'] for e in cross if e['properties']['source_project'] == 'backend'}
        self.assertTrue(cross_repo_docs)
        self.assertTrue(any(e['from_id'] in cross_repo_docs and e['properties']['source_project'] == 'web'
                            for e in cross))
        self.assertTrue(all(nodes[e['to_id']]['properties']['path'].startswith(
            tuple(f"{repo}/" for repo in ('backend', 'web'))) for e in cross))
        self.assertFalse(any(e['type'] == 'CALLS' and
                             nodes[e['from_id']]['properties']['source_project'] !=
                             nodes[e['to_id']]['properties']['source_project']
                             for e in graph['relationships']))
        self.assertTrue(all(e['properties']['evidence']['path'].startswith(('backend/', 'web/'))
                            for e in cross))
        self.assertNotEqual(subprocess.run([*args, '--out', result], capture_output=True).returncode, 0)
        (backend / 'src' / 'calculate_amount.py').write_text('def changed(x):\n    return x\n')
        stale = self.base / 'multi-stale'
        self.assertEqual(subprocess.run([*args, '--out', stale]).returncode, 2)
        self.assertEqual(json.loads((stale / 'manifest.json').read_text())['stages']['code']['status'],
                         'failed')
        self.assertFalse((stale / 'merged_graph.json').exists())
        self.assertFalse((stale / 'quality_report.json').exists())

    def test_multi_repo_rejects_conflicts(self):
        """Reject duplicate repository aliases and conflicting PRD graphs for the same Markdown."""
        md, prd = self.base / 'spec.md', self.base / 'spec.json'
        md.write_text('calculate_amount')
        node = dict(node_id=1, labels=['Requirement'], properties=dict(
            path='spec.md', name='calculate_amount', evidence='calculate_amount',
            source_text='calculate_amount', start_line=1, end_line=1))
        doc = dict(nodes=[node], relationships=[],
                   metadata=dict(schema='bugseed/prd-hierarchy/v2', documents=['spec.md'],
                                 total_nodes=1, total_relationships=0))
        prd.write_text(json.dumps(doc))
        repo = self.base / 'repo'
        repo.mkdir()
        (repo / 'a.py').write_text('def calculate_amount(amount):\n    return amount\n')
        cmd = [sys.executable, '-IB', SCRIPT]
        args = [*cmd, 'fuse-multi', '--repo', 'repo', repo, '--repo', 'repo', repo,
                '--prd', md, prd]
        bad = self.base / 'bad'
        self.assertNotEqual(subprocess.run([*args, '--out', bad]).returncode, 0)
        self.assertFalse((bad / 'manifest.json').exists())
        records = []
        combined = skill.combine_prds([(md, prd), (md, prd)], records)
        self.assertEqual(len(combined['nodes']), 1)
        self.assertEqual(records[1]['status'], 'duplicate')
        node['properties']['name'] = 'different interpretation'
        conflicting = self.base / 'different.json'
        conflicting.write_text(json.dumps(doc))
        with self.assertRaises(ValueError):
            skill.combine_prds([(md, prd), (md, conflicting)], [])

    def test_single_file_still_checks_model_first(self):
        """Keep the legacy single-file entry running model preflight before build."""
        argv = ['skill.py', 'build', '--source', 'A.java', '--prd', 'doc.md', '--out', str(self.out)]
        with patch.object(sys, 'argv', argv), patch.object(skill, 'doctor') as check, \
                patch.object(skill, 'build') as build:
            skill.main()
            check.assert_called_once_with()
            build.assert_called_once()
            self.assertEqual(build.call_args.args[0].prd, Path('doc.md'))


if __name__ == '__main__':
    unittest.main()
