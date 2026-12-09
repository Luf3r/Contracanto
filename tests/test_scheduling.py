"""Agendamento de lotes e regras de escopo, sem Git nem subprocessos."""

import threading
import unittest
from unittest.mock import patch

import support

from contracanto import config, plan, runner, state
from contracanto.errors import RunCancelled
from contracanto.state import TaskStatus


def task(tid, files, deps=()):
    return dict(id=tid, description='Example', deps=list(deps), files=files, acceptance=['Pass'])


class SchedulingTests(unittest.TestCase):
    def test_batch_respects_dependencies_and_worker_limit(self):
        tasks = [task('A', ['a.txt']), task('B', ['b.txt']), task('C', ['c.txt']), task('D', ['d.txt'], ['A'])]
        statuses: dict[str, TaskStatus] = dict.fromkeys('ABCD', 'pending')
        self.assertEqual([t['id'] for t in runner.schedule_batch(tasks, statuses, 2)], ['A', 'B'])
        statuses.update(A='approved', B='failed')
        self.assertEqual([t['id'] for t in runner.schedule_batch(tasks, statuses, 8)], ['C', 'D'])

    def test_batch_never_runs_overlapping_ownership_together(self):
        for first, second in [('src/app.py', 'src/app.py'), ('src', 'src/app.py'), ('src/app.py', 'src/'), ('a/', 'a')]:
            with self.subTest(first=first, second=second):
                tasks = [task('A', [first]), task('B', [second]), task('C', ['other.txt'])]
                batch = runner.schedule_batch(tasks, dict.fromkeys('ABC', 'pending'), 8)
                self.assertEqual([t['id'] for t in batch], ['A', 'C'])

    def test_similar_names_do_not_overlap(self):
        tasks = [task('A', ['src']), task('B', ['src2/app.py']), task('C', ['src.txt'])]
        batch = runner.schedule_batch(tasks, dict.fromkeys('ABC', 'pending'), 8)
        self.assertEqual([t['id'] for t in batch], ['A', 'B', 'C'])

    def test_failure_blocks_transitive_descendants_only(self):
        tasks = [task('A', ['a']), task('B', ['b'], ['A']), task('C', ['c'], ['B']), task('D', ['d'])]
        statuses: dict[str, TaskStatus] = {'A': 'failed', 'B': 'pending', 'C': 'pending', 'D': 'pending'}
        runner.block_descendants(tasks, statuses)
        self.assertEqual(statuses, {'A': 'failed', 'B': 'blocked', 'C': 'blocked', 'D': 'pending'})

    def test_scope_covers_directory_contents_but_not_prefix_matches(self):
        self.assertTrue(plan.in_scope(['src/'], 'src/app.py'))
        self.assertTrue(plan.in_scope(['src'], 'src'))
        self.assertFalse(plan.in_scope(['src'], 'src2/app.py'))
        self.assertFalse(plan.in_scope(['src/app.py'], 'src/app.py.bak'))


class TestQueueTests(unittest.TestCase):
    """Vagas do comando de testes (CONTRACANTO_TEST_CONCURRENCY), sem subprocessos."""

    def test_context_has_slots_only_with_a_limit(self):
        with support.temp_workspace() as ws:
            self.assertIsNone(support.context(ws).test_slots)
            with patch.object(config, 'TEST_CONCURRENCY', 2):
                slots = support.context(ws).test_slots
            assert slots is not None
            self.assertTrue(slots.acquire(blocking=False))
            self.assertTrue(slots.acquire(blocking=False))
            self.assertFalse(slots.acquire(blocking=False))

    def test_without_slots_nothing_waits(self):
        with state.queued(None, None):
            pass

    def test_stop_during_the_wait_cancels_without_entering(self):
        with support.temp_workspace() as ws:
            ctx = support.context(ws)
            ctx.test_slots = threading.BoundedSemaphore(1)
            ctx.test_slots.acquire()
            entered = []
            timer = threading.Timer(0.3, lambda: ws.stop_file(ctx.run_id).touch())
            ws.run_dir(ctx.run_id).mkdir(parents=True)
            timer.start()
            try:
                with self.assertRaises(RunCancelled), ctx.test_slot():
                    entered.append(True)
            finally:
                timer.cancel()
            self.assertEqual(entered, [])

    def test_slot_is_released_when_the_command_fails(self):
        slots = threading.BoundedSemaphore(1)
        with self.assertRaises(ValueError), state.queued(slots, None):
            raise ValueError('falhou')
        self.assertTrue(slots.acquire(blocking=False))


if __name__ == '__main__':
    unittest.main()
