"""Escopo de arquivos e identidade do checkout, com Git real e modelos simulados."""

import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import support

from contracanto import agents, config, gitops, runner


class ScopeGateTests(support.RepositoryTestCase):
    def test_parallel_directory_rename_cannot_redirect_an_authorized_addition(self):
        with self.repository() as (root, store, base, task, git):
            git('config', 'merge.directoryRenames', 'true')
            (root / 'old').mkdir()
            (root / 'old/a.txt').write_text('seed')
            git('add', 'old')
            git('commit', '-m', 'directory to rename')
            tasks = [dict(task, files=['old/a.txt', 'new/a.txt']), dict(task, id='B', files=['old/b.txt'])]

            def agent(prompt, wt, stop=None):
                if wt.name == 'wt-A':
                    (wt / 'old').rename(wt / 'new')
                else:
                    (wt / 'old/b.txt').write_text('added by B')
                return 'done'

            # Both workers start at the same commit. Integrate A first.
            with (
                patch.object(agents, 'run_agy', side_effect=agent),
                patch.object(runner.concurrent.futures, 'as_completed', side_effect=iter),
            ):
                states = runner.execute(self.ws, {'tasks': tasks}, 2, 0, [sys.executable, '-c', 'pass'])
            self.assertEqual(states, {'A': 'approved', 'B': 'failed'})
            details = support.read_status(self.ws)['details']
            self.assertIn('new/b.txt', details['B']['error'])
            self.assertEqual(details['A']['integrated_commit'], git('rev-parse', 'HEAD').stdout.strip())
            self.assertNotEqual(details['A']['integrated_commit'], details['A']['commit'])
            # A tarefa integrada não deixa worktree nem branch; a que falhou fica para inspeção.
            self.assertTrue(details['A']['worktree_removed'])
            self.assertFalse(Path(details['A']['worktree']).exists())
            self.assertTrue(Path(details['B']['worktree']).exists())
            self.assertEqual(len(git('branch', '--format=%(refname)', '--list', 'agent/*').stdout.split()), 1)
            self.assertFalse((root / 'new/b.txt').exists())
            self.assertTrue((root / 'new/a.txt').is_file())

    def test_tests_cannot_hide_tracked_changes_with_index_flags(self):
        for flag in ('--assume-unchanged', '--skip-worktree'):
            with self.subTest(flag=flag), self.repository() as (root, store, base, task, git):
                git('update-index', flag, 'outside.txt')
                code = (
                    'from pathlib import Path\n'
                    "if Path('.agent-runs').is_dir(): Path('outside.txt').write_text('modified')"
                )
                states = runner.execute(self.ws, {'tasks': [task]}, 1, 0, [sys.executable, '-c', code])
                self.assertEqual(states, {'A': 'failed'})
                self.assertEqual((root / 'outside.txt').read_text(), 'modified')
                self.assertTrue((store / 'run.lock').exists())
                self.assertTrue(support.read_status(self.ws)['recovery_required'])
                self.assertEqual(
                    git('ls-files', '-v', 'outside.txt').stdout[0], 'h' if flag == '--assume-unchanged' else 'S'
                )

    def test_sparse_checkout_accepts_excluded_files_and_detects_missing_selected_file(self):
        with self.repository() as (root, store, base, task, git):
            for directory in ('src', 'docs'):
                (root / directory).mkdir()
                (root / directory / 'entry').write_text(directory)
            git('add', 'src', 'docs')
            git('commit', '-m', 'sparse fixture')
            git('sparse-checkout', 'set', '--cone', 'src')
            self.assertFalse((root / 'docs/entry').exists())
            self.assertEqual(gitops.changed_files(root), [])
            git('update-index', '--skip-worktree', 'src/entry')
            (root / 'src/entry').unlink()
            self.assertIn('src/entry', gitops.changed_files(root))

    def test_ignored_local_data_survives_integration(self):
        for layout in ('file', 'directory', 'parent', 'nested_repo'):
            with self.subTest(layout=layout), self.repository() as (root, store, base, task, git):
                (root / '.gitignore').write_text('.agent-runs/\ncache.local\n')
                git('add', '.gitignore')
                git('commit', '-m', 'Ignore local cache')
                before = git('rev-parse', 'HEAD').stdout
                local = root / 'cache.local'
                if layout in ('directory', 'nested_repo'):
                    local.mkdir()
                    if layout == 'nested_repo':
                        git('init', cwd=local)
                    local = local / 'private'
                local.write_bytes(b'local data')
                task['files'] = ['.gitignore', 'cache.local']

                def agent(prompt, wt, stop=None):
                    (wt / '.gitignore').write_text('.agent-runs/\n')
                    destination = wt / 'cache.local'
                    if layout in ('parent', 'nested_repo'):
                        destination.mkdir()
                        destination = destination / ('private' if layout == 'nested_repo' else 'new')
                    destination.write_text('candidate')
                    return 'done'

                with patch.object(agents, 'run_agy', side_effect=agent):
                    result = runner.execute(self.ws, {'tasks': [task]}, 1, 0, [sys.executable, '-c', 'pass'])
                self.assertEqual(result, {'A': 'failed'})
                self.assertEqual(local.read_bytes(), b'local data')
                self.assertEqual(git('rev-parse', 'HEAD').stdout, before)
                self.assertFalse((store / 'run.lock').exists())

    def test_integration_detects_dirty_submodule_with_ignore_all(self):
        with self.repository() as (root, store, base, task, git):
            vendor = root / 'vendor'
            vendor.mkdir()
            git('init', cwd=vendor)
            (vendor / 'outside.txt').write_text('original')
            git('add', '.', cwd=vendor)
            git('-c', 'user.name=Test', '-c', 'user.email=test@localhost', 'commit', '-m', 'initial', cwd=vendor)
            git('config', '-f', '.gitmodules', 'submodule.vendor.path', 'vendor')
            git('config', '-f', '.gitmodules', 'submodule.vendor.url', './vendor')
            git('config', '-f', '.gitmodules', 'submodule.vendor.ignore', 'all')
            git('add', '.gitmodules', 'vendor')
            git('commit', '-m', 'Register submodule')
            code = "from pathlib import Path; p = Path('vendor/outside.txt'); p.exists() and p.write_text('dirty')"
            result = runner.execute(self.ws, {'tasks': [task]}, 1, 0, [sys.executable, '-c', code])
            self.assertEqual(result, {'A': 'failed'})
            self.assertEqual((vendor / 'outside.txt').read_text(), 'dirty')
            self.assertTrue(support.read_status(self.ws)['recovery_required'])
            self.assertTrue((store / 'run.lock').exists())

    def test_executor_commit_outside_scope_is_not_integrated(self):
        with self.repository(agent_commit=1) as (root, store, base, task, git):
            states = runner.execute(self.ws, {'tasks': [task]}, 1, 1, [sys.executable, '-c', 'pass'])
            self.assertEqual(states, {'A': 'failed'})
            self.assertEqual(git('rev-parse', 'HEAD').stdout.strip(), base)
            self.assertEqual((root / 'outside.txt').read_text(), 'original\n')

    def test_agent_branch_switch_cannot_commit_to_another_branch(self):
        for stage in ('implementation', 'repair'):
            with self.subTest(stage=stage), self.repository() as (root, store, base, task, git):
                release_before = None

                def agent(prompt, wt, stop=None):
                    nonlocal release_before
                    repair = '"review":' in prompt
                    if repair or stage == 'implementation':
                        release_before = git('rev-parse', 'HEAD', cwd=wt).stdout.strip()
                        git('switch', '-c', 'release', cwd=wt)
                    (wt / 'allowed.txt').write_text('repair' if repair else 'first')
                    return 'done'

                with (
                    patch.object(agents, 'run_agy', side_effect=agent),
                    patch.object(agents, 'review', return_value=(False, 'REJECTED')),
                ):
                    result = runner.execute(self.ws, {'tasks': [task]}, 1, int(stage == 'repair'), ['test'])
                self.assertEqual(result, {'A': 'failed'})
                self.assertEqual(git('rev-parse', 'release').stdout.strip(), release_before)
                self.assertEqual(git('rev-parse', 'main').stdout.strip(), base)

    def test_repair_commit_outside_scope_is_not_squashed_and_integrated(self):
        with self.repository(agent_commit=2) as (root, store, base, task, git):
            states = runner.execute(self.ws, {'tasks': [task]}, 1, 1, [sys.executable, '-c', 'pass'])
            self.assertEqual(states, {'A': 'failed'})
            self.assertEqual(git('rev-parse', 'HEAD').stdout.strip(), base)
            self.assertEqual((root / 'outside.txt').read_text(), 'original\n')

    def test_worker_tests_cannot_approve_a_dirty_worktree(self):
        with self.repository(mutate_tests='worker') as (root, store, base, task, git):
            states = runner.execute(self.ws, {'tasks': [task]}, 1, 0, [sys.executable, '-c', 'pass'])
            self.assertEqual(states, {'A': 'failed'})
            self.assertEqual(git('rev-parse', 'HEAD').stdout.strip(), base)
            self.assertFalse((store / 'run.lock').exists())

    def test_dirty_worker_cannot_hide_uncertain_subprocess_cleanup(self):
        with self.repository(mutate_tests='worker', test_exit='cleanup') as (root, store, base, task, git):
            states = runner.execute(self.ws, {'tasks': [task]}, 1, 0, [sys.executable, '-c', 'pass'])
            self.assertEqual(states, {'A': 'failed'})
            self.assertTrue((store / 'run.lock').exists())
            self.assertTrue(support.read_status(self.ws)['recovery_required'])

    def test_full_candidate_diff_is_checked_before_review(self):
        with self.repository() as (root, store, base, task, git):
            original_executor = agents.run_executor

            # Remove the destination first so Git can rename into the authorized path.
            def forged_executor(*args):
                artifact = original_executor(*args)
                wt = Path(artifact.worktree)
                (wt / 'allowed.txt').unlink()
                git('mv', 'outside.txt', 'allowed.txt', cwd=wt)
                git('add', '.', cwd=wt)
                git('commit', '-m', 'rename outside scope', cwd=wt)
                git('reset', '--soft', base, cwd=wt)
                git('commit', '-m', 'squashed candidate', cwd=wt)
                artifact.commit = git('rev-parse', 'HEAD', cwd=wt).stdout.strip()
                return artifact

            with patch.object(agents, 'run_executor', side_effect=forged_executor):
                states = runner.execute(self.ws, {'tasks': [task]}, 1, 0, [sys.executable, '-c', 'pass'])
            self.assertEqual(states, {'A': 'failed'})
            self.assertEqual(git('rev-parse', 'HEAD').stdout.strip(), base)
            self.assertIn('fora do escopo', support.read_status(self.ws)['details']['A']['error'])


BINARY = bytes(range(256)) * 4


class BinaryGuardTests(support.RepositoryTestCase):
    """CONTRACANTO_BLOCK_BINARIES e CONTRACANTO_BINARY_ALLOW."""

    def run_task(self, files, written, block=True, allow=()):
        """Executa uma tarefa que grava `written` (caminho para bytes) e devolve o estado e o erro."""
        with self.repository() as (root, store, base, task, git):

            def agent(prompt, wt, stop=None):
                for name, content in written.items():
                    (wt / name).parent.mkdir(parents=True, exist_ok=True)
                    (wt / name).write_bytes(content)
                return 'done'

            with (
                patch.object(config, 'BLOCK_BINARIES', block),
                patch.object(config, 'BINARY_ALLOW', tuple(allow)),
                patch.object(agents, 'run_agy', side_effect=agent),
            ):
                states = runner.execute(
                    self.ws, {'tasks': [dict(task, files=files)]}, 1, 0, [sys.executable, '-c', 'pass']
                )
            details = support.read_status(self.ws)['details']['A']
            return states['A'], details, git('rev-parse', 'HEAD').stdout.strip() == base

    def test_binary_in_scope_fails_as_scope(self):
        status, details, untouched = self.run_task(['assets/'], {'assets/bau.fbx': BINARY})
        self.assertEqual(status, 'failed')
        self.assertEqual(details['failure']['category'], 'scope')
        self.assertIn('assets/bau.fbx', details['error'])
        self.assertTrue(untouched)

    def test_allow_list_lets_matching_binaries_through(self):
        written = {'assets/icone.png': BINARY, 'assets/ids.lua': b'return {}\n'}
        status, _, _ = self.run_task(['assets/'], written, allow=['assets/*.png'])
        self.assertEqual(status, 'approved')
        status, details, _ = self.run_task(
            ['assets/'], dict(written, **{'assets/bau.fbx': BINARY}), allow=['assets/*.png']
        )
        self.assertEqual(status, 'failed')
        self.assertIn('assets/bau.fbx', details['error'])
        self.assertNotIn('icone.png', details['error'])

    def test_without_the_block_binaries_pass(self):
        status, _, untouched = self.run_task(['assets/'], {'assets/bau.fbx': BINARY}, block=False)
        self.assertEqual(status, 'approved')
        self.assertFalse(untouched)

    def test_text_changes_pass_with_the_block(self):
        status, _, _ = self.run_task(['allowed.txt'], {'allowed.txt': 'çãé\n'.encode()})
        self.assertEqual(status, 'approved')

    def test_committed_and_uncommitted_binaries_are_found(self):
        with self.repository() as (root, store, base, task, git):
            (root / 'committed.bin').write_bytes(BINARY)
            git('add', 'committed.bin')
            git('commit', '-m', 'binário commitado')
            (root / 'untracked.bin').write_bytes(BINARY)
            (root / 'outside.txt').write_text('texto\n')
            found = gitops.binary_changes(root, base)
            self.assertEqual(sorted(found), ['committed.bin', 'untracked.bin'])
            # O índice do repositório não muda: o arquivo novo continua não rastreado.
            self.assertIn('untracked.bin', git('ls-files', '--others').stdout)

    def test_binaries_inside_a_submodule_are_found(self):
        with self.repository() as (root, store, base, task, git):
            vendor = root / 'vendor'
            vendor.mkdir()
            git('init', cwd=vendor)
            (vendor / 'readme.txt').write_text('original')
            git('add', '.', cwd=vendor)
            git('-c', 'user.name=Test', '-c', 'user.email=test@localhost', 'commit', '-m', 'initial', cwd=vendor)
            git('config', '-f', '.gitmodules', 'submodule.vendor.path', 'vendor')
            git('config', '-f', '.gitmodules', 'submodule.vendor.url', './vendor')
            git('add', '.gitmodules', 'vendor')
            git('commit', '-m', 'Register submodule')
            registered = git('rev-parse', 'HEAD').stdout.strip()
            (vendor / 'model.fbx').write_bytes(BINARY)
            self.assertEqual(gitops.binary_changes(root, registered), ['vendor/model.fbx'])
            scoped: Any = dict(task, files=['vendor'])
            with patch.object(config, 'BLOCK_BINARIES', True), self.assertRaisesRegex(RuntimeError, 'vendor/model.fbx'):
                gitops.check_scope(scoped, root, registered)
