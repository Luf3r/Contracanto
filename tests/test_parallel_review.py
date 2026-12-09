"""Revisão do lote em paralelo e integração na ordem das implementações."""

import json
import subprocess
import sys
import threading
import time
from unittest.mock import patch

import support

from contracanto import agents, config, gitops, runner, state
from contracanto.errors import RunCancelled


class ParallelReviewTests(support.RepositoryTestCase):
    def test_reviews_run_together_and_integration_follows_implementation_order(self):
        with self.repository() as (root, store, base, task, git):
            tasks = [dict(task, id=tid, files=[f'{tid}.txt']) for tid in ('A', 'B')]
            both_reviewing = threading.Barrier(2, timeout=60)
            original_review = agents.review
            integrated = []
            original_integrate = runner.integrate

            def agent(prompt, wt, stop=None):
                data = json.loads(prompt.rsplit('\n', 1)[1])
                (wt / data['task']['files'][0]).write_text(data['task']['id'])
                return 'done'

            def review(*args):
                # Uma revisão serial nunca teria duas chamadas simultâneas aqui.
                both_reviewing.wait()
                return original_review(*args)

            def record(ctx, artifact, *args):
                integrated.append(artifact.task['id'])
                return original_integrate(ctx, artifact, *args)

            with (
                patch.object(agents, 'run_agy', side_effect=agent),
                patch.object(agents, 'review', side_effect=review),
                patch.object(runner, 'integrate', side_effect=record),
                patch.object(runner.concurrent.futures, 'as_completed', side_effect=iter),
            ):
                states = runner.execute(self.ws, {'tasks': tasks}, 2, 0, [sys.executable, '-c', 'pass'])
            self.assertEqual(states, {'A': 'approved', 'B': 'approved'})
            self.assertEqual(integrated, ['A', 'B'])
            self.assertEqual((root / 'A.txt').read_text(), 'A')
            self.assertEqual((root / 'B.txt').read_text(), 'B')

    def test_recovery_during_one_review_blocks_every_integration(self):
        with self.repository() as (root, store, base, task, git):
            tasks = [dict(task, id=tid, files=[f'{tid}.txt']) for tid in ('A', 'B')]

            def agent(prompt, wt, stop=None):
                data = json.loads(prompt.rsplit('\n', 1)[1])
                (wt / data['task']['files'][0]).write_text('x')
                return 'done'

            def review(artifact, *args):
                if artifact.task['id'] == 'A':
                    raise support.errors.RecoveryRequired('test process still alive')
                return True, 'APPROVED'

            with patch.object(agents, 'run_agy', side_effect=agent), patch.object(agents, 'review', side_effect=review):
                states = runner.execute(self.ws, {'tasks': tasks}, 2, 0, [sys.executable, '-c', 'pass'])
            self.assertEqual(states, {'A': 'failed', 'B': 'blocked'})
            status = support.read_status(self.ws)
            self.assertTrue(status['recovery_required'])
            self.assertIn('still alive', status['details']['A']['error'])
            self.assertEqual(git('rev-parse', 'HEAD').stdout.strip(), base)
            self.assertTrue((store / 'run.lock').exists())


class TestConcurrencyTests(support.RepositoryTestCase):
    """CONTRACANTO_TEST_CONCURRENCY limita os comandos de testes simultâneos da execução."""

    def agent(self, prompt, wt, stop=None):
        data = json.loads(prompt.rsplit('\n', 1)[1])
        (wt / data['task']['files'][0]).write_text(data['task']['id'])
        return 'done'

    def test_never_more_tests_at_once_than_the_limit(self):
        with self.repository() as (root, store, base, task, git):
            tasks = [dict(task, id=tid, files=[f'{tid}.txt']) for tid in 'ABCD']
            lock = threading.Lock()
            running = [0]
            peak = [0]
            calls = []

            def run_tests(command, wt, head, *args, **kwargs):
                with lock:
                    running[0] += 1
                    peak[0] = max(peak[0], running[0])
                    calls.append(kwargs.get('timeout'))
                time.sleep(0.2)
                with lock:
                    running[0] -= 1
                return subprocess.CompletedProcess(command, 0, '', '')

            with (
                patch.object(config, 'TEST_CONCURRENCY', 2),
                patch.object(agents, 'run_agy', side_effect=self.agent),
                patch.object(gitops, 'run_tests', side_effect=run_tests),
            ):
                states = runner.execute(self.ws, {'tasks': tasks}, 4, 0, [sys.executable, '-c', 'pass'])
            self.assertEqual(states, dict.fromkeys('ABCD', 'approved'))
            # A base uma vez, cada worktree e cada integração.
            self.assertEqual(len(calls), 9)
            self.assertLessEqual(peak[0], 2)
            # O tempo limite do comando é o próprio, sem desconto da espera na fila.
            self.assertEqual(set(calls), {None})

    def test_slot_is_taken_before_the_test_starts(self):
        events = []

        class Slots(threading.BoundedSemaphore):
            def acquire(self, blocking=True, timeout=None):
                events.append('vaga')
                return super().acquire(blocking, timeout)

            def release(self, n=1):
                events.append('liberada')
                super().release(n)

        artifact = agents.Artifact(task=support.task('A'), worktree='wt', report='feito', commit='c')

        def run_tests(*args, **kwargs):
            events.append('teste')
            return subprocess.CompletedProcess([], 0, '', '')

        def git(*args, output='text', **kwargs):
            return subprocess.CompletedProcess(args, 0, b'diff' if output == 'binary' else 'resumo', '')

        answer = subprocess.CompletedProcess([], 0, json.dumps({'result': '{"verdict": "APPROVED"}'}), '')
        with (
            patch.object(gitops, 'head', return_value='c'),
            patch.object(gitops, 'run_tests', side_effect=run_tests),
            patch.object(gitops, 'git', side_effect=git),
            patch.object(agents.process, 'run', return_value=answer),
        ):
            approved, _ = agents.review(artifact, ['testes'], None, Slots(1))
        self.assertTrue(approved)
        self.assertEqual(events, ['vaga', 'teste', 'liberada'])

    def test_stop_while_waiting_cancels_the_task_without_running_tests(self):
        with self.repository() as (root, store, base, task, git):
            ws = self.ws

            class Taken:
                """Fila sem vaga: a primeira espera pede a parada da execução."""

                def __init__(self, value):
                    pass

                def acquire(self, blocking=True, timeout=None):
                    ws.stop_file(ws.latest_run_id()).touch()
                    return False

                def release(self):
                    raise AssertionError('nenhuma vaga foi ocupada')

            ran = []
            with (
                patch.object(config, 'TEST_CONCURRENCY', 1),
                patch.object(state.threading, 'BoundedSemaphore', Taken),
                patch.object(gitops, 'run_tests', side_effect=lambda *args, **kwargs: ran.append(args)),
                patch.object(agents, 'run_agy', side_effect=self.agent),
                self.assertRaises(RunCancelled),
            ):
                runner.execute(ws, {'tasks': [task]}, 1, 0, [sys.executable, '-c', 'pass'])
            self.assertEqual(ran, [])
            self.assertEqual(support.read_status(ws)['statuses'], {'A': 'cancelled'})
