import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pkgbot.config import Package, WatchSource
from pkgbot.watch import _read_state, _send_mail, check_updates, watch


class WatchTests(unittest.TestCase):
  @staticmethod
  def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(
      ['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.com',
       '-c', 'commit.gpgsign=false', '-c', 'tag.gpgsign=false', *args],
      cwd=root, text=True, stderr=subprocess.PIPE,
    ).strip()

  def test_branch_update_and_new_backport_tag(self):
    with tempfile.TemporaryDirectory() as work:
      root = Path(work)

      self._git(root, 'init', '--initial-branch=master')
      self._git(root, 'commit', '--allow-empty', '-m', 'First')
      first = self._git(root, 'rev-parse', 'HEAD')
      self._git(root, 'tag', 'v2.0')
      packages = [Package('example', root, 'none', watch_on=[
        WatchSource(str(root), 'master', ('tag', 'commit')),
      ])]
      baseline, changes = check_updates(packages, {})
      self.assertEqual(changes, [])

      self._git(root, 'commit', '--allow-empty', '-m', 'Second')
      second = self._git(root, 'rev-parse', 'HEAD')
      self._git(root, 'tag', '-a', 'v1.9.1', '-m', 'Backport', first)
      current, changes = check_updates(packages, baseline)
      self.assertEqual(len(changes), 1)
      for value in (first[:12], second[:12], 'v1.9.1'):
        self.assertIn(value, changes[0])
      self.assertNotIn('v2.0', changes[0])
      self.assertEqual(check_updates(packages, current)[1], [])

  def test_watch_configuration_does_not_select_a_package_build(self):
    with tempfile.TemporaryDirectory() as work:
      root = Path(work)
      self._git(root, 'init', '--initial-branch=master')
      self._git(root, 'commit', '--allow-empty', '-m', 'First')
      baseline = self._git(root, 'rev-parse', 'HEAD')
      pkg = root / 'packages' / 'example'
      pkg.mkdir(parents=True)
      (pkg / 'watch.yaml').write_text('watch_on: []\n')
      self._git(root, 'add', 'packages')
      self._git(root, 'commit', '-m', 'Configure watcher')

      command = [sys.executable, '-c',
                 'import sys; from pkgbot.detect import _changed_packages; '
                 'print(sorted(_changed_packages(sys.argv[1])))', baseline]
      env = {**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parents[1])}
      self.assertEqual(subprocess.check_output(command, cwd=root, env=env, text=True).strip(), '[]')
      (pkg / 'PKGBUILD').write_text('pkgname=example\n')
      self._git(root, 'add', 'packages')
      self._git(root, 'commit', '-m', 'Configure build')
      self.assertEqual(subprocess.check_output(command, cwd=root, env=env, text=True).strip(),
                       "['example']")

  def test_failed_delivery_preserves_state_and_success_suppresses_repeats(self):
    packages = [Package('example', Path('.'), 'none', watch_on=[
      WatchSource('https://github.com/example/editor.git', 'master', ('tag', 'commit')),
    ])]
    with (
      tempfile.TemporaryDirectory() as work,
      contextlib.redirect_stdout(io.StringIO()),
      patch('pkgbot.watch._observe') as observe,
      patch('pkgbot.watch._send_mail') as send_mail,
    ):
      state_file = Path(work) / 'state' / 'watch.json'
      observe.return_value = {'commit': 'a' * 40, 'tags': ['v1']}
      watch(packages, state_file, dry_run=True)
      self.assertFalse(state_file.exists())
      watch(packages, state_file, dry_run=False)
      baseline = _read_state(state_file)
      self.assertEqual(len(baseline), 1)
      send_mail.assert_not_called()

      observe.return_value = {'commit': 'b' * 40, 'tags': ['v1', 'v2']}
      send_mail.side_effect = RuntimeError('SMTP rejected the notification')
      with self.assertRaisesRegex(RuntimeError, 'SMTP rejected the notification'):
        watch(packages, state_file, dry_run=False)
      self.assertEqual(_read_state(state_file), baseline)

      send_mail.reset_mock(side_effect=True)
      watch(packages, state_file, dry_run=False)
      updated = _read_state(state_file)
      self.assertNotEqual(updated, baseline)
      self.assertIn('New tag: v2', send_mail.call_args.args[0])
      watch(packages, state_file, dry_run=False)
      send_mail.assert_called_once()

      observe.side_effect = RuntimeError('upstream fetch failed')
      with self.assertRaisesRegex(RuntimeError, 'upstream fetch failed'):
        watch(packages, state_file, dry_run=False)
      self.assertEqual(_read_state(state_file), updated)
      send_mail.assert_called_once()

  def test_smtp_ssl_and_starttls(self):
    settings = {
      'WATCH_SMTP_HOST': 'smtp.example.com',
      'WATCH_SMTP_USER': 'user',
      'WATCH_SMTP_PASSWORD': 'test-password',
      'WATCH_MAIL_FROM': 'sender@example.com',
      'WATCH_MAIL_TO': 'recipient@example.com',
    }
    for mode, smtp_class, default_port in [('ssl', 'SMTP_SSL', 465), ('starttls', 'SMTP', 587)]:
      with (
        self.subTest(mode=mode),
        patch.dict(os.environ, {**settings, 'WATCH_SMTP_MODE': mode}, clear=True),
        patch(f'pkgbot.watch.smtplib.{smtp_class}') as transport,
      ):
        _send_mail('Test updates')
        self.assertEqual(transport.call_args.args, ('smtp.example.com', default_port))
        client = transport.return_value
        if mode == 'starttls':
          client.starttls.assert_called_once()
        client.login.assert_called_once_with('user', 'test-password')
        message = client.send_message.call_args.args[0]
        self.assertEqual(message['To'], 'recipient@example.com')
        self.assertEqual(message.get_content(), 'Test updates\n')
        client.close.assert_called_once()
