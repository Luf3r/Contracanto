"""scripts/check.py: os quatro passos da CI em ordem, parando no primeiro que falha."""

import importlib.util
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'scripts' / 'check.py'
spec = importlib.util.spec_from_file_location('check', SCRIPT)
assert spec is not None and spec.loader is not None
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)


class CheckScriptTests(unittest.TestCase):
    def run_main(self, codes, argv=()):
        calls = []

        def fake_run(command, cwd=None, **kwargs):
            calls.append((command, cwd))
            return subprocess.CompletedProcess(command, codes[len(calls) - 1], '', '')

        with patch.object(check.subprocess, 'run', side_effect=fake_run), patch('builtins.print'):
            code = check.main(list(argv))
        return code, calls

    def test_all_steps_run_in_order_with_the_same_interpreter(self):
        code, calls = self.run_main([0, 0, 0, 0])
        self.assertEqual(code, 0)
        self.assertEqual(
            [command[1:] for command, _ in calls],
            [
                ['-m', 'ruff', 'check', '.'],
                ['-m', 'ruff', 'format', '--check', '.'],
                ['-m', 'mypy'],
                ['scripts/run_tests.py'],
            ],
        )
        self.assertTrue(all(command[0] == sys.executable for command, _ in calls))
        self.assertTrue(all(Path(cwd) == ROOT for _, cwd in calls))

    def test_first_failure_stops_and_its_code_is_returned(self):
        for failing in range(4):
            with self.subTest(failing=failing):
                codes = [0, 0, 0, 0]
                codes[failing] = 7
                code, calls = self.run_main(codes)
                self.assertEqual(code, 7)
                self.assertEqual(len(calls), failing + 1)

    def test_filters_go_only_to_the_test_runner(self):
        code, calls = self.run_main([0, 0, 0, 0], ['test_config'])
        self.assertEqual(code, 0)
        self.assertEqual(calls[-1][0][1:], ['scripts/run_tests.py', 'test_config'])
        self.assertNotIn('test_config', calls[0][0])

    def test_no_step_fixes_or_formats_files(self):
        for _, command in check.commands():
            self.assertNotIn('--fix', command)
            if 'format' in command:
                self.assertIn('--check', command)


if __name__ == '__main__':
    unittest.main()
