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

  def test_weekly_rebase_requires_explicit_opt_in(self):
    config = self.root / 'rebase.yaml'
    config.write_text('forks:\n  - repo: a/Manual\n  - repo: b/Auto\n    weekly: true\n')
    self.assertEqual(len(rebase.load_targets(config, '')), 2)
    self.assertEqual(rebase.load_targets(config, '', weekly=True),
                     [{'fork': 'b/Auto', 'secret_name': 'REBASE_PAT_B'}])
    config.write_text('forks:\n  - repo: a/Manual\n    weekly: false\n')
    self.assertEqual(rebase.load_targets(config, '', weekly=True), [])
    config.write_text('forks:\n  - repo: a/Manual\n    weekly: "false"\n')
    with self.assertRaisesRegex(rebase.RebaseError, 'boolean'):
      rebase.load_targets(config, '', weekly=True)

  def test_preview_is_reproducible_and_preserves_the_patch(self):
    fork, upstream = self.histories()
    preview = rebase.plan_rebase(self.git, self.target, fork, upstream)
    repeated = rebase.plan_rebase(self.git, self.target, fork, upstream)
    self.assertEqual(preview, repeated)
    self.assertEqual(preview.digest(), repeated.digest())
    self.assertTrue(self.git.ancestor(upstream, preview.candidate))
    self.assertEqual(self.git.output('show', f'{preview.candidate}:fork-patch'), 'fork')
    self.assertEqual(self.git.output('show', '-s', '--format=%an', preview.candidate), 'Original Author')
    self.assertIn('fork-patch', rebase.patch_diff(self.git, preview))
    current = rebase.plan_rebase(self.git, self.target, preview.candidate, upstream)
    self.assertEqual(current.fork_head, current.candidate)

  def test_a_conflict_stops_the_preview(self):
    fork, upstream = self.histories(conflict=True)
    with self.assertRaisesRegex(rebase.RebaseError, 'rebase'):
      rebase.plan_rebase(self.git, self.target, fork, upstream)

  def test_weekly_run_pushes_without_manual_review(self):
    fork, upstream = self.histories()
    args = argparse.Namespace(mode='weekly', plan='', fork=self.target.fork, fork_branch='',
                              upstream='', upstream_branch='')
    with patch.dict(os.environ, REBASE_PAT='test'), \
         patch.object(rebase, 'resolve_target', return_value=self.target), \
         patch.object(rebase.Git, 'fetch', side_effect=[fork, upstream]), \
         patch.object(rebase, 'Git', return_value=self.git), \
         patch.object(rebase, 'push_with_lease', return_value=True) as push, \
         patch.object(rebase, 'write_summary') as summary:
      rebase.rebase(args)
    push.assert_called_once()
    plan = push.call_args.args[1]
    self.assertTrue(self.git.ancestor(upstream, plan.candidate))
    self.assertEqual(self.git.output('show', f'{plan.candidate}:fork-patch'), 'fork')
    self.assertTrue(summary.call_args.args[1])

  def test_review_and_lease_protect_the_fork(self):
    fork, upstream = self.histories()
    preview = rebase.plan_rebase(self.git, self.target, fork, upstream)
    fork_repo = self.root / 'fork.git'
    upstream_repo = self.root / 'upstream.git'
    self.git.run('init', '--bare', str(fork_repo))
    self.git.run('init', '--bare', str(upstream_repo))
    self.git.run('push', str(fork_repo), f'{fork}:refs/heads/master')
    self.git.run('push', str(upstream_repo), f'{upstream}:refs/heads/main')

    original = self.git.run
    remotes = {
      'https://github.com/test/Fork.git': str(fork_repo),
      'https://github.com/upstream/Original.git': str(upstream_repo),
    }

    def local_remotes(*args, **kwargs):
      return original(*(remotes.get(arg, arg) for arg in args), **kwargs)

    with patch.object(self.git, 'run', side_effect=local_remotes):
      with self.assertRaisesRegex(rebase.RebaseError, 'reviewed plan'):
        rebase.push_plan(self.git, preview, '0' * 64)
      self.assertTrue(rebase.push_plan(self.git, preview, preview.digest()))
      self.assertEqual(rebase.Git(fork_repo).output('rev-parse', 'refs/heads/master'), preview.candidate)
      competing_head = self.commit('concurrent-change', 'new commit\n')
      self.git.run('push', str(fork_repo), f'{competing_head}:refs/heads/master')
      with self.assertRaisesRegex(rebase.RebaseError, 'stale info'):
        rebase.push_plan(self.git, preview, preview.digest())
      self.assertEqual(rebase.Git(fork_repo).output('rev-parse', 'refs/heads/master'), competing_head)
