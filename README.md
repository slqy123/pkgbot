# pkgbot

An Arch Linux package repository built and published automatically by GitHub
Actions.

## Usage

Add the repository to `/etc/pacman.conf`:

```
[sitiyou]
Server = https://github.com/slqy123/pkgbot/releases/download/packages
```

Packages, the repository database and the signing key are all assets of a
single fixed-tag GitHub Release. Import and locally sign the repository key
once, so `pacman` trusts the signed packages:

```bash
curl -fsSLO https://github.com/slqy123/pkgbot/releases/download/packages/sitiyou.gpg
sudo pacman-key --add sitiyou.gpg
sudo pacman-key --lsign-key "$(gpg --show-keys --with-colons sitiyou.gpg | awk -F: '/^fpr/{print $10; exit}')"
```

Then install packages:

```bash
sudo pacman -Sy
sudo pacman -S <package>
```

---

# pkgbot (the builder)

The tool that produces the repository above. It runs entirely on GitHub
Actions: it checks upstream versions with
[nvchecker](https://nvchecker.readthedocs.io/), updates PKGBUILDs, builds each
package in a clean Arch container, signs the results, and publishes them as
assets of a single fixed-tag GitHub Release.

## Adding a package

Create `packages/<pkgbase>/` containing the `PKGBUILD` and a `pkg.yaml`:

```yaml
strategy: github-release
update_on:
  - source: github
    github: owner/project
    use_latest_release: true
    prefix: v
```

`update_on` entries are passed to nvchecker verbatim. `strategy` selects how the
PKGBUILD is kept up to date:

| strategy | upstream | PKGBUILD update |
| --- | --- | --- |
| `aur` | `source: aur` | build directly from a pinned AUR Git commit |
| `github-release` | any nvchecker source | set `pkgver`, reset `pkgrel`, refresh checksums |
| `vcs` | `source: git` with `use_commit: true` | run `pkgver()` and bump `pkgrel` when unchanged |
| `none` | — | never updated automatically |

For an AUR package, only `packages/<pkgbase>/pkg.yaml` is needed:

```yaml
strategy: aur
update_on:
  - source: aur
    aur: example
```

Use the AUR package base name, including for split packages. Changes to the AUR
Git repository trigger builds even if the package version is unchanged. Builds
use the exact detected commit without storing AUR packaging files here. Failed
builds are retried on the next check. Existing locally copied AUR packaging
files can be removed when switching to this mode.

AUR dependencies must be provided separately; they are not imported automatically.
For VCS packages, this mode follows AUR packaging changes, not commits in the
project's source repository. AUR PKGBUILDs execute code: only add maintainers you
trust.

`strategy: none` packages are built only when their directory is changed or when
the workflow is dispatched manually.

Set `enabled: false` in `pkg.yaml` to temporarily disable a package. Disabled
packages are skipped during version checks, updates, and CI builds, even when
explicitly selected manually. Existing published packages and version records
are retained. Remove the setting or set `enabled: true` to re-enable it.

Optional `repo_depends` lists other packages in this repository that must be
available when building.

## Rebase GitHub forks

List the forks you want to rebase in [rebase.yaml](rebase.yaml). The workflow
uses each fork's GitHub parent and the two repositories' default branches.
Use `upstream`, `upstream_branch` or `fork_branch` to override those settings.

Set `weekly: true` on a fork to rebase and push it automatically every Sunday
at 00:00 UTC. Scheduled runs skip manual review and use the same upstream
check and explicit push lease as manual runs. Forks without this setting
remain manual. A failed rebase leaves the remote branch unchanged.

Create a repository secret named `REBASE_PAT_<OWNER>` for each fork owner.
Uppercase the owner and replace hyphens with underscores. For example,
`sitiyou/helix` uses `REBASE_PAT_SITIYOU`. Scope the PAT to the repositories
it should update. Rewriting a fork branch requires Contents write permission
and follows the target repository's branch rules. Changes to workflow files
may also require Workflows write permission.

Run **Rebase** in the Actions tab with mode `plan` to preview changes to every
configured fork or one selected `repo`. The summary includes both branch
heads, the candidate commit, any patch differences, and a plan digest.

To publish a reviewed candidate, run the same workflow with mode `apply`, the
target `repo`, and the summary's `plan` digest. The workflow recomputes the
candidate and checks it against the reviewed plan. An explicit push lease
protects the fork branch if it moves in the meantime. A conflict, a patch that
becomes empty, or fork-only merge commits require manual review. Replayed
commits are unsigned.

## GPG signing key

Every package and the repository database are signed. Create a dedicated,
passphrase-less key for CI in a temporary keyring, so it never touches your
personal one:

```bash
export GNUPGHOME=$(mktemp -d)
chmod 700 "$GNUPGHOME"

cat > /tmp/ci-key.params <<'EOF'
%no-protection
Key-Type: eddsa
Key-Curve: ed25519
Name-Real: pkgbot signing
Name-Email: pkgbot@example.com
Expire-Date: 0
%commit
EOF

gpg --batch --gen-key /tmp/ci-key.params
gpg --list-secret-keys --with-colons | awk -F: '/^fpr/{print $10; exit}'
gpg --armor --export-secret-keys pkgbot@example.com > /tmp/ci-key.asc
```

Register the key as repository secrets:

```bash
gh secret set GPG_PRIVATE_KEY < /tmp/ci-key.asc
gh secret set SIGNING_KEY --body 'pkgbot@example.com'
```

Then delete the temporary material — a passphrase-less secret key must not leak:

```bash
gpgconf --kill gpg-agent 2>/dev/null
rm -rf "$GNUPGHOME" /tmp/ci-key.asc /tmp/ci-key.params
```

The workflow imports `GPG_PRIVATE_KEY`, signs every package and both database
files, and uploads the public key to the Release as `<repo-name>.gpg`. Consumers
import that file as shown in [Usage](#usage). `SIGNING_KEY` is optional and
defaults to the only key in the keyring.

## Configuration

- `REPO_NAME` — repository name: the `pacman.conf` section name and the
  `<name>.db` file; defaults to the GitHub repository name.
- `RELEASE_TAG` — tag of the Release that holds all assets; defaults to
  `packages`.
- `DEBUG_PACKAGES` — set to `1` to also build `-debug` packages; defaults to
  release packages only.
- `GPG_PRIVATE_KEY`, `SIGNING_KEY` — see [GPG signing key](#gpg-signing-key).

Set the first three as repository variables (Settings → Secrets and variables →
Actions → Variables):

```bash
gh variable set REPO_NAME --body myrepo
gh variable set RELEASE_TAG --body packages
gh variable set DEBUG_PACKAGES --body 1
```

## Running locally

On an Arch system with `nvchecker`, `python-yaml` and `python-tomli-w` installed:

```bash
python -m pkgbot check                        # validate configuration
python -m pkgbot detect --packages <pkgbase>  # check upstream, update PKGBUILD
bash scripts/build.sh <pkgbase>               # build in the current environment
```

## Workflows

- `update.yml` — scheduled (daily) and manual version check, matrix build, and
  publish to the fixed-tag Release.
- `check.yml` — validates package configuration on pull requests.
