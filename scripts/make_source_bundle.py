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
from pathlib import Path
from urllib.parse import urlsplit

NON_GITHUB_ROUTES_TO_ADD = [
    "Knitweb-owned Forgejo mirror",
    "bare SSH mirror",
    "Radicle repository ID",
    "IPFS CID with multiple pins",
    "BitTorrent info hash with web seeds",
    "Software Heritage SWHID",
]


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def is_github(url: str) -> bool:
    """True when the host of ``url`` (a URL or scp-style ``user@host:path``) is github.com."""
    host = urlsplit(url).hostname if "://" in url else url.split(":", 1)[0].rpartition("@")[2]
    host = (host or "").lower().rstrip(".")
    return host == "github.com" or host.endswith(".github.com")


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
        help="a Git mirror or other route that holds this commit; repeatable",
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
    branch = git(repo, "branch", "--show-current")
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

    manifest = {
        "project": "BT",
        "repository": "Knitweb/bt",
        "head_commit": commit,
        "tree": tree,
        "commit_time": commit_time,
        "tags": sorted(tags),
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
        "recovery_routes": [
            {"route": "git bundle file", "locator": bundle_path.name, "github": False},
            {"route": "source tarball file", "locator": tar_path.name, "github": False},
            *({"route": "mirror", "locator": url, "github": is_github(url)} for url in sorted(set(args.mirror))),
        ],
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
        "non_github_routes_to_add": NON_GITHUB_ROUTES_TO_ADD,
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
