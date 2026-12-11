from __future__ import annotations

import hashlib
import json
import os
import smtplib
import ssl
import subprocess
import tempfile
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import quote, urlsplit

from .config import Package, WatchSource

WatchState = dict[str, dict[str, str | list[str]]]


def _output(command: list[str]) -> str:
  result = subprocess.run(
    command, text=True, capture_output=True, timeout=90,
    env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'},
  )
  if result.returncode:
    detail = result.stderr.strip() or f'exit status {result.returncode}'
    raise RuntimeError(f'{command[0]}: {detail}')
  return result.stdout


def _observe(source: WatchSource) -> dict[str, str | list[str]]:
  branch_ref = f'refs/heads/{source.branch}'
  patterns = []
  if 'commit' in source.events:
    patterns.append(branch_ref)
  if 'tag' in source.events:
    patterns.append('refs/tags/*')
  output = _output(['git', 'ls-remote', '--refs', '--', source.git, *patterns])
  refs = {ref: oid for oid, ref in (line.split('\t') for line in output.splitlines())}

  observed: dict[str, str | list[str]] = {}
  if 'commit' in source.events:
    if branch_ref not in refs:
      raise ValueError(f'branch {source.branch!r} was not found in {source.git}')
    observed['commit'] = refs[branch_ref]
  if 'tag' in source.events:
    observed['tags'] = sorted(
      ref.removeprefix('refs/tags/') for ref in refs if ref.startswith('refs/tags/')
    )
  return observed


def _github_url(url: str) -> str | None:
  remote = urlsplit(url)
  parts = remote.path.strip('/').removesuffix('.git').split('/')
  if remote.netloc.lower() == 'github.com' and len(parts) == 2 and all(parts):
    return 'https://github.com/' + '/'.join(quote(part, safe='') for part in parts)
  return None


def check_updates(
  packages: list[Package], previous: WatchState,
) -> tuple[WatchState, list[str]]:
  values = {}
  changes = []
  for pkg in packages:
    for source in pkg.watch_on:
      key = json.dumps([pkg.pkgbase, source.git, source.branch])
      current = _observe(source)
      values[key] = current
      old = previous.get(key, {})
      url = _github_url(source.git)
      lines = []

      old_head, head = old.get('commit'), current.get('commit')
      if isinstance(old_head, str) and isinstance(head, str) and old_head != head:
        lines.append(f'- Branch {source.branch}: {old_head[:12]} → {head[:12]}')
        if url:
          lines.append(f'  {url}/compare/{old_head}...{head}')

      old_tags, tags = old.get('tags'), current.get('tags')
      if isinstance(old_tags, list) and isinstance(tags, list):
        for tag in sorted(set(tags) - set(old_tags)):
          lines.append(f'- New tag: {tag}')
          if url:
            lines.append(f'  {url}/tree/{quote(tag, safe="")}')

      if lines:
        changes.append(f'{pkg.pkgbase} ({url or source.git})\n' + '\n'.join(lines))

  return values, changes


def _read_state(path: Path) -> WatchState:
  try:
    data = json.loads(path.read_text())
  except FileNotFoundError:
    return {}
  if not isinstance(data, dict) or data.get('version') != 1 or not isinstance(data.get('sources'), dict):
    raise ValueError('invalid upstream watch state')
  for value in data['sources'].values():
    if not isinstance(value, dict) or value.keys() - {'commit', 'tags'}:
      raise ValueError('invalid upstream watch observation')
    if 'commit' in value and not isinstance(value['commit'], str):
      raise ValueError('invalid upstream watch commit')
    if 'tags' in value and (
      not isinstance(value['tags'], list) or not all(isinstance(tag, str) for tag in value['tags'])
    ):
      raise ValueError('invalid upstream watch tags')
  return data['sources']


def _write_state(path: Path, state: WatchState) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  fd, name = tempfile.mkstemp(dir=path.parent)
  temp = Path(name)
  try:
    with os.fdopen(fd, 'w') as output:
      json.dump({'version': 1, 'sources': state}, output, indent=2, sort_keys=True)
      output.write('\n')
    temp.replace(path)
  finally:
    temp.unlink(missing_ok=True)


def _send_mail(body: str) -> None:
  required = ('WATCH_SMTP_HOST', 'WATCH_MAIL_FROM', 'WATCH_MAIL_TO')
  missing = [key for key in required if not os.environ.get(key)]
  if missing:
    raise ValueError('configure SMTP settings: ' + ', '.join(missing))
  host, sender, recipient = (os.environ[key] for key in required)
  user, password = os.environ.get('WATCH_SMTP_USER'), os.environ.get('WATCH_SMTP_PASSWORD')
  if bool(user) != bool(password):
    raise ValueError('configure both WATCH_SMTP_USER and WATCH_SMTP_PASSWORD for SMTP authentication')
  mode = os.environ.get('WATCH_SMTP_MODE') or 'ssl'
  if mode not in ('ssl', 'starttls'):
    raise ValueError('WATCH_SMTP_MODE must be ssl or starttls')
  port = int(os.environ.get('WATCH_SMTP_PORT') or (465 if mode == 'ssl' else 587))
  if not 1 <= port <= 65535:
    raise ValueError('WATCH_SMTP_PORT must be between 1 and 65535')

  message = EmailMessage()
  message['From'] = sender
  message['To'] = recipient
  message['Subject'] = '[pkgbot] Upstream updates'
  fingerprint = hashlib.sha256(f'{sender}\n{recipient}\n{body}'.encode()).hexdigest()
  message['Message-ID'] = f'<{fingerprint}@pkgbot.upstream-watch>'
  message.set_content(body)

  context = ssl.create_default_context()
  if mode == 'ssl':
    client = smtplib.SMTP_SSL(host, port, timeout=30, context=context)
  else:
    client = smtplib.SMTP(host, port, timeout=30)
  try:
    if mode == 'starttls':
      client.starttls(context=context)
    if user and password:
      client.login(user, password)
    client.send_message(message, from_addr=sender, to_addrs=[recipient])
  except smtplib.SMTPRecipientsRefused as error:
    raise RuntimeError('SMTP rejected the recipient') from error
  except smtplib.SMTPResponseException as error:
    raise RuntimeError(f'SMTP rejected the notification (status {error.smtp_code})') from error
  finally:
    client.close()


def watch(packages: list[Package], state_file: Path, dry_run: bool) -> None:
  if not any(pkg.watch_on for pkg in packages):
    print('No upstream sources configured.')
    return
  previous = _read_state(state_file)
  state, changes = check_updates(packages, previous)
  if changes:
    message = 'Upstream updates\n\n' + '\n\n'.join(changes)
    print(message)
    if not dry_run:
      _send_mail(message)
  elif state != previous:
    print(f'{"Would record" if dry_run else "Recording"} a baseline for {len(state)} upstream source(s).')
  else:
    print('No upstream changes.')

  if not dry_run and state != previous:
    _write_state(state_file, state)
