"""Build a BT release kit that can be verified and restored without GitHub (#116).

From the commit at HEAD this writes, into ``--output-dir`` (default ``dist``):

- ``bt-<commit>.tar``: the source tree of the commit, byte-reproducible on any
  machine. Entries are sorted by path; every mtime is the commit time; uid and
  gid are 0 with empty owner names; modes are 0644 or 0755; there is no
  ``.git`` and nothing untracked. Its SHA-256 is the hash a second machine
  must reproduce. It is not compressed, because compressors differ in output
  between builds of zlib.
- ``bt-<commit>.bundle``: a Git bundle with HEAD, the current branch and tags,
  for a full clone with history. Its bytes depend on the Git version, so it
  is checked with ``git bundle verify`` and the commit hash, not by hash alone.
- ``bt-<commit>.manifest.json``: commit, tree, hashes, recovery routes and
  restore commands. It records nothing about the machine that built it.
- ``bt-<commit>.sha256``: the three files above in ``sha256sum -c`` format.

``--sign-command`` runs a signing tool of the operator's choice with the
``.sha256`` path as its last argument; this script never reads a key.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import shlex
import subprocess
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

# A recovery route an operator has not configured yet. ``mirror.invalid`` is on
# the IANA-reserved ``.invalid`` TLD (RFC 2606), so this can never resolve or be
# mistaken for a live address; see docs/SOVEREIGN_DISTRIBUTION.md L2-L5 for the
# real mirror, P2P and archive routes this is a stand-in for.
PLACEHOLDER_ROUTE = {
    "name": "Non-GitHub mirror (placeholder — not yet configured)",
    "type": "mirror",
    "identifier": "ssh://git@mirror.invalid/knitweb/bt.git",
    "github": False,
    "placeholder": True,
    "fill_in": (
        "Replace this entry with a real mirror, Radicle ID or archive "
        "identifier before relying on this manifest for recovery; see "
        "docs/SOVEREIGN_DISTRIBUTION.md sections L2-L5."
    ),
}


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def is_github(url: str) -> bool:
    """True when the host of ``url`` (a URL or scp-style ``user@host:path``) is github.com."""
    host = urlsplit(url).hostname if "://" in url else url.split(":", 1)[0].rpartition("@")[2]
    host = (host or "").lower().rstrip(".")
    return host == "github.com" or host.endswith(".github.com")


def signed_tag_at(repo: Path, commit: str) -> str | None:
    """The first annotated tag at ``commit`` that carries a PGP or SSH signature, or ``None``.

    Deliberately does not call ``git tag -v``: that needs a keyring or an
    allowed-signers file, which a build machine (or CI) may not have. Whether
    the signature actually verifies is for a release reviewer to check, per
    docs/SOVEREIGN_RELEASE_CHECKLIST.md step 9.
    """
    for name in git(repo, "tag", "--points-at", commit).split():
        ref = f"refs/tags/{name}"
        if git(repo, "cat-file", "-t", ref) != "tag":
            continue  # a lightweight tag is just a ref; it cannot carry a signature
        body = subprocess.check_output(["git", "-C", str(repo), "cat-file", "tag", name], text=True)
        if "-----BEGIN " in body:
            return name
    return None


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def source_tarball(repo: Path, commit: str, prefix: str, mtime: int) -> bytes:
    """The tracked tree of ``commit`` as a tar whose bytes depend only on that commit.

    File contents are the raw Git blobs. ``git archive`` is not used: it applies
    line-ending settings such as ``core.autocrlf`` (on by default in Git for
    Windows) and ``.git/info/attributes``, which differ between machines.
    """
    git_cmd = ["git", "-C", str(repo)]
    listing = subprocess.check_output([*git_cmd, "ls-tree", "-r", "-z", "--full-tree", commit])
    entries = []
    for record in filter(None, listing.split(b"\0")):
        meta, path = record.split(b"\t", 1)
        mode, kind, sha = meta.split()
        if kind == b"blob":  # a submodule is a commit, not part of this tree's source
            entries.append((path.decode(), mode, sha))
    batch = subprocess.run(
        [*git_cmd, "cat-file", "--batch"], input=b"".join(sha + b"\n" for _, _, sha in entries),
        check=True, capture_output=True,
    ).stdout
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w", format=tarfile.PAX_FORMAT) as tar:
        position = 0
        blobs = []
        for path, mode, _ in entries:
            header_end = batch.index(b"\n", position)
            size = int(batch[position:header_end].split()[2])
            blobs.append((path, mode, batch[header_end + 1:header_end + 1 + size]))
            position = header_end + 1 + size + 1
        for path, mode, data in sorted(blobs, key=lambda blob: blob[0].encode()):
            info = tarfile.TarInfo(prefix + path)
            info.mtime = mtime
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            if mode == b"120000":
                info.type, info.linkname, info.mode = tarfile.SYMTYPE, data.decode(), 0o777
                tar.addfile(info)
            else:
                info.size, info.mode = len(data), 0o755 if mode == b"100755" else 0o644
                tar.addfile(info, io.BytesIO(data))
    return output.getvalue()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create a reproducible BT source tarball, Git bundle and manifest.")
    parser.add_argument("--repo", default=".", help="Git work tree to release (default: current directory)")
    parser.add_argument("--output-dir", default="dist", help="directory for the release kit")
    parser.add_argument(
        "--allow-dirty", action="store_true",
        help="allow uncommitted changes; the kit is still built from HEAD only",
    )
    parser.add_argument(
        "--mirror", action="append", default=[], metavar="URL",
        help=(
            "a Git mirror or other route that holds this commit; repeatable. "
            "When no non-GitHub mirror is given, the manifest gets a placeholder "
            "route instead of claiming none is needed."
        ),
    )
    parser.add_argument(
        "--sign-command", metavar="CMD",
        help="signing tool to run with the .sha256 path as its last argument, e.g. 'ssh-keygen -Y sign -n file -f KEY'",
    )
    args = parser.parse_args(argv)
    repo = Path(args.repo)

    if git(repo, "status", "--porcelain") and not args.allow_dirty:
        raise SystemExit("refusing to bundle a dirty working tree; commit changes or pass --allow-dirty")

    commit = git(repo, "rev-parse", "HEAD")
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    commit_time = int(git(repo, "show", "-s", "--format=%ct", "HEAD"))
    tags = git(repo, "tag", "--points-at", "HEAD").split()
    signed_tag = signed_tag_at(repo, commit)
    branch = git(repo, "branch", "--show-current")
    # The commit's own date, not wall-clock time: two builds of the same commit
    # must be byte-identical, and the manifest records nothing about the
    # machine or moment that built it (see test_manifest_records_nothing_about_the_build_machine).
    as_of = datetime.fromtimestamp(commit_time, timezone.utc).date().isoformat()
    name = f"bt-{commit[:12]}"

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    tar_path = output_dir / f"{name}.tar"
    bundle_path = output_dir / f"{name}.bundle"
    manifest_path = output_dir / f"{name}.manifest.json"
    sums_path = output_dir / f"{name}.sha256"

    tar_path.write_bytes(source_tarball(repo, commit, f"{name}/", commit_time))
    refs = ["HEAD", *([f"refs/heads/{branch}"] if branch else []), "--tags"]
    subprocess.check_call(
        ["git", "-C", str(repo), "-c", "pack.threads=1", "bundle", "create", "-q", str(bundle_path.resolve()), *refs]
    )
    bundle_heads = sorted(git(repo, "bundle", "list-heads", str(bundle_path.resolve())).splitlines())

    mirror_routes = [
        {
            "name": urlsplit(url).hostname or url,
            "type": "mirror",
            "identifier": url,
            "github": is_github(url),
        }
        for url in sorted(set(args.mirror))
    ]
    recovery_routes = [{**route, "as_of": as_of} for route in mirror_routes]
    if not any(not route["github"] for route in recovery_routes):
        # No real non-GitHub route was given: say so plainly with a placeholder
        # instead of a manifest that looks recovery-ready but is not (#116).
        recovery_routes.append({**PLACEHOLDER_ROUTE, "as_of": as_of})

    manifest = {
        "project": "BT",
        "repository": "Knitweb/bt",
        "head_commit": commit,
        "tree": tree,
        "commit_time": commit_time,
        "tags": sorted(tags),
        "signed_tag": signed_tag,
        "source_tarball": {
            "file": tar_path.name,
            "sha256": sha256_file(tar_path),
            "bytes": tar_path.stat().st_size,
            "prefix": f"{name}/",
            "reproducible": True,
        },
        "bundle": {
            "file": bundle_path.name,
            "sha256": sha256_file(bundle_path),
            "bytes": bundle_path.stat().st_size,
            "heads": bundle_heads,
            "reproducible": False,
        },
        "recovery_routes": recovery_routes,
        "authority_rule": [
            "Verify the commit hash.",
            "Verify the signed tag when present.",
            "Verify the bundle SHA-256.",
            "Reproduce the source tarball SHA-256 from the commit on a second machine.",
            "Recover from any mirror or bundle with matching Git objects.",
        ],
        "restore_commands": [
            f"sha256sum -c {sums_path.name}",
            f"git clone {bundle_path.name} bt-restored",
            f"git -C bt-restored bundle verify ../{bundle_path.name}",
            "git -C bt-restored fsck --strict",
            f"git -C bt-restored checkout {commit}",
            f"tar -xf {tar_path.name}",
        ],
    }
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")

    files = sorted((tar_path, bundle_path, manifest_path), key=lambda path: path.name)
    sums_path.write_text("".join(f"{sha256_file(path)}  {path.name}\n" for path in files))
    if args.sign_command:
        subprocess.check_call([*shlex.split(args.sign_command), str(sums_path)])

    print(f"source tarball: {tar_path}")
    print(f"sha256: {manifest['source_tarball']['sha256']}")
    print(f"bundle: {bundle_path}")
    print(f"manifest: {manifest_path}")
    print(f"checksums: {sums_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
