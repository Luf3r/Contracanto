"""Integração, rollback e recuperação, com Git real, modelos simulados e falhas Git injetadas."""

import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import support

from contracanto import agents, config, errors, gitops, maintenance, runner
from contracanto import process as proc
from contracanto import state as st


class IntegrationGateTests(support.RepositoryTestCase):
    def test_failed_approval_write_preserves_integrated_sha_and_lock(self):
        for persistent in (False, True):
            with self.subTest(persistent=persistent), self.repository() as (root, store, base, task, git):
                original_write = st.write_json
                failed = False

                def write(path, value):
                    nonlocal failed
                    if value.get('statuses', {}).get('A') == 'approved' and (persistent or not failed):
                        failed = True
                        raise OSError('approval write failed')
                    original_write(path, value)

                second = dict(task, id='B', files=['b.txt'])
                with (
                    patch.object(st, 'write_json', side_effect=write),
                    self.assertRaises((errors.RecoveryRequired, OSError)),
                ):
                    runner.execute(self.ws, {'tasks': [task, second]}, 1, 0, [sys.executable, '-c', 'pass'])
                self.assertTrue(failed)
                self.assertTrue((store / 'run.lock').exists())
                state = support.read_status(self.ws)
                self.assertEqual(state['details']['A']['integrated_commit'], git('rev-parse', 'HEAD').stdout.strip())
                if not persistent:
                    self.assertTrue(state['recovery_required'])
                    self.assertEqual(state['statuses'], {'A': 'approved', 'B': 'blocked'})
                self.assertFalse((root / 'b.txt').exists())

    def test_revert_preserves_ignored_file_created_by_integration_tests(self):
        with self.repository() as (root, store, base, task, git):
            (root / '.gitignore').write_text('.agent-runs/\noutside.txt\n')
            git('add', '.gitignore')
            git('commit', '-m', 'Ignore untracked copies')
            task['files'] = ['outside.txt']

            def agent(prompt, wt, stop=None):
                (wt / 'outside.txt').unlink()
                return 'deleted tracked file'

            code = (
                'from pathlib import Path\n'
                "if Path('.agent-runs').is_dir():\n"
                " Path('outside.txt').write_bytes(b'local diagnostic')\n"
                ' raise SystemExit(1)'
            )
            with patch.object(agents, 'run_agy', side_effect=agent):
                result = runner.execute(self.ws, {'tasks': [task]}, 1, 0, [sys.executable, '-c', code])
            self.assertEqual(result, {'A': 'failed'})
            self.assertEqual((root / 'outside.txt').read_bytes(), b'local diagnostic')
            self.assertTrue((store / 'run.lock').exists())
            self.assertTrue(support.read_status(self.ws)['recovery_required'])

    def test_interrupt_after_successful_pick_keeps_unverified_commit_reserved(self):
        with self.repository() as (root, store, base, task, git):

            class InterruptedResult:
                @property
                def returncode(self):
                    raise KeyboardInterrupt

            def interrupt_after_pick(*args, **kwargs):
                result = git(*args, **kwargs)
                if args[0] == 'cherry-pick' and result.returncode == 0:
                    return InterruptedResult()
                return result

            with patch.object(gitops, 'git', side_effect=interrupt_after_pick):
                try:
                    runner.execute(self.ws, {'tasks': [task]}, 1, 0, [sys.executable, '-c', 'pass'])
                except (KeyboardInterrupt, errors.RecoveryRequired):
                    pass
            self.assertNotEqual(git('rev-parse', 'HEAD').stdout.strip(), base)
            self.assertTrue((store / 'run.lock').exists())
            state = support.read_status(self.ws)
            self.assertTrue(state['recovery_required'])
            self.assertNotIn('approved', state['statuses'].values())

    def test_last_worker_failure_checks_target_before_release(self):
        with self.repository() as (root, store, base, task, git):

            def switch_and_fail(*args):
                git('switch', '-c', 'release')
                raise RuntimeError('executor failed')

            with (
                patch.object(agents, 'run_agy', side_effect=switch_and_fail),
                patch.object(agents.config, 'AGENT_RETRIES', 0),
            ):
                try:
                    runner.execute(self.ws, {'tasks': [task]}, 1, 0, ['test'])
                except errors.RecoveryRequired:
                    pass
            self.assertTrue((store / 'run.lock').exists())
            state = support.read_status(self.ws)
            self.assertTrue(state['recovery_required'])
            self.assertEqual(state['statuses'], {'A': 'failed'})
            self.assertEqual(state['details']['A']['error'], 'executor failed')

    def test_pending_merge_after_integration_requires_recovery(self):
        with self.repository() as (root, store, base, task, git):
            git('switch', '-c', 'side')
            git('commit', '--allow-empty', '-m', 'parallel history')
            git('switch', 'main')
            code = (
                'from pathlib import Path\nimport subprocess\n'
                "if Path('.agent-runs').exists():\n"
                " subprocess.run(['git','merge','--no-ff','--no-commit','side'],check=True)"
            )
            result = runner.execute(self.ws, {'tasks': [task]}, 1, 0, [sys.executable, '-c', code])
            self.assertEqual(result, {'A': 'failed'})
            self.assertTrue((store / 'run.lock').exists())
            self.assertTrue(support.read_status(self.ws)['recovery_required'])
            self.assertEqual(git('rev-parse', 'MERGE_HEAD').stdout, git('rev-parse', 'side').stdout)

    def test_tests_cannot_replace_head_even_with_clean_working_tree(self):
        with self.repository() as (root, store, base, task, git):
            command = [
                sys.executable,
                '-c',
                "import subprocess; subprocess.run(['git','commit','--allow-empty','-m','unexpected'],check=True)",
            ]
            with self.assertRaises(RuntimeError):
                gitops.run_tests(command, root, base)
            self.assertEqual(git('status', '--porcelain').stdout, '')

    def test_integration_tests_that_modify_files_require_manual_recovery(self):
        for exit_code in (0, 1, 'timeout'):
            with (
                self.subTest(exit_code=exit_code),
                self.repository(mutate_tests='main', test_exit=exit_code) as (root, store, base, task, git),
            ):
                states = runner.execute(self.ws, {'tasks': [task]}, 1, 0, [sys.executable, '-c', 'pass'])
                self.assertEqual(states, {'A': 'failed'})
                self.assertTrue((store / 'run.lock').exists())
                self.assertTrue(support.read_status(self.ws)['recovery_required'])
                self.assertEqual((root / 'outside.txt').read_text(), 'changed by tests\n')
                with self.assertRaises(RuntimeError):
                    st.reserve_run(self.ws)

    def test_git_inspection_failure_after_tests_preserves_history_and_reservation(self):
        # Com e sem um commit criado pelos próprios testes de integração.
        for commits in (True, False):
            for exit_code in (0, 1):
                with (
                    self.subTest(commits=commits, exit_code=exit_code),
                    self.repository() as (root, store, base, task, git),
                ):
                    marker = store / 'test-mutated-repository'
                    code = (
                        'from pathlib import Path\nimport subprocess, sys\n'
                        "if Path('.agent-runs').exists():\n"
                        " Path('outside.txt').write_text('changed by integration tests\\n')\n"
                        + (
                            " subprocess.run(['git','add','outside.txt'],check=True)\n"
                            " subprocess.run(['git','commit','-m','test commit'],check=True)\n"
                            if commits
                            else ''
                        )
                        + " Path('.agent-runs/test-mutated-repository').write_text('ready')\n"
                        + f' sys.exit({exit_code})\n'
                    )
                    failed = False

                    def unreliable_git(*args, **kwargs):
                        nonlocal failed
                        if args[0] == 'status' and marker.exists() and not failed:
                            failed = True
                            raise RuntimeError('Git inspection unavailable')
                        return git(*args, **kwargs)

                    second = dict(task, id='B', files=['another.txt'])
                    with patch.object(gitops, 'git', side_effect=unreliable_git):
                        states = runner.execute(self.ws, {'tasks': [task, second]}, 1, 0, [sys.executable, '-c', code])
                    self.assertTrue(failed, 'The intended Git read must have failed')
                    self.assertEqual(states, {'A': 'failed', 'B': 'blocked'})
                    self.assertTrue((store / 'run.lock').exists())
                    self.assertTrue(support.read_status(self.ws)['recovery_required'])
                    self.assertEqual((root / 'outside.txt').read_text(), 'changed by integration tests\n')
                    self.assertNotIn('Revert', git('log', '--format=%s').stdout)
                    with self.assertRaises(RuntimeError):
                        st.reserve_run(self.ws)

    def test_unreadable_head_after_cherry_pick_requires_manual_recovery(self):
        with self.repository() as (root, store, base, task, git):
            applied = False

            def unreliable_git(*args, **kwargs):
                nonlocal applied
                if applied and args == ('rev-parse', 'HEAD'):
                    raise RuntimeError('Integrated HEAD unavailable')
                result = git(*args, **kwargs)
                if args[0] == 'cherry-pick' and result.returncode == 0:
                    applied = True
                return result

            with patch.object(gitops, 'git', side_effect=unreliable_git):
                states = runner.execute(self.ws, {'tasks': [task]}, 1, 0, [sys.executable, '-c', 'pass'])
            self.assertEqual(states, {'A': 'failed'})
            self.assertTrue((store / 'run.lock').exists())
            self.assertTrue(support.read_status(self.ws)['recovery_required'])
            self.assertTrue((root / 'allowed.txt').exists())
            self.assertNotIn('Revert', git('log', '--format=%s').stdout)

    def test_branch_change_during_review_blocks_integration(self):
        for switch in (('switch', '-c', 'unrelated'), ('switch', '--detach')):
            with self.subTest(switch=switch), self.repository() as (root, store, base, task, git):
                original_review = agents.review

                def switched_review(*args):
                    result = original_review(*args)
                    git(*switch)
                    return result

                second = dict(task, id='B', files=['another.txt'])
                with patch.object(agents, 'review', side_effect=switched_review):
                    states = runner.execute(self.ws, {'tasks': [task, second]}, 1, 0, [sys.executable, '-c', 'pass'])
                self.assertEqual(states, {'A': 'failed', 'B': 'blocked'})
                self.assertEqual(git('rev-parse', 'HEAD').stdout.strip(), base)
                self.assertEqual(git('rev-parse', 'main').stdout.strip(), base)
                self.assertTrue((store / 'run.lock').exists())
                self.assertTrue(support.read_status(self.ws)['recovery_required'])

    def test_tests_cannot_switch_branch_at_the_same_commit(self):
        with self.repository() as (root, store, base, task, git):
            command = [
                sys.executable,
                '-c',
                "import subprocess; subprocess.run(['git','switch','-c','changed-by-tests'],check=True)",
            ]
            with self.assertRaises(RuntimeError):
                gitops.run_tests(command, root, base)
            self.assertEqual(git('rev-parse', 'HEAD').stdout.strip(), base)
            self.assertEqual(git('branch', '--show-current').stdout.strip(), 'changed-by-tests')

    def test_integration_branch_change_never_reverts_or_releases_reservation(self):
        for outcome in (0, 1, 'timeout', 'interrupt'):
            with self.subTest(outcome=outcome), self.repository() as (root, store, base, task, git):
                original_cmd = proc.run
                code = (
                    'from pathlib import Path\nimport subprocess,sys\n'
                    "if Path('.agent-runs').exists():\n"
                    " subprocess.run(['git','switch','-c','changed-by-tests'],check=True)\n"
                    f' sys.exit({outcome if isinstance(outcome, int) else 0})\n'
                )

                def command(args, **kwargs):
                    result = original_cmd(args, **kwargs)
                    if args[0] == sys.executable and Path(kwargs['cwd']) == root:
                        if outcome == 'timeout':
                            raise subprocess.TimeoutExpired(args, 600)
                        if outcome == 'interrupt':
                            raise KeyboardInterrupt
                    return result

                second = dict(task, id='B', files=['another.txt'])
                with patch.object(proc, 'run', side_effect=command):
                    try:
                        states = runner.execute(self.ws, {'tasks': [task, second]}, 1, 0, [sys.executable, '-c', code])
                    except KeyboardInterrupt:
                        self.fail('Branch change escaped without requiring recovery')
                self.assertEqual(states, {'A': 'failed', 'B': 'blocked'})
                self.assertTrue((store / 'run.lock').exists())
                self.assertTrue(support.read_status(self.ws)['recovery_required'])
                self.assertNotEqual(git('rev-parse', 'main').stdout.strip(), base)
                self.assertEqual(git('rev-parse', 'HEAD').stdout, git('rev-parse', 'main').stdout)
                self.assertNotIn('Revert', git('log', '--all', '--format=%s').stdout)
                with self.assertRaises(RuntimeError):
                    st.reserve_run(self.ws)

    def test_unreadable_branch_after_tests_requires_manual_recovery(self):
        with self.repository() as (root, store, base, task, git):
            marker = store / 'tests-finished'
            code = (
                'from pathlib import Path\n'
                "if Path('.agent-runs').exists(): Path('.agent-runs/tests-finished').touch()\n"
            )

            def unreliable_git(*args, **kwargs):
                if args[0] == 'status' and marker.exists():
                    return subprocess.CompletedProcess(args, 128, '', 'branch read failed')
                return git(*args, **kwargs)

            with patch.object(gitops, 'git', side_effect=unreliable_git):
                states = runner.execute(self.ws, {'tasks': [task]}, 1, 0, [sys.executable, '-c', code])
            self.assertEqual(states, {'A': 'failed'})
            self.assertTrue((store / 'run.lock').exists())
            self.assertTrue(support.read_status(self.ws)['recovery_required'])
            self.assertNotIn('Revert', git('log', '--format=%s').stdout)

    def test_branch_is_rechecked_before_rollback(self):
        with self.repository() as (root, store, base, task, git):
            original_tests = gitops.run_tests

            def switched_tests(command, wt, *args, **kwargs):
                result = original_tests(command, wt, *args, **kwargs)
                if wt == root:
                    git('switch', '-c', 'changed-before-revert')
                    return subprocess.CompletedProcess(command, 1, '', 'failed')
                return result

            with patch.object(gitops, 'run_tests', side_effect=switched_tests):
                states = runner.execute(self.ws, {'tasks': [task]}, 1, 0, [sys.executable, '-c', 'pass'])
            self.assertEqual(states, {'A': 'failed'})
            self.assertTrue((store / 'run.lock').exists())
            self.assertTrue(support.read_status(self.ws)['recovery_required'])
            self.assertNotIn('Revert', git('log', '--all', '--format=%s').stdout)

    def test_approved_worktree_is_removed_unless_kept(self):
        for keep in (False, True):
            with self.subTest(keep=keep), self.repository() as (root, store, base, task, git):
                states = runner.execute(
                    self.ws, {'tasks': [task]}, 1, 0, [sys.executable, '-c', 'pass'], keep_worktrees=keep
                )
                self.assertEqual(states, {'A': 'approved'})
                details = support.read_status(self.ws)['details']['A']
                self.assertEqual(Path(details['worktree']).exists(), keep)
                self.assertEqual(bool(git('branch', '--format=%(refname)', '--list', 'agent/*').stdout.strip()), keep)
                self.assertEqual(details.get('worktree_removed', False), not keep)
                self.assertNotIn('cleanup_error', details)
                self.assertEqual(git('status', '--porcelain').stdout, '')

    def test_failed_worktree_cleanup_does_not_fail_an_integrated_task(self):
        with self.repository() as (root, store, base, task, git):

            def locked_worktree(*args, **kwargs):
                if args[:2] == ('worktree', 'remove') and '--force' not in args:
                    raise RuntimeError('worktree in use')
                return git(*args, **kwargs)

            with patch.object(gitops, 'git', side_effect=locked_worktree):
                states = runner.execute(self.ws, {'tasks': [task]}, 1, 0, [sys.executable, '-c', 'pass'])
            self.assertEqual(states, {'A': 'approved'})
            state = support.read_status(self.ws)
            self.assertEqual(state['state'], 'completed')
            self.assertIn('worktree in use', state['details']['A']['cleanup_error'])
            self.assertTrue(Path(state['details']['A']['worktree']).exists())
            self.assertFalse((store / 'run.lock').exists())

    def test_detached_head_is_refused_before_any_agent_call(self):
        with self.repository() as (root, store, base, task, git):
            git('switch', '--detach')
            with (
                patch.object(agents, 'run_agy') as agent,
                self.assertRaisesRegex(RuntimeError, 'HEAD destacado'),
            ):
                runner.execute(self.ws, {'tasks': [task]}, 1, 0, [sys.executable, '-c', 'pass'])
            agent.assert_not_called()
            self.assertEqual(git('rev-parse', 'HEAD').stdout.strip(), base)
            self.assertFalse((store / 'run.lock').exists())

    def test_integration_branch_receives_the_commits_and_spares_the_current_one(self):
        for start in ((), ('switch', '--detach')):
            with self.subTest(start=start), self.repository() as (root, store, base, task, git):
                if start:
                    git(*start)
                states = runner.execute(
                    self.ws, {'tasks': [task]}, 1, 0, [sys.executable, '-c', 'pass'], branch='contracanto/lote'
                )
                self.assertEqual(states, {'A': 'approved'})
                self.assertEqual(git('branch', '--show-current').stdout.strip(), 'contracanto/lote')
                self.assertEqual(git('rev-parse', 'main').stdout.strip(), base)
                self.assertTrue((root / 'allowed.txt').exists())
                status = support.read_status(self.ws)
                self.assertEqual(status['target'], {'branch': 'refs/heads/contracanto/lote', 'base': base})
                self.assertFalse((store / 'run.lock').exists())

    def test_integration_branch_without_commits_is_dropped(self):
        for start in ((), ('switch', '--detach')):
            with self.subTest(start=start), self.repository() as (root, store, base, task, git):
                if start:
                    git(*start)
                with patch.object(agents, 'run_agy', side_effect=RuntimeError('executor failed')):
                    states = runner.execute(
                        self.ws, {'tasks': [task]}, 1, 0, [sys.executable, '-c', 'pass'], branch='contracanto/lote'
                    )
                self.assertEqual(states, {'A': 'failed'})
                self.assertEqual(git('branch', '--show-current').stdout.strip(), '' if start else 'main')
                self.assertEqual(git('rev-parse', 'HEAD').stdout.strip(), base)
                self.assertEqual(git('branch', '--list', 'contracanto/lote').stdout.strip(), '')
                self.assertTrue(support.read_status(self.ws)['target']['branch_removed'])
                self.assertFalse((store / 'run.lock').exists())

    def test_integration_branch_is_kept_when_recovery_is_required(self):
        with self.repository() as (root, store, base, task, git):
            with patch.object(agents, 'run_agy', side_effect=support.errors.RecoveryRequired('processo vivo')):
                runner.execute(self.ws, {'tasks': [task]}, 1, 0, [sys.executable, '-c', 'pass'], branch='lote')
            self.assertEqual(git('branch', '--show-current').stdout.strip(), 'lote')
            self.assertNotIn('branch_removed', support.read_status(self.ws)['target'])
            self.assertTrue((store / 'run.lock').exists())

    def test_invalid_or_existing_integration_branch_fails_the_preflight(self):
        for name, expected in (('nome inválido..', 'inválido'), ('main', 'já existe')):
            with self.subTest(name=name), self.repository() as (root, store, base, task, git):
                with patch.object(agents, 'run_agy') as agent, self.assertRaisesRegex(RuntimeError, expected):
                    runner.execute(self.ws, {'tasks': [task]}, 1, 0, [sys.executable, '-c', 'pass'], branch=name)
                agent.assert_not_called()
                self.assertEqual(git('branch', '--show-current').stdout.strip(), 'main')
                self.assertFalse((store / 'run.lock').exists())

    def test_subdirectory_of_a_repository_is_refused(self):
        with self.repository() as (root, store, base, task, git):
            (root / 'pacote').mkdir()
            (root / 'pacote' / '.gitignore').write_text('.agent-runs/\n')
            git('add', '.')
            git('commit', '-m', 'subdiretório')
            inner = st.Workspace.for_root(root / 'pacote')
            with patch.object(agents, 'run_agy') as agent, self.assertRaisesRegex(RuntimeError, 'subdiretório'):
                runner.execute(inner, {'tasks': [task]}, 1, 0, [sys.executable, '-c', 'pass'])
            agent.assert_not_called()
            self.assertFalse(inner.lock.exists())


class PlaytestPhaseTests(support.RepositoryTestCase):
    """Fase de playtest depois dos testes de integração."""

    def run_plan(self, playtest, enabled=True, steps=('abrir o baú',)):
        """Executa A (com playtest) e B em sequência; devolve o que o teste confere."""
        with self.repository() as (root, store, base, task, git):
            first = dict(task, files=['a.txt'])
            if steps:
                first['playtest'] = list(steps)
            second = dict(task, id='B', files=['b.txt'])
            # Fora da árvore rastreada: o registro de execuções é ignorado pelo Git.
            studio = store / 'studio.json'
            studio.write_text('{"mcpServers": {}}')

            def agent(prompt, wt, stop=None):
                (wt / ('a.txt' if 'wt-A' in str(wt) else 'b.txt')).write_text('x')
                return 'done'

            with (
                patch.object(config, 'PLAYTEST_MCP_CONFIG', str(studio) if enabled else ''),
                patch.object(config, 'PLAYTEST_SETTLE_SECONDS', 0.0),
                patch.object(agents, 'run_agy', side_effect=agent),
                patch.object(agents, 'playtest', side_effect=playtest) as called,
            ):
                states = runner.execute(self.ws, {'tasks': [first, second]}, 1, 0, [sys.executable, '-c', 'pass'])
            status = support.read_status(self.ws)
            resumable = None
            if not status['recovery_required'] and set(states.values()) != {'approved'}:
                resumable = [item['id'] for item in maintenance.resume_plan(self.ws)['tasks']]
            return dict(
                states=states,
                calls=called.call_count,
                files={name for name in ('a.txt', 'b.txt') if (root / name).exists()},
                status=status,
                resumable=resumable,
            )

    def test_rejection_reverts_the_task_and_the_next_one_integrates_without_it(self):
        def playtest(task, commit, stop=None):
            raise errors.tag(RuntimeError('Playtest reprovado:\nREJECTED\n- moedas não subiram'), 'playtest_rejected')

        result = self.run_plan(playtest)
        self.assertEqual(result['states'], {'A': 'failed', 'B': 'approved'})
        self.assertEqual(result['calls'], 1)
        self.assertEqual(result['files'], {'b.txt'})
        detail = result['status']['details']['A']
        self.assertEqual(detail['failure'], {'category': 'playtest_rejected', 'phase': 'playtest'})
        self.assertIn('moedas não subiram', detail['playtest'])
        self.assertIn('revert_commit', detail)
        self.assertFalse(result['status']['recovery_required'])
        # A retomada refaz só a tarefa revertida pelo playtest.
        self.assertEqual(result['resumable'], ['A'])

    def test_approval_records_the_verdict_and_shows_the_phase_while_running(self):
        seen = []

        def playtest(task, commit, stop=None):
            status = support.read_status(self.ws)
            seen.append((status['timings']['A'].get('current_phase'), commit))
            return 'APPROVED\nbaú abriu'

        result = self.run_plan(playtest)
        self.assertEqual(result['states'], {'A': 'approved', 'B': 'approved'})
        detail = result['status']['details']['A']
        self.assertEqual(seen, [('playtest', detail['integrated_commit'])])
        self.assertIn('baú abriu', detail['playtest'])
        timing = result['status']['timings']['A']
        self.assertNotIn('current_phase', timing)
        self.assertIn('playtest', timing['phases'])

    def test_disabled_phase_or_task_without_steps_never_plays(self):
        for options in (dict(enabled=False), dict(steps=())):
            with self.subTest(options=options):
                result = self.run_plan(lambda *args: 'APPROVED', **options)
                self.assertEqual(result['states'], {'A': 'approved', 'B': 'approved'})
                self.assertEqual(result['calls'], 0)

    def test_uncertain_end_of_the_playtest_requires_recovery(self):
        def playtest(task, commit, stop=None):
            raise errors.RecoveryRequired('Encerramento dos subprocessos não confirmado')

        result = self.run_plan(playtest)
        self.assertEqual(result['states'], {'A': 'failed', 'B': 'blocked'})
        self.assertTrue(result['status']['recovery_required'])
        self.assertEqual(result['files'], {'a.txt'})

    def test_unreadable_answer_reverts_as_playtest_error(self):
        def playtest(task, commit, stop=None):
            raise errors.tag(RuntimeError('Resposta do playtester sem veredito'), 'playtest_error')

        result = self.run_plan(playtest)
        self.assertEqual(result['states'], {'A': 'failed', 'B': 'approved'})
        self.assertEqual(result['status']['details']['A']['failure']['category'], 'playtest_error')
        self.assertEqual(result['files'], {'b.txt'})
