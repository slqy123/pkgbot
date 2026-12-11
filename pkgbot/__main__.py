from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from .config import DETECT_OUTPUTS, NEWVER, STATE_DIR, load_packages
from .detect import detect
from .publish import publish, take
from .update import AUR_URL
from .watch import watch


def cmd_detect(args: argparse.Namespace) -> None:
  built = detect(args.packages or None, args.changed_since, args.proxy)
  by_name = {p.pkgbase: p for p in load_packages()}
  versions = json.loads(NEWVER.read_text())['data']
  entries = []
  for name in built:
    entry = {'pkg': name, 'aur_url': '', 'aur_commit': ''}
    pkg = by_name[name]
    if pkg.strategy == 'aur':
      entry['aur_url'] = AUR_URL.format(pkg.update_on[0].get('aur') or name)
      entry['aur_commit'] = versions[name]['version']
    entries.append(entry)
  matrix = {'include': entries or [{'pkg': '__skip__'}]}
  DETECT_OUTPUTS.write_text(f'matrix={json.dumps(matrix)}\ncount={len(built)}\n')
  print(f'{len(built)} package(s) to build: {built}', file=sys.stderr)


def cmd_take(args: argparse.Namespace) -> None:
  take(args.packages)


def cmd_publish(args: argparse.Namespace) -> None:
  publish(args.work, args.artifacts, args.repo, args.release_tag, args.gh_repo, args.debug)


def cmd_watch(args: argparse.Namespace) -> None:
  try:
    watch(load_packages(), args.state, args.dry_run)
  except (KeyError, OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
    raise SystemExit(f'pkgbot watch: {error}') from error


def cmd_check(_args: argparse.Namespace) -> None:
  bad = []
  for p in load_packages():
    if p.strategy != 'aur' and not (p.path / 'PKGBUILD').is_file():
      bad.append(f'{p.pkgbase}: missing PKGBUILD')
  if bad:
    print('\n'.join(bad), file=sys.stderr)
    raise SystemExit(1)
  print('configuration OK')


def main(argv: list[str] | None = None) -> None:
  parser = argparse.ArgumentParser(prog='pkgbot')
  sub = parser.add_subparsers(dest='command', required=True)

  p = sub.add_parser('detect', help='run nvchecker and update PKGBUILDs')
  p.add_argument('--packages', nargs='*')
  p.add_argument('--changed-since')
  p.add_argument('--proxy')
  p.set_defaults(func=cmd_detect)

  p = sub.add_parser('take', help='record built versions into state/oldver')
  p.add_argument('packages', nargs='+')
  p.set_defaults(func=cmd_take)

  p = sub.add_parser('publish', help='sign packages and update the repository database')
  p.add_argument('--work', required=True)
  p.add_argument('--artifacts', required=True)
  p.add_argument('--repo', required=True)
  p.add_argument('--release-tag')
  p.add_argument('--gh-repo', default=os.environ.get('GITHUB_REPOSITORY'))
  p.add_argument('--debug', action='store_true')
  p.set_defaults(func=cmd_publish)

  p = sub.add_parser('watch', help='check upstream branches and tags for notifications')
  p.add_argument('--state', type=Path, default=STATE_DIR / 'watch.json')
  p.add_argument('--dry-run', action='store_true')
  p.set_defaults(func=cmd_watch)

  p = sub.add_parser('check', help='validate package configuration')
  p.set_defaults(func=cmd_check)

  args = parser.parse_args(argv)
  args.func(args)


if __name__ == '__main__':
  main()
