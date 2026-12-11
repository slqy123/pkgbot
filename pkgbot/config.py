from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ROOT = Path(os.environ.get('PKGBOT_ROOT') or Path(__file__).resolve().parent.parent)
PACKAGES_DIR = ROOT / 'packages'
STATE_DIR = ROOT / 'state'
OLDVER = STATE_DIR / 'oldver'
NEWVER = STATE_DIR / 'newver'
NVCHECKER_TOML = STATE_DIR / 'nvchecker.toml'
NVCHECKER_KEYFILE = STATE_DIR / 'nvchecker_keyfile.toml'
DETECT_OUTPUTS = STATE_DIR / 'detect.outputs'

STRATEGIES = ('aur', 'github-release', 'vcs', 'none')
VCS_SUFFIXES = ('-git', '-hg', '-svn', '-bzr')


@dataclass
class WatchSource:
  git: str
  branch: str | None
  events: tuple[str, ...]


@dataclass
class Package:
  pkgbase: str
  path: Path
  strategy: str
  update_on: list[dict] = field(default_factory=list)
  repo_depends: list[str] = field(default_factory=list)
  enabled: bool = True
  watch_on: list[WatchSource] = field(default_factory=list)


def _load_watch_sources(pkgbase: str, entries: object) -> list[WatchSource]:
  if not isinstance(entries, list):
    raise ValueError(f'{pkgbase}: watch_on must be a list')

  sources = []
  seen = set()
  for index, entry in enumerate(entries, 1):
    where = f'{pkgbase}: watch_on entry {index}'
    if not isinstance(entry, dict) or entry.keys() - {'git', 'branch', 'events'}:
      raise ValueError(f'{where} must contain git, events, and optionally branch')
    git = entry.get('git')
    if not isinstance(git, str) or not git.strip():
      raise ValueError(f'{where} requires a Git repository URL')
    branch = entry.get('branch')
    if branch is not None and (not isinstance(branch, str) or not branch.strip()):
      raise ValueError(f'{where} branch must be a non-empty string')
    events = entry.get('events')
    if not isinstance(events, list) or not events or any(
      event not in ('commit', 'tag') for event in events
    ) or len(set(events)) != len(events):
      raise ValueError(f'{where} events must list commit, tag, or both')
    if 'commit' in events and branch is None:
      raise ValueError(f'{where} requires a branch for commit updates')
    key = (git, branch)
    if key in seen:
      raise ValueError(f'{where} duplicates a Git repository and branch')
    seen.add(key)
    sources.append(WatchSource(git, branch, tuple(events)))
  return sources


def load_package(pkgbase: str) -> Package:
  path = PACKAGES_DIR / pkgbase
  conf_path = path / 'pkg.yaml'
  if not conf_path.is_file():
    raise ValueError(f'{pkgbase}: missing pkg.yaml')
  with conf_path.open() as f:
    conf = yaml.safe_load(f) or {}

  enabled = conf.get('enabled', True)
  if not isinstance(enabled, bool):
    raise ValueError(f'{pkgbase}: enabled must be a boolean')

  strategy = conf.get('strategy')
  if strategy not in STRATEGIES:
    raise ValueError(f'{pkgbase}: strategy must be one of {STRATEGIES}, got {strategy!r}')

  update_on = conf.get('update_on') or []
  if not isinstance(update_on, list) or not all(isinstance(x, dict) for x in update_on):
    raise ValueError(f'{pkgbase}: update_on must be a list of dicts')
  if strategy == 'aur':
    if len(update_on) != 1 or update_on[0].get('source') != 'aur':
      raise ValueError(f'{pkgbase}: aur strategy requires one source: aur entry')
    name = update_on[0].get('aur') or pkgbase
    if not isinstance(name, str) or not name or any(c not in 'abcdefghijklmnopqrstuvwxyz0123456789@._+-' for c in name) or name.startswith('-'):
      raise ValueError(f'{pkgbase}: invalid AUR pkgbase')
  if strategy != 'none' and not update_on:
    raise ValueError(f'{pkgbase}: update_on is required for strategy {strategy!r}')

  watch_on = []
  watch_path = path / 'watch.yaml'
  if watch_path.exists():
    with watch_path.open() as f:
      watch_conf = yaml.safe_load(f)
    if not isinstance(watch_conf, dict) or set(watch_conf) != {'watch_on'}:
      raise ValueError(f'{pkgbase}: watch.yaml must contain watch_on')
    watch_on = _load_watch_sources(pkgbase, watch_conf['watch_on'])

  return Package(
    pkgbase = pkgbase,
    path = path,
    strategy = strategy,
    update_on = update_on,
    repo_depends = list(conf.get('repo_depends') or []),
    enabled = enabled,
    watch_on = watch_on,
  )


def load_packages() -> list[Package]:
  if not PACKAGES_DIR.is_dir():
    return []
  return [
    load_package(d.name)
    for d in sorted(PACKAGES_DIR.iterdir())
    if (d / 'pkg.yaml').is_file()
  ]
