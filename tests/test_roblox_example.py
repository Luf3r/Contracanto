"""examples/roblox/cloud_tests.py: só biblioteca padrão, segredo fora da saída e o fluxo com o Open Cloud simulado."""

import ast
import contextlib
import importlib.util
import io
import json
import subprocess
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

import support

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'examples' / 'roblox' / 'cloud_tests.py'
spec = importlib.util.spec_from_file_location('cloud_tests', SCRIPT)
assert spec is not None and spec.loader is not None
cloud = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cloud)

KEY = 'chave-que-nunca-aparece'


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None


class CloudTestsExampleTests(unittest.TestCase):
    def test_only_the_standard_library_is_imported(self):
        tree = ast.parse(SCRIPT.read_text(encoding='utf-8'))
        modules = {
            alias.name.split('.')[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names
        }
        modules |= {
            node.module.split('.')[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module
        }
        self.assertEqual(modules - set(sys.stdlib_module_names), set())

    def run_main(self, env, responses=(), rojo_code=0):
        """Roda main com o rojo e a rede simulados; devolve (código, saída, pedidos)."""
        calls = []
        answers = iter(responses)

        def urlopen(req, timeout=None):
            calls.append(req)
            answer = next(answers)
            if isinstance(answer, Exception):
                raise answer
            return Response(json.dumps(answer).encode())

        def build(args, **kwargs):
            Path(args[args.index('--output') + 1]).write_bytes(b'rbxl')
            return subprocess.CompletedProcess(args, rojo_code, '', 'erro do rojo' if rojo_code else '')

        out, err = io.StringIO(), io.StringIO()
        with (
            patch.object(cloud.urllib.request, 'urlopen', side_effect=urlopen),
            patch.object(cloud.shutil, 'which', return_value='rojo'),
            patch.object(cloud.subprocess, 'run', side_effect=build),
            patch.object(cloud.time, 'sleep'),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = cloud.main(env)
        return code, out.getvalue() + err.getvalue(), calls

    def env(self, directory, **extra):
        script = directory / 'cloud.luau'
        script.write_text('return { ok = true }')
        return dict(
            ROBLOX_API_KEY=KEY, ROBLOX_UNIVERSE_ID='11', ROBLOX_PLACE_ID='22', ROBLOX_TEST_SCRIPT=str(script), **extra
        )

    def flow(self, final):
        task_path = 'universes/11/places/22/versions/7/luau-execution-sessions/s/tasks/t'
        return [
            {'path': 'operations/op', 'done': False},
            {'done': True, 'response': {'revisionId': '7'}},
            {'path': task_path, 'state': 'QUEUED'},
            dict(final, path=task_path),
            {'luauExecutionSessionTaskLogs': [{'messages': ['12 testes']}]},
        ]

    def test_missing_variable_fails_without_network_or_key(self):
        code, output, calls = self.run_main({'ROBLOX_API_KEY': KEY, 'ROBLOX_UNIVERSE_ID': '1'})
        self.assertEqual(code, 1)
        self.assertIn('ROBLOX_PLACE_ID', output)
        self.assertNotIn(KEY, output)
        self.assertEqual(calls, [])

    def test_passing_suite_exits_zero_and_saves_without_publishing(self):
        with support.temp_dir() as directory:
            final = {'state': 'COMPLETE', 'output': {'results': [{'ok': True, 'summary': '12 testes, 0 falhas'}]}}
            code, output, calls = self.run_main(self.env(directory), self.flow(final))
        self.assertEqual(code, 0, output)
        self.assertIn('12 testes, 0 falhas', output)
        self.assertNotIn(KEY, output)
        upload = calls[0]
        self.assertEqual(
            (upload.get_method(), upload.full_url), ('PATCH', 'https://apis.roblox.com/assets/v1/assets/22')
        )
        self.assertIn(b'"published": false', upload.data)
        self.assertEqual(upload.get_header('X-api-key'), KEY)
        create = calls[2]
        self.assertTrue(create.full_url.endswith('/universes/11/places/22/versions/7/luau-execution-session-tasks'))
        self.assertEqual(json.loads(create.data)['script'], 'return { ok = true }')

    def test_failures_exit_nonzero(self):
        cases = {
            'suite': {'state': 'COMPLETE', 'output': {'results': [{'ok': False}]}},
            'script error': {'state': 'FAILED', 'error': {'code': 'SCRIPT_ERROR', 'message': 'linha 3'}},
            'no verdict': {'state': 'COMPLETE', 'output': {'results': [12]}},
        }
        for name, final in cases.items():
            with self.subTest(name), support.temp_dir() as directory:
                code, output, _ = self.run_main(self.env(directory), self.flow(final))
                self.assertEqual(code, 1, output)

    def test_rate_limited_creation_is_retried(self):
        with support.temp_dir() as directory:
            flow = self.flow({'state': 'COMPLETE', 'output': {'results': [{'ok': True}]}})
            limited = urllib.error.HTTPError('u', 429, 'limite', {}, io.BytesIO(b'{}'))  # type: ignore[arg-type]
            flow.insert(2, limited)
            code, output, calls = self.run_main(self.env(directory), flow)
        self.assertEqual(code, 0, output)
        self.assertEqual(len(calls), 6)

    def test_build_goes_to_a_temporary_folder(self):
        with support.temp_dir() as directory:
            code, output, calls = self.run_main(self.env(directory), rojo_code=1)
            self.assertEqual(code, 1)
            self.assertIn('rojo build falhou', output)
            self.assertEqual(calls, [])
            self.assertEqual(sorted(path.name for path in directory.iterdir()), ['cloud.luau'])
            self.assertFalse((ROOT / 'place.rbxl').exists())


if __name__ == '__main__':
    unittest.main()
