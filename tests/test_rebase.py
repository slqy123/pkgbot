import argparse
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import rebase


class RebaseTests(unittest.TestCase):
  def setUp(self):
    work = tempfile.TemporaryDirectory()
    self.addCleanup(work.cleanup)
    self.root = Path(work.name)
    self.path = self.root / 'work'
    self.path.mkdir()
    self.git = rebase.Git(self.path)
    self.git.run('init', '--template=')
    self.git.run('config', 'user.name', 'Original Author')
    self.git.run('config', 'user.email', 'author@example.com')
    self.target = rebase.Target('test/Fork', 'master', 'upstream/Original', 'main')

  def commit(self, name, content):
    (self.path / name).write_text(content)
    self.git.run('add', '--', name)
    self.git.run('commit', '--no-gpg-sign', '-m', name)
    return self.git.output('rev-parse', 'HEAD')

  def histories(self, conflict=False):
    base = self.commit('common', 'base\n')
    fork_name = 'common' if conflict else 'fork-patch'
    upstream_name = 'common' if conflict else 'upstream-change'
    fork = self.commit(fork_name, 'fork\n')
    self.git.run('switch', '--detach', base)
    upstream = self.commit(upstream_name, 'upstream\n')
    return fork, upstream

  def test_default_upstream_and_branches(self):
    meta = {
      'full_name': 'test/Fork', 'default_branch': 'fork-default',
      'parent': {'full_name': 'upstream/Original', 'default_branch': 'upstream-default'},
    }
    with patch.object(rebase, 'github_repo', return_value=meta) as api:
      self.assertEqual(rebase.resolve_target('test/Fork', '', '', '', ''),
                       rebase.Target('test/Fork', 'fork-default', 'upstream/Original', 'upstream-default'))
      api.assert_called_once_with('test/Fork', '')
    with patch.object(rebase, 'github_repo', return_value={'full_name': 'test/Fork'}):
      with self.assertRaisesRegex(rebase.RebaseError, 'no fork parent'):
        rebase.resolve_target('test/Fork', 'master', '', '', '')

  def test_secret_names_are_derived_from_target_owners(self):
    config = self.root / 'rebase.yaml'
    config.write_text('forks:\n  - repo: two-words/Fork\n  - repo: other/Elsewhere\n')
    self.assertEqual(rebase.load_targets(config, 'TWO-WORDS/fork'),
                     [{'fork': 'two-words/Fork', 'secret_name': 'REBASE_PAT_TWO_WORDS'}])
    with self.assertRaisesRegex(rebase.RebaseError, 'not configured'):
      rebase.load_targets(config, 'other/Unknown')

  def test_all_forks_are_selected_by_default(self):
    config = self.root / 'rebase.yaml'
    config.write_text('forks:\n  - repo: a/One\n  - repo: b/Two\n')
    self.assertEqual([row['fork'] for row in rebase.load_targets(config, '')], ['a/One', 'b/Two'])
    config.write_text('forks:\n  - repo: a/One\n    weekly: false\n')
    with self.assertRaisesRegex(rebase.RebaseError, 'fork entry'):
      rebase.load_targets(config, '')

  def test_missing_token_fails_before_fetch(self):
    with patch.dict(os.environ, REBASE_PAT=''), self.assertRaisesRegex(rebase.RebaseError, 'REBASE_PAT'):
      rebase.rebase(argparse.Namespace())

  def test_a_conflict_stops_the_rebase(self):
    fork, upstream = self.histories(conflict=True)
    with self.assertRaisesRegex(rebase.RebaseError, 'rebase'):
      rebase.rebase_fork(self.git, self.target, fork, upstream)

  def test_rebase_pushes_and_skips_current_fork(self):
    fork, upstream = self.histories()
    fork_repo = self.root / 'fork.git'
    upstream_repo = self.root / 'upstream.git'
    self.git.run('init', '--bare', str(fork_repo))
    self.git.run('init', '--bare', str(upstream_repo))
    self.git.run('push', str(fork_repo), f'{fork}:refs/heads/master')
    self.git.run('push', str(upstream_repo), f'{upstream}:refs/heads/main')

    original = rebase.Git.run
    remotes = {
      'https://github.com/test/Fork.git': str(fork_repo),
      'https://github.com/upstream/Original.git': str(upstream_repo),
    }

    def local_remotes(git, *args, **kwargs):
      return original(git, *(remotes.get(arg, arg) for arg in args), **kwargs)

    args = argparse.Namespace(fork=self.target.fork, fork_branch='', upstream='', upstream_branch='')
    remote = rebase.Git(fork_repo)
    with patch.dict(os.environ, REBASE_PAT='test'), \
         patch.object(rebase, 'resolve_target', return_value=self.target), \
         patch.object(rebase.Git, 'run', local_remotes), \
         patch.object(rebase, 'write_summary') as summary:
      rebase.rebase(args)
      result, pushed, diff = summary.call_args.args
      self.assertTrue(pushed)
      self.assertIn('fork-patch', diff)
      self.assertEqual(remote.output('rev-parse', 'refs/heads/master'), result.candidate)
      self.assertTrue(remote.ancestor(upstream, result.candidate))
      self.assertEqual(remote.output('show', f'{result.candidate}:fork-patch'), 'fork')
      self.assertEqual(remote.output('show', '-s', '--format=%an', result.candidate), 'Original Author')

      rebase.rebase(args)
      self.assertFalse(summary.call_args.args[1])
      self.assertEqual(remote.output('rev-parse', 'refs/heads/master'), result.candidate)

      remote.run('update-ref', 'refs/heads/master', upstream)
      with self.assertRaisesRegex(rebase.RebaseError, 'stale info'):
        rebase.push_with_lease(remote, result)
      self.assertEqual(remote.output('rev-parse', 'refs/heads/master'), upstream)
      rebase.Git(upstream_repo).run('update-ref', 'refs/heads/main', result.base)
      with self.assertRaisesRegex(rebase.RebaseError, 'upstream branch moved'):
        rebase.push_with_lease(remote, result)
