# BT Sovereign Release Checklist

A BT release is sovereign-distributable only when every box below is ticked.
Each check is a command that anyone can run, and none needs GitHub. Run the
commands from a clean clone at the release commit. On macOS use
`shasum -a 256` where a command says `sha256sum`.

The background, and why GitHub is only one mirror among many, is in
[SOVEREIGN_DISTRIBUTION.md](SOVEREIGN_DISTRIBUTION.md).

## When to run this

Run the full checklist at every tagged release, and whenever a release kit is
about to be handed to someone outside the maintainers (an auditor, a mirror
operator, an archive). A kit built between releases (for a hotfix or a test)
only needs steps 1, 2 and 7.

## 1. Clean checkout

- [ ] The release commit is checked out and the work tree is clean:

```bash
git rev-parse HEAD           # the release commit
git status --porcelain       # no output
```

## 2. Tests green

- [ ] The full suite passes:

```bash
python -m pip install -e . pytest
python -m pytest -q
```

## 3. Conformance green

- [ ] The transport conformance suites pass:

```bash
python -m pytest -q tests/test_transport_conformance.py tests/test_ble_conformance.py
```

## 4. Licence and NOTICE present

- [ ] Both files are in the release tree:

```bash
test -f LICENSE && test -f NOTICE && echo present
```

## 5. No secrets

- [ ] No private keys or tokens appear anywhere in the history. The Git
  bundle carries every commit, so scan the whole history, not only the tip.
  Both commands must print nothing:

```bash
git rev-list --all | xargs git grep -nIE \
  -e '-----BEGIN [A-Z ]*PRIVATE KEY' \
  -e 'gh[pousr]_[A-Za-z0-9]{36}' -e 'github_pat_[A-Za-z0-9_]{20,}' \
  -e 'AKIA[0-9A-Z]{16}' -e 'xox[abprs]-[A-Za-z0-9-]{10,}' -e 'sk-[A-Za-z0-9_-]{20,}'
git log --all --name-only --format= | sort -u | grep -E \
  '(^|/)(\.env[^/]*|id_(rsa|ed25519|ecdsa)[^/]*|[^/]*\.(pem|key|p12|pfx|jks|keystore))$'
```

  The patterns look for key headers and known token prefixes, not for long
  hex strings: message IDs, test keys and hashes in this repository are hex.
  If `gitleaks` is installed, `gitleaks git .` is a useful second opinion.

## 6. Pinned dependencies

- [ ] The exact versions the release was tested with are recorded and
  published with the kit:

```bash
python -m pip freeze --exclude-editable > dist/bt-<commit>.requirements.txt
```

- [ ] Every runtime dependency in `pyproject.toml` is pinned to one version,
  or installed from a lock file with hashes
  (`pip install --require-hashes -r <lock file>`).

## 7. Release kit built

- [ ] The kit is built from the clean checkout:

```bash
python scripts/make_source_bundle.py --mirror <non-GitHub mirror URL>
```

  This writes four files to `dist/`, all named after the first 12 characters
  of the commit:

  - `bt-<commit>.tar`: the source tree. Its bytes depend only on the commit,
    so this is the hash a second machine reproduces.
  - `bt-<commit>.bundle`: the full history for `git clone`. Its bytes depend
    on the Git version, so it is checked with `git bundle verify` and the
    commit hash.
  - `bt-<commit>.manifest.json`: the commit, tree, hashes, recovery routes
    and restore commands.
  - `bt-<commit>.sha256`: checksums of the three files above.

  Each entry in the manifest's `recovery_routes` list follows one schema:
  `name`, `type` (`mirror`, `p2p` or `archive`), `identifier` (a URL or other
  locator), `as_of` (the release commit's date) and `github` (always `false`
  for a route in this list). When `--mirror` is not given, or every mirror
  given is on GitHub, the script fills this list with a single placeholder
  route on the reserved `.invalid` domain, flagged `"placeholder": true`, so
  the manifest cannot be mistaken for one with a working non-GitHub route.
  Pass real routes before publishing a release kit:

```bash
python scripts/make_source_bundle.py \
  --mirror ssh://git@<your Forgejo or SSH mirror host>/knitweb/bt.git \
  --mirror <a Radicle repository ID, IPFS CID or Software Heritage SWHID>
```

- [ ] The bundle restores a repository that passes a strict check:

```bash
cd dist
sha256sum -c bt-<commit>.sha256
git clone bt-<commit>.bundle bt-restored
git -C bt-restored bundle verify ../bt-<commit>.bundle
git -C bt-restored fsck --strict
git -C bt-restored rev-parse HEAD   # equals head_commit in the manifest
```

## 8. Hash reproduced on a second machine

- [ ] A second operator, on a machine they control, clones the release commit
  from a route other than the first operator's, ideally not GitHub. They then
  build the kit and get the same tarball hash:

```bash
python scripts/make_source_bundle.py
sha256sum dist/bt-<commit>.tar   # equals source_tarball.sha256 in the first manifest
```

  Only the `.tar` hash must match. The bundle and manifest hashes may differ
  between Git versions.

## 9. Signed

- [ ] The release tag or commit is signed by a known maintainer, and the
  signature verifies:

```bash
git tag -v <tag>        # or: git verify-commit HEAD
```

- [ ] The checksum file is signed. The script runs whatever signing tool it
  is given, with the `.sha256` path as the last argument. It never reads a
  key itself:

```bash
python scripts/make_source_bundle.py --sign-command "ssh-keygen -Y sign -n file -f <maintainer key>"
ssh-keygen -Y verify -f <allowed signers> -I <maintainer> -n file \
  -s dist/bt-<commit>.sha256.sig < dist/bt-<commit>.sha256
```

## 10. Published outside GitHub

- [ ] The `.tar` hash is published somewhere other than GitHub.
- [ ] At least two non-GitHub Git mirrors hold the release commit:

```bash
git ls-remote <mirror URL> HEAD   # shows the release commit
```

- [ ] At least one P2P route is announced: a Radicle ID, an IPFS CID or a
  BitTorrent info hash.
- [ ] The release is submitted to Software Heritage or another public archive.
- [ ] The website links to recovery instructions that do not use GitHub.

## Where the kit is stored

- **Local.** Every maintainer who builds a release kit keeps `dist/bt-<commit>.*`
  on their own machine (or encrypted offline storage); `dist/` is gitignored,
  so these files are never committed to this repository.
- **Off-GitHub (at least one location).** Copy the same four files to a route
  that does not depend on GitHub, chosen from
  [SOVEREIGN_DISTRIBUTION.md](SOVEREIGN_DISTRIBUTION.md) layers L2-L5: a
  Knitweb-owned mirror forge, a bare SSH host, a Radicle seed, an IPFS pin, or
  a Software Heritage submission. Record the route actually used as a
  `--mirror` argument so it lands in the manifest instead of the placeholder.
  As of this checklist's current version no such mirror is live yet (see
  "Current gaps" below); until one is, the manifest documents that gap in
  place of inventing a URL.

## Recipient verification (copy-pasteable)

Anyone who receives a `bt-<commit>.bundle` and `bt-<commit>.manifest.json`,
from GitHub or any other route, can verify and restore them with only Git and
`jq`/`python3`, no network access required:

```bash
# 1. the bundle is a well-formed, complete Git bundle
git bundle verify bt-<commit>.bundle

# 2. a clone from it is a whole, uncorrupted repository
git clone bt-<commit>.bundle restored && git -C restored fsck --strict

# 3. the manifest names the commit that was restored, and at least one
#    non-GitHub recovery route
git -C restored rev-parse HEAD                      # equals head_commit below
python3 -c "import json,sys; m=json.load(open('bt-<commit>.manifest.json')); \
print(m['head_commit']); print(m['recovery_routes'])"
```

All three must pass before trusting the kit as a recovery route.

## Current gaps

As of this checklist's current version, these boxes cannot be ticked yet.
Each one needs a decision from the owner:

- Dependencies are lower bounds only (`cryptography>=48.0.1`), and there is no
  lock file. CI installs `pytest` unpinned.
- No non-GitHub mirror is configured yet, so by default the manifest's only
  recovery route is the documented placeholder on the `.invalid` domain,
  flagged `"placeholder": true`, until a real `--mirror` is passed.
- Release tags are not signed yet.
- No event log route (which event log a release ships, and how it is
  verified off GitHub) has been decided yet.
