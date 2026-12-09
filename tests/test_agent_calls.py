"""Chamadas ao executor: novas tentativas, preparação do worktree, conferência dos comandos e commit."""

import json
import os
import subprocess
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import support

from contracanto import agents, config, errors, gitops, runner, server
from contracanto import process as proc
from contracanto import state as st

PASS = [sys.executable, '-c', 'pass']
ROOT = Path(__file__).resolve().parent.parent


class ImplementationRetryTests(support.RepositoryTestCase):
    def flaky_agent(self, failures):
        calls = []

        def agent(prompt, wt, stop=None):
            calls.append(wt)
            if len(calls) <= failures:
                raise RuntimeError('agy exited 1: falha passageira')
            (wt / 'allowed.txt').write_text('ok')
            return 'done'

        return agent, calls

    def test_transient_failure_is_retried_in_the_same_worktree(self):
        with self.repository() as (root, store, base, task, git):
            agent, calls = self.flaky_agent(1)
            with patch.object(agents, 'run_agy', side_effect=agent):
                states = runner.execute(self.ws, {'tasks': [task]}, 1, 0, PASS)
            self.assertEqual(states, {'A': 'approved'})
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0], calls[1])

    def test_failure_beyond_the_limit_fails_the_task(self):
        with self.repository() as (root, store, base, task, git):
            agent, calls = self.flaky_agent(5)
            with patch.object(agents, 'run_agy', side_effect=agent):
                states = runner.execute(self.ws, {'tasks': [task]}, 1, 0, PASS)
            self.assertEqual(states, {'A': 'failed'})
            self.assertEqual(len(calls), config.AGENT_RETRIES + 1)
            self.assertIn('falha passageira', support.read_status(self.ws)['details']['A']['error'])

    def test_report_of_an_executor_that_changed_nothing_reaches_the_status(self):
        with self.repository() as (root, store, base, task, git):
            with patch.object(agents, 'run_agy', return_value='Conflito de escopo: falta app.py em files'):
                states = runner.execute(self.ws, {'tasks': [task]}, 1, 0, PASS)
            self.assertEqual(states, {'A': 'failed'})
            error = support.read_status(self.ws)['details']['A']['error']
            self.assertIn('não alterou arquivos', error)
            self.assertIn('falta app.py em files', error)

    def test_uncertain_state_is_never_retried(self):
        with self.repository() as (root, store, base, task, git):
            calls = []

            def agent(prompt, wt, stop=None):
                calls.append(wt)
                raise support.errors.RecoveryRequired('processo ainda ativo')

            with patch.object(agents, 'run_agy', side_effect=agent):
                states = runner.execute(self.ws, {'tasks': [task]}, 1, 0, PASS)
            self.assertEqual(states, {'A': 'failed'})
            self.assertEqual(len(calls), 1)
            self.assertTrue(support.read_status(self.ws)['recovery_required'])


class RepairRetryTests(support.RepositoryTestCase):
    def test_failed_repair_call_is_retried(self):
        with self.repository() as (root, store, base, task, git):
            calls = []

            def agent(prompt, wt, stop=None):
                calls.append('review' in json.loads(prompt.rsplit('\n', 1)[1]))
                if len(calls) == 2:
                    raise RuntimeError('agy exited 1: falha passageira')
                (wt / 'allowed.txt').write_text(str(len(calls)))
                return 'done'

            verdicts = iter([(False, 'REJECTED\n- falta algo'), (True, 'APPROVED')])
            with (
                patch.object(agents, 'run_agy', side_effect=agent),
                patch.object(agents, 'review', side_effect=lambda *args: next(verdicts)),
            ):
                states = runner.execute(self.ws, {'tasks': [task]}, 1, 1, PASS)
            self.assertEqual(states, {'A': 'approved'})
            # Implementação, correção que falhou e correção repetida.
            self.assertEqual(len(calls), 3)
            self.assertEqual((root / 'allowed.txt').read_text(), '3')


class SetupCommandTests(support.RepositoryTestCase):
    def test_setup_runs_in_the_worktree_before_the_implementation(self):
        with self.repository() as (root, store, base, task, git):
            seen = []
            original = agents.run_agy

            def agent(prompt, wt, stop=None):
                seen.append((wt / '.agent-runs' / 'dependency').read_text())
                return original(prompt, wt, stop)

            code = "import os; os.makedirs('.agent-runs', exist_ok=True); open('.agent-runs/dependency', 'w').write('installed')"
            with patch.object(agents, 'run_agy', side_effect=agent):
                states = runner.execute(self.ws, {'tasks': [task]}, 1, 0, PASS, setup=[sys.executable, '-c', code])
            self.assertEqual(states, {'A': 'approved'})
            self.assertEqual(seen, ['installed'])

    def test_setup_that_fails_or_dirties_the_worktree_fails_the_task(self):
        cases = {
            'import sys; sys.exit(4)': 'código 4',
            "open('stray.txt', 'w').write('x')": 'stray.txt',
        }
        for code, expected in cases.items():
            with self.subTest(code=code), self.repository() as (root, store, base, task, git):
                states = runner.execute(self.ws, {'tasks': [task]}, 1, 0, PASS, setup=[sys.executable, '-c', code])
                self.assertEqual(states, {'A': 'failed'})
                self.assertIn(expected, support.read_status(self.ws)['details']['A']['error'])

    def test_mcp_forwards_the_setup_command(self):
        plan = json.dumps({'tasks': [support.task('A')]})
        _, test, setup = server._parse_submission(plan, 1, 0, '["pytest"]', '["npm", "ci"]')
        self.assertEqual((test, setup), (['pytest'], ['npm', 'ci']))
        self.assertIsNone(server._parse_submission(plan, 1, 0, '["pytest"]')[2])
        with self.assertRaisesRegex(ValueError, 'setup_command_json'):
            server._parse_submission(plan, 1, 0, '["pytest"]', '"npm ci"')
        with support.temp_dir() as directory:
            ws = st.Workspace.for_root(directory)
            argv = server.worker_argv(ws, 'a' * 64, 'token', 1, 0, False, ['pytest'], setup)
            self.assertEqual(json.loads(argv[argv.index('--setup-json') + 1]), ['npm', 'ci'])
            self.assertLess(argv.index('--setup-json'), argv.index('--test'))


class CommandPreflightTests(support.RepositoryTestCase):
    def test_missing_test_or_setup_command_fails_before_any_agent_call(self):
        cases = {
            'Comando de testes': dict(tests=['comando-que-nao-existe']),
            'Comando de preparação': dict(setup=['x-nao-existe']),
        }
        for label, options in cases.items():
            with self.subTest(label=label), self.repository() as (root, store, base, task, git):
                called: list[str] = []
                arguments = dict(tests=PASS, setup=None) | options
                with (
                    patch.object(
                        runner.shutil, 'which', side_effect=lambda name: name if name in ('agy', 'claude') else None
                    ),
                    patch.object(agents, 'run_agy', side_effect=called.append),
                    self.assertRaisesRegex(RuntimeError, label + ' não encontrado'),
                ):
                    runner.execute(self.ws, {'tasks': [task]}, 1, 0, arguments['tests'], setup=arguments['setup'])
                self.assertEqual(called, [])
                self.assertFalse((store / 'run.lock').exists())

    def test_command_inside_the_repository_is_accepted(self):
        with self.repository() as (root, store, base, task, git):
            (root / 'check.cmd').write_text('')
            with patch.object(runner.shutil, 'which', return_value=None):
                self.assertEqual(runner.resolve_command(['check.cmd', '-x'], root, 'Comando'), ['check.cmd', '-x'])

    @unittest.skipUnless(os.name == 'nt', 'Só o Windows precisa do caminho completo de um .cmd')
    def test_windows_script_found_in_path_is_replaced_by_its_full_path(self):
        with support.temp_dir() as directory:
            script = directory / 'ferramenta.cmd'
            script.write_text('@exit /b 0\n')
            with patch.dict(os.environ, {'PATH': str(directory) + os.pathsep + os.environ['PATH']}):
                resolved = runner.resolve_command(['ferramenta', 'ci'], directory, 'Comando')
            self.assertEqual(Path(resolved[0]).resolve(), script.resolve())
            self.assertEqual(resolved[1:], ['ci'])
            self.assertEqual(proc.run(resolved, cwd=directory).returncode, 0)


SECRET = 'valor-secreto-que-nunca-sai'


class SecretEnvTests(unittest.TestCase):
    """CONTRACANTO_SECRET_ENV tira as variáveis do ambiente dos agentes, e só deles."""

    def setUp(self):
        for patcher in (
            patch.dict(os.environ, {'ROBLOX_API_KEY': SECRET, 'OUTRA': 'fica'}),
            patch.object(config, 'SECRET_ENV', ('ROBLOX_API_KEY',)),
            patch.object(agents, '_models', None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def captured_env(self, call):
        """Ambiente que `call` passaria ao Popen; o Popen simulado recusa o comando em seguida."""
        seen = []

        def popen(args, **kwargs):
            seen.append(kwargs['env'])
            raise FileNotFoundError(args[0])

        with patch.object(proc.subprocess, 'Popen', side_effect=popen):
            try:
                call()
            except (OSError, RuntimeError):
                pass
        self.assertEqual(len(seen), 1)
        return seen[0]

    def assert_removed(self, env):
        self.assertNotIn('ROBLOX_API_KEY', env)
        self.assertNotIn(SECRET, env.values())
        self.assertEqual(env['OUTRA'], 'fica')

    def test_executors_and_model_listing_do_not_receive_the_secret(self):
        with support.temp_dir() as directory, patch.object(config, 'AGENT_IDLE_TIMEOUT', 0):
            self.assert_removed(self.captured_env(lambda: agents.run_agy('pedido', directory)))
            self.assert_removed(self.captured_env(lambda: agents.run_codex('pedido', directory)))
        with patch.object(config, 'AGENT_MODEL', 'modelo'), patch.object(config, 'EXECUTOR', 'agy'):
            self.assert_removed(self.captured_env(agents.check_model))

    def test_reviewer_does_not_receive_the_secret(self):
        artifact = agents.Artifact(task=support.task('A'), worktree='wt', report='feito', commit='c')
        passed = subprocess.CompletedProcess([], 0, 'ok', '')

        def git(*args, output='text', **kwargs):
            return subprocess.CompletedProcess(args, 0, b'diff' if output == 'binary' else 'resumo', '')

        with (
            patch.object(gitops, 'head', return_value='c'),
            patch.object(gitops, 'run_tests', return_value=passed),
            patch.object(gitops, 'git', side_effect=git),
        ):
            self.assert_removed(self.captured_env(lambda: agents.review(artifact, ['testes'])))

    def test_test_and_setup_commands_keep_the_full_environment(self):
        with patch.object(gitops, 'check_revision', return_value='refs/heads/main'):
            env = self.captured_env(lambda: gitops.run_tests(['testes'], 'wt', 'c'))
        self.assertEqual(env['ROBLOX_API_KEY'], SECRET)
        ctx = types.SimpleNamespace(setup=['preparar'], stop=None)
        env = self.captured_env(lambda: agents.prepare_worktree(ctx, Path('wt'), 'c', 'refs/heads/b'))  # type: ignore[arg-type]
        self.assertEqual(env['ROBLOX_API_KEY'], SECRET)

    def test_removal_comes_after_the_overrides(self):
        env = proc.command_env({'ROBLOX_API_KEY': 'outro', 'NOVA': '1'}, ['ROBLOX_API_KEY'])
        self.assertNotIn('ROBLOX_API_KEY', env)
        self.assertEqual(env['NOVA'], '1')

    @unittest.skipUnless(sys.platform == 'win32', 'Só o Windows ignora maiúsculas nos nomes')
    def test_windows_names_are_removed_regardless_of_case(self):
        env = proc.command_env({'roblox_api_key': 'x'}, ['Roblox_Api_Key'])
        self.assertFalse(any(name.upper() == 'ROBLOX_API_KEY' for name in env))


class PlaytestCallTests(unittest.TestCase):
    """agents.playtest: linha de comando restrita, ambiente sem segredos e categorias da resposta."""

    def setUp(self):
        for patcher in (
            patch.object(config, 'PLAYTEST_MCP_CONFIG', 'studio.json'),
            patch.object(config, 'PLAYTEST_TOOLS', ('mcp__Roblox_Studio__start_stop_play',)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.task = dict(support.task('A'), playtest=['abrir o baú'])

    def call(self, answer, returncode=0):
        seen: dict = {}

        def command(args, **kwargs):
            seen.update(args=args, **kwargs)
            if returncode:
                raise RuntimeError(f'claude exited {returncode}: falhou')
            return subprocess.CompletedProcess(args, 0, json.dumps({'result': answer}), '')

        with patch.object(proc, 'run', side_effect=command):
            try:
                outcome: str | RuntimeError = agents.playtest(self.task, 'abc123')  # type: ignore[arg-type]
            except RuntimeError as error:
                outcome = error
        return outcome, seen

    def test_command_line_has_only_the_studio_server_and_the_allowed_tools(self):
        outcome, seen = self.call(json.dumps({'verdict': 'APPROVED', 'summary': 'baú abriu'}))
        self.assertIn('baú abriu', outcome)
        args = seen['args']
        self.assertIn('--strict-mcp-config', args)
        self.assertEqual(Path(args[args.index('--mcp-config') + 1]), Path('studio.json').resolve())
        self.assertEqual(args[args.index('--allowedTools') + 1], 'mcp__Roblox_Studio__start_stop_play')
        self.assertEqual(args[args.index('--tools') + 1], '')
        self.assertNotIn('--dangerously-skip-permissions', args)
        self.assertEqual(seen['env_remove'], config.SECRET_ENV)
        payload = json.loads(seen['input_data'].rsplit('\n', 1)[1])
        self.assertEqual((payload['playtest'], payload['commit']), (['abrir o baú'], 'abc123'))
        self.assertNotEqual(Path(seen['cwd']).resolve(), Path.cwd().resolve())

    def test_environment_respects_secret_env(self):
        with (
            patch.dict(os.environ, {'ROBLOX_API_KEY': SECRET}),
            patch.object(config, 'SECRET_ENV', ('ROBLOX_API_KEY',)),
        ):
            env = SecretEnvTests.captured_env(self, lambda: agents.playtest(self.task, 'c'))  # type: ignore[arg-type]
        self.assertNotIn('ROBLOX_API_KEY', env)

    def test_rejection_and_unreadable_answers_have_their_categories(self):
        cases = {
            json.dumps({'verdict': 'REJECTED', 'problems': ['moedas não subiram']}): 'playtest_rejected',
            'joguei e deu certo': 'playtest_error',
            json.dumps({'verdict': 'TALVEZ'}): 'playtest_rejected',
        }
        for answer, category in cases.items():
            with self.subTest(answer=answer):
                outcome, _ = self.call(answer)
                self.assertIsInstance(outcome, RuntimeError)
                self.assertEqual(errors.failure_category(outcome), category)
        outcome, _ = self.call('', returncode=1)
        self.assertEqual(errors.failure_category(outcome), 'playtest_error')

    def test_guide_is_shipped_with_the_package(self):
        self.assertIn('"playtester.md"', (ROOT / 'pyproject.toml').read_text(encoding='utf-8'))
        self.assertIn('Nunca altere o jogo', agents.PLAYTEST_PROMPT)


class CommitMessageTests(unittest.TestCase):
    def test_subject_carries_the_description_within_the_limit(self):
        with support.temp_workspace() as ws:
            ctx = support.context(ws, 'a' * 64)
            long_task = support.task('T1')
            long_task['description'] = 'Criar   o endpoint\nde saúde ' + 'x' * 200
            subject, _, body = agents.commit_message(ctx, long_task).partition('\n\n')
            self.assertTrue(subject.startswith('T1: Criar o endpoint de saúde x'))
            self.assertEqual(len(subject), agents.COMMIT_SUBJECT_LENGTH)
            self.assertTrue(subject.endswith('…'))
            self.assertIn('aaaaaaaaaaaa', body)


class PinnedSetupTests(support.RepositoryTestCase):
    def test_worker_runs_the_pinned_setup_when_none_is_supplied(self):
        with self.repository() as (root, store, base, task, git):
            code = "import os; os.makedirs('.agent-runs', exist_ok=True); open('.agent-runs/dependency', 'w').write('installed')"
            seen = []
            original = agents.run_agy

            def agent(prompt, wt, stop=None):
                seen.append((wt / '.agent-runs' / 'dependency').exists())
                return original(prompt, wt, stop)

            with (
                patch.object(config, 'SETUP_COMMAND', [sys.executable, '-c', code]),
                patch.object(agents, 'run_agy', side_effect=agent),
            ):
                states = runner.execute(self.ws, {'tasks': [task]}, 1, 0, PASS)
            self.assertEqual(states, {'A': 'approved'})
            self.assertEqual(seen, [True])
