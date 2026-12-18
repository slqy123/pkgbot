from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen


class RebaseError(RuntimeError):
  pass


def repository(value: object) -> str:
  if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]*/[A-Za-z0-9_.-]+', value):
    raise RebaseError('expected a GitHub repository in OWNER/REPO form')
  if value.split('/')[1] in ('.', '..'):
    raise RebaseError('invalid GitHub repository name')
  return value


def secret_name(fork: str) -> str:
  return 'REBASE_PAT_' + fork.split('/')[0].upper().replace('-', '_')


def load_targets(path: Path, selected: str, *, weekly: bool = False) -> list[dict[str, str]]:
  import yaml

  config = yaml.safe_load(path.read_text())
  if not isinstance(config, dict) or set(config) != {'forks'} or not isinstance(config['forks'], list):
    raise RebaseError('rebase.yaml must contain a forks list')
  targets = []
  seen = set()
  owners = {}
  for entry in config['forks']:
    if not isinstance(entry, dict) or entry.keys() - {'repo', 'upstream', 'fork_branch', 'upstream_branch', 'weekly'}:
      raise RebaseError('a fork entry accepts repo, upstream, fork_branch, upstream_branch and weekly')
    fork = repository(entry.get('repo'))
    if fork.casefold() in seen:
      raise RebaseError(f'duplicate fork configuration for {fork}')
    seen.add(fork.casefold())
    secret = secret_name(fork)
    owner = fork.split('/')[0].casefold()
    if secret in owners and owners[secret] != owner:
      raise RebaseError(f'GitHub owners map to the same Secret name {secret}')
    owners[secret] = owner
    target = {'fork': fork, 'secret_name': secret}
    for key in ('upstream', 'fork_branch', 'upstream_branch'):
      if key in entry:
        target[key] = repository(entry[key]) if key == 'upstream' else branch(entry[key])
    if not isinstance(entry.get('weekly', False), bool):
      raise RebaseError(f'weekly must be a boolean for {fork}')
    if weekly and not entry.get('weekly'):
      continue
    if not selected or fork.casefold() == selected.casefold():
      targets.append(target)
  if not targets and not weekly:
    raise RebaseError(f'fork {selected!r} is not configured' if selected else 'no GitHub forks configured')
  return targets


def branch(value: object) -> str:
  if not isinstance(value, str) or not value:
    raise RebaseError('expected a Git branch name')
  result = subprocess.run(
    ['git', 'check-ref-format', f'refs/heads/{value}'], capture_output=True,
  )
  if result.returncode:
    raise RebaseError(f'invalid branch name {value!r}')
  return value


def github_repo(repo: str, token: str) -> dict:
  headers = {'Accept': 'application/vnd.github+json', 'User-Agent': 'pkgbot-rebase'}
  if token:
    headers['Authorization'] = f'Bearer {token}'
  request = Request(f'https://api.github.com/repos/{repo}', headers=headers)
  try:
    with urlopen(request, timeout=30) as response:
      metadata = json.load(response)
  except HTTPError as error:
    raise RebaseError(f'GitHub could not read {repo} (HTTP {error.code})') from error
  if not isinstance(metadata, dict) or metadata.get('full_name', '').casefold() != repo.casefold():
    raise RebaseError(f'GitHub returned a different repository for {repo}')
  return metadata


@dataclass(frozen=True)
class Target:
  fork: str
  fork_branch: str
  upstream: str
  upstream_branch: str


def resolve_target(fork: str, fork_branch: str, upstream: str, upstream_branch: str, token: str) -> Target:
  fork = repository(fork)
  metadata = github_repo(fork, token)
  if upstream:
    upstream = repository(upstream)
    parent = github_repo(upstream, token)
  else:
    parent = metadata.get('parent')
    if not isinstance(parent, dict):
      raise RebaseError(f'GitHub has no fork parent for {fork}; specify upstream explicitly')
    upstream = repository(parent.get('full_name'))
  if fork.casefold() == upstream.casefold():
    raise RebaseError('fork and upstream must be different repositories')
  return Target(
    metadata['full_name'], branch(fork_branch or metadata.get('default_branch')),
    parent['full_name'], branch(upstream_branch or parent.get('default_branch')),
  )


class Git:
  def __init__(self, path: Path, token: str = ''):
    self.path = path
    self.env = {
      **os.environ, 'LC_ALL': 'C', 'GIT_TERMINAL_PROMPT': '0',
      'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1',
      'GIT_EDITOR': 'true',
    }
    self.env.pop('GIT_ASKPASS', None)
    if token:
      askpass = path.parent / 'askpass'
      askpass.write_text(
        '#!/bin/sh\ncase "$1" in\n'
        '  Username*) printf "%s\\n" x-access-token ;;\n'
        '  Password*) printf "%s\\n" "$REBASE_PAT" ;;\n'
        '  *) exit 1 ;;\nesac\n'
      )
      askpass.chmod(0o700)
      self.env.update(GIT_ASKPASS=str(askpass), REBASE_PAT=token)

  def run(self, *args: str, allow: tuple[int, ...] = (0,), env: dict | None = None):
    result = subprocess.run(
      ['git', '-c', 'credential.helper=', '-c', f'core.hooksPath={os.devnull}', *args],
      cwd=self.path, env={**self.env, **(env or {})}, text=True,
      encoding='utf-8', errors='replace', capture_output=True, timeout=240,
    )
    if result.returncode not in allow:
      detail = (result.stderr + result.stdout).strip()
      raise RebaseError(f'git {args[0]} failed (exit {result.returncode})\n{detail}')
    return result

  def output(self, *args: str) -> str:
    return self.run(*args).stdout.strip()

  def ancestor(self, older: str, newer: str) -> bool:
    return self.run('merge-base', '--is-ancestor', older, newer, allow=(0, 1)).returncode == 0

  def fetch(self, name: str, repo: str, ref: str) -> str:
    self.run('fetch', '--no-tags', '--', f'https://github.com/{repo}.git',
             f'{ref}:refs/remotes/{name}/branch')
    return self.output('rev-parse', f'refs/remotes/{name}/branch')


@dataclass(frozen=True)
class Plan:
  target: Target
  fork_head: str
  upstream_head: str
  base: str
  candidate: str

  def digest(self) -> str:
    return hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()


def plan_rebase(git: Git, target: Target, fork_head: str, upstream_head: str) -> Plan:
  if git.ancestor(upstream_head, fork_head):
    return Plan(target, fork_head, upstream_head, upstream_head, fork_head)

  bases = git.run('merge-base', '--all', fork_head, upstream_head, allow=(0, 1)).stdout.splitlines()
  if len(bases) != 1:
    raise RebaseError('a unique common ancestor is required')
  base = bases[0]
  if git.output('rev-list', '--merges', f'{base}..{fork_head}'):
    raise RebaseError('fork-only history contains merge commits; review the patch series manually')

  git.run('switch', '--detach', fork_head)
  # A stable committer date lets apply reproduce the exact reviewed commits.
  dates = [int(git.output('show', '-s', '--format=%ct', head)) for head in (fork_head, upstream_head)]
  git.run(
    'rebase', '--no-gpg-sign', '--reapply-cherry-picks', '--empty=stop',
    '--onto', upstream_head, base,
    env={
      'GIT_COMMITTER_NAME': 'pkgbot rebase',
      'GIT_COMMITTER_EMAIL': '41898282+github-actions[bot]@users.noreply.github.com',
      'GIT_COMMITTER_DATE': f'@{max(dates) + 1} +0000',
    },
  )
  candidate = git.output('rev-parse', 'HEAD')
  before = git.output('rev-list', '--count', f'{base}..{fork_head}')
  after = git.output('rev-list', '--count', f'{upstream_head}..{candidate}')
  if before != after or not git.ancestor(upstream_head, candidate):
    raise RebaseError('rebased patch series did not preserve its commit count and upstream base')
  return Plan(target, fork_head, upstream_head, base, candidate)


def push_plan(git: Git, plan: Plan, reviewed: str) -> bool:
  if reviewed != plan.digest():
    raise RebaseError('the reviewed plan no longer matches the branches or candidate; generate a new preview')
  return push_with_lease(git, plan)


def push_with_lease(git: Git, plan: Plan) -> bool:
  if plan.candidate == plan.fork_head:
    return False
  target = plan.target
  upstream_ref = f'refs/heads/{target.upstream_branch}'
  observed = git.output('ls-remote', '--refs', '--', f'https://github.com/{target.upstream}.git', upstream_ref)
  if observed != f'{plan.upstream_head}\t{upstream_ref}':
    raise RebaseError('the upstream branch moved after the preview; generate a new preview')
  fork_ref = f'refs/heads/{target.fork_branch}'
  git.run('push', f'--force-with-lease={fork_ref}:{plan.fork_head}', '--',
          f'https://github.com/{target.fork}.git', f'{plan.candidate}:{fork_ref}')
  return True


def patch_diff(git: Git, plan: Plan) -> str:
  if plan.candidate == plan.fork_head or plan.base == plan.fork_head:
    return ''
  return git.output('range-diff', '--no-color', f'{plan.base}..{plan.fork_head}',
                    f'{plan.upstream_head}..{plan.candidate}')


def write_summary(plan: Plan, pushed: bool, diff: str) -> None:
  target = plan.target
  status = 'Pushed' if pushed else 'Already current' if plan.candidate == plan.fork_head else 'Ready to review'
  summary = [
    f'### {target.fork} · {status}', '',
    f'- Fork branch: `{target.fork_branch}` at `{plan.fork_head}`',
    f'- Upstream: `{target.upstream}:{target.upstream_branch}` at `{plan.upstream_head}`',
    f'- Candidate: `{plan.candidate}`', f'- Plan: `{plan.digest()}`',
  ]
  if diff:
    backticks = max((len(run) for run in re.findall(r'`+', diff)), default=0)
    fence = '`' * max(3, backticks + 1)
    summary.extend(('', 'Replayed commits use the pkgbot rebase committer and are unsigned.',
                    '', fence, diff, fence))
  destination = os.environ.get('GITHUB_STEP_SUMMARY')
  if destination:
    with Path(destination).open('a') as out:
      out.write('\n'.join(summary) + '\n')
    print(f'{target.fork}: {status}. Plan {plan.digest()}')
  else:
    print('\n'.join(summary))


def rebase(args: argparse.Namespace) -> None:
  token = os.environ.get('REBASE_PAT', '')
  if args.mode == 'apply':
    if not re.fullmatch(r'[a-f0-9]{64}', args.plan):
      raise RebaseError('apply requires the plan digest from a successful preview')
  elif args.plan:
    raise RebaseError('a plan digest is only accepted in apply mode')

  if args.mode != 'plan' and not token:
    raise RebaseError(f'{args.mode} requires a PAT in REBASE_PAT')

  target = resolve_target(args.fork, args.fork_branch, args.upstream, args.upstream_branch, token)
  with tempfile.TemporaryDirectory(prefix='pkgbot-rebase-') as path:
    directory = Path(path) / 'repo'
    directory.mkdir()
    git = Git(directory, token)
    git.run('init', '--template=')
    fork_head = git.fetch('fork', target.fork, f'refs/heads/{target.fork_branch}')
    upstream_head = git.fetch('upstream', target.upstream, f'refs/heads/{target.upstream_branch}')
    plan = plan_rebase(git, target, fork_head, upstream_head)
    diff = patch_diff(git, plan)
    pushed = False
    if args.mode == 'apply':
      pushed = push_plan(git, plan, args.plan)
    elif args.mode == 'weekly':
      pushed = push_with_lease(git, plan)
    write_summary(plan, pushed, diff)


def main() -> None:
  parser = argparse.ArgumentParser(description='Preview or apply a GitHub fork rebase')
  commands = parser.add_subparsers(dest='command', required=True)
  matrix = commands.add_parser('matrix', help='read the configured forks for Actions')
  matrix.add_argument('--config', type=Path, default=Path('rebase.yaml'))
  matrix.add_argument('--repo', default='')
  matrix.add_argument('--weekly', action='store_true', help='only include opted-in forks')
  sync = commands.add_parser('rebase', help='preview or apply a rebase')
  sync.add_argument('--fork', required=True)
  sync.add_argument('--fork-branch', default='')
  sync.add_argument('--upstream', default='')
  sync.add_argument('--upstream-branch', default='')
  sync.add_argument('--mode', choices=('plan', 'apply', 'weekly'), default='plan')
  sync.add_argument('--plan', default='')
  args = parser.parse_args()

  try:
    if args.command == 'matrix':
      print(json.dumps({'include': load_targets(args.config, args.repo, weekly=args.weekly)}, separators=(',', ':')))
    else:
      rebase(args)
  except (OSError, RebaseError, ValueError, subprocess.TimeoutExpired) as error:
    for line in str(error).splitlines():
      print(f'rebase: {line}', file=sys.stderr)
    raise SystemExit(1) from None


if __name__ == '__main__':
  main()
