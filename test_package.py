"""Offline smoke tests for the installed single-wheel release."""
import hashlib
from importlib import metadata, util
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from buggraph import runtime


ROOT = Path(__file__).resolve().parent
BIN = Path(sys.executable).parent


def module(*args):
    return subprocess.check_output([sys.executable, '-I', '-m', 'buggraph', *args], text=True)


class PackageTests(unittest.TestCase):
    def test_one_distribution(self):
        wheel, = (ROOT / 'wheels').glob('*.whl')
        dist = metadata.distribution('buggraph')
        self.assertEqual(wheel.name, f'buggraph-{dist.version}-py3-none-any.whl')
        self.assertIsNone(util.find_spec('bugseed'))
        self.assertFalse(any(dep.startswith('bugseed') for dep in dist.requires))
        info = runtime.check_runtime()
        self.assertEqual(info['buggraph']['wheel_sha256'], hashlib.sha256(wheel.read_bytes()).hexdigest())
        self.assertEqual(info['bugseed'], info['buggraph'])

    def test_reject_unverified_archive(self):
        dist = metadata.distribution('buggraph')
        with patch.object(metadata, 'distribution', return_value=dist), \
                patch.object(dist, 'read_text', return_value='{}'):
            with self.assertRaisesRegex(runtime.CheckError, 'SHA-256'):
                runtime.check_runtime()

    def test_commands_and_console_alias(self):
        help_text = module('--help')
        for command in ('build', 'doctor', 'build-code', 'compare-builders', 'web', 'check',
                        'run', 'schema', 'convert', 'test'):
            self.assertIn(command, help_text)
        schema = json.loads(module('schema'))
        self.assertIn('spec_id', schema['properties'])
        for name in ('buggraph', 'bugseed'):
            self.assertEqual(json.loads(subprocess.check_output([BIN / name, 'schema'])), schema)

    def test_spec_conversion_and_execution(self):
        with TemporaryDirectory() as tmp:
            source, suite, actual = [Path(tmp) / name for name in ('spec.json', 'suite.json', 'actual.json')]
            source.write_text(json.dumps([dict(spec_id='s', entry='add', inputs={},
                                               assertions=[dict(op='eq', expected=3)])]))
            actual.write_text('{"s": 3}')
            module('convert', '--spec', source, '--out', suite)
            report = json.loads(module('test', '--spec', suite, '--actual', actual))
            self.assertEqual(report['results'][0]['status'], 'PASSED')

    def test_workbench_assets(self):
        from starlette.testclient import TestClient
        from buggraph.web.server import create_app

        app = create_app(None, engines=())
        with TestClient(app, base_url='http://localhost') as client:
            for name in ('index.html', 'app.js', 'graph.js', 'style.css'):
                response = client.get('/' + name)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.content, (ROOT / 'code/buggraph/web/static' / name).read_bytes())


if __name__ == '__main__':
    unittest.main()
