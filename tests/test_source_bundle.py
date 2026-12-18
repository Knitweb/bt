"""Release kit from ``scripts/make_source_bundle.py`` (#116).

Every test builds its own small Git repository with fixed author and commit
dates, so the suite needs no network and does not depend on how CI checked out
this repository (a shallow clone has no full history to bundle).
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from urllib.parse import urlsplit

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "make_source_bundle.py"
COMMIT_DATE = "2026-01-02T03:04:05Z"
GIT_ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "BT Test", "GIT_AUTHOR_EMAIL": "bt@example.invalid", "GIT_AUTHOR_DATE": COMMIT_DATE,
    "GIT_COMMITTER_NAME": "BT Test", "GIT_COMMITTER_EMAIL": "bt@example.invalid", "GIT_COMMITTER_DATE": COMMIT_DATE,
}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], env=GIT_ENV, check=True, capture_output=True, text=True).stdout.strip()


def _build(repo: Path, output: Path, *extra: str) -> dict:
    subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(repo), "--output-dir", str(output), *extra],
        env=GIT_ENV, check=True, capture_output=True, text=True,
    )
    (manifest,) = output.glob("*.manifest.json")
    return json.loads(manifest.read_text())


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("bt\n")
    (repo / "src" / "bt").mkdir(parents=True)
    (repo / "src" / "bt" / "core.py").write_text("VALUE = 1\n")
    (repo / "scripts").mkdir()
    (repo / "scripts" / "run.sh").write_text("#!/bin/sh\necho bt\n")
    (repo / "scripts" / "run.sh").chmod(0o755)
    (repo / "docs").mkdir()
    (repo / "docs" / "latest.md").symlink_to("../README.md")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "release")
    _git(repo, "tag", "v0.1.0")
    return repo


def _files(output: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(output.iterdir())}


def test_two_builds_give_byte_identical_kits(repo, tmp_path):
    first = _build(repo, tmp_path / "out1")
    _build(repo, tmp_path / "out2")
    assert _files(tmp_path / "out1") == _files(tmp_path / "out2")
    commit = _git(repo, "rev-parse", "HEAD")
    name = f"bt-{commit[:12]}"
    assert sorted(_files(tmp_path / "out1")) == sorted(f"{name}.{kind}" for kind in ("bundle", "manifest.json", "sha256", "tar"))
    assert first["head_commit"] == commit and first["tree"] == _git(repo, "rev-parse", "HEAD^{tree}")
    assert first["tags"] == ["v0.1.0"]


def test_tarball_hash_depends_on_the_commit_only(repo, tmp_path):
    """Another clone, other file times and untracked junk give the same tarball bytes."""
    reference = _build(repo, tmp_path / "out1")["source_tarball"]["sha256"]
    clone = tmp_path / "second-machine"
    _git(tmp_path, "clone", "-q", str(repo), str(clone))
    for path in clone.rglob("*"):
        if path.is_file() and not path.is_symlink():
            os.utime(path, (1, 1))
    (clone / "__pycache__").mkdir()
    (clone / "__pycache__" / "core.cpython-312.pyc").write_bytes(b"junk")
    (clone / "src" / "bt" / "core.py").write_text("VALUE = 2\n")  # uncommitted edit
    _git(clone, "config", "core.autocrlf", "true")  # the Git for Windows default
    (clone / ".git" / "info" / "attributes").write_text("* text eol=crlf\n")
    with pytest.raises(subprocess.CalledProcessError) as refused:
        _build(clone, tmp_path / "dirty")
    assert "dirty working tree" in refused.value.stderr
    assert _build(clone, tmp_path / "out2", "--allow-dirty")["source_tarball"]["sha256"] == reference


def test_tarball_entries_are_sorted_and_normalised(repo, tmp_path):
    manifest = _build(repo, tmp_path / "out")
    prefix = manifest["source_tarball"]["prefix"]
    tar_path = tmp_path / "out" / manifest["source_tarball"]["file"]
    assert hashlib.sha256(tar_path.read_bytes()).hexdigest() == manifest["source_tarball"]["sha256"]
    with tarfile.open(tar_path) as tar:
        members = tar.getmembers()
        names = [member.name for member in members]
        assert names == sorted(names) == [prefix + name for name in ("README.md", "docs/latest.md", "scripts/run.sh", "src/bt/core.py")]
        assert all(".git" not in name.split("/") for name in names)
        assert {(m.uid, m.gid, m.uname, m.gname, m.mtime) for m in members} == {(0, 0, "", "", manifest["commit_time"])}
        modes = {member.name[len(prefix):]: member.mode for member in members}
        assert modes == {"README.md": 0o644, "docs/latest.md": 0o777, "scripts/run.sh": 0o755, "src/bt/core.py": 0o644}
        link = tar.getmember(prefix + "docs/latest.md")
        assert link.issym() and link.linkname == "../README.md"
        assert tar.extractfile(prefix + "src/bt/core.py").read() == b"VALUE = 1\n"


def test_bundle_restores_a_repository_that_passes_strict_fsck(repo, tmp_path):
    """#116 acceptance: bundle verify passes; a clone from it passes fsck --strict."""
    output = tmp_path / "out"
    manifest = _build(repo, output, "--mirror", "https://forge.example.org/knitweb/bt.git")
    bundle = output / manifest["bundle"]["file"]
    _git(repo, "bundle", "verify", str(bundle))
    restored = tmp_path / "restored"
    _git(tmp_path, "clone", "-q", str(bundle), str(restored))
    _git(restored, "fsck", "--strict")
    assert _git(restored, "rev-parse", "HEAD") == manifest["head_commit"]
    assert _git(restored, "tag") == "v0.1.0"
    routes = manifest["recovery_routes"]
    assert any(route["github"] is False for route in routes)
    commit_date = _git(repo, "show", "-s", "--format=%cd", "--date=format:%Y-%m-%d", "HEAD")
    assert {
        "name": "forge.example.org", "type": "mirror", "identifier": "https://forge.example.org/knitweb/bt.git",
        "github": False, "as_of": commit_date,
    } in routes
    sums = (output / f"{bundle.stem}.sha256").read_text().splitlines()
    assert sums == sorted(sums, key=lambda line: line.split("  ")[1])
    for line in sums:
        digest, name = line.split("  ")
        assert hashlib.sha256((output / name).read_bytes()).hexdigest() == digest


def test_recovery_routes_follow_the_declared_schema(repo, tmp_path):
    manifest = _build(repo, tmp_path / "out")
    for route in manifest["recovery_routes"]:
        assert {"name", "type", "identifier", "as_of", "github"} <= set(route)
        assert route["type"] in ("mirror", "p2p", "archive")


def test_placeholder_route_appears_without_a_non_github_mirror(repo, tmp_path):
    """#116: a manifest never claims a real recovery route exists when none was given."""
    manifest = _build(repo, tmp_path / "out")
    routes = manifest["recovery_routes"]
    assert len(routes) == 1
    (placeholder,) = routes
    assert placeholder["placeholder"] is True
    assert placeholder["github"] is False
    assert "docs/SOVEREIGN_DISTRIBUTION.md" in placeholder["fill_in"]
    # it must never resolve or be mistaken for a live address
    assert urlsplit_hostname_is_reserved_invalid(placeholder["identifier"])


def urlsplit_hostname_is_reserved_invalid(identifier: str) -> bool:
    host = urlsplit(identifier).hostname if "://" in identifier else identifier.split(":", 1)[0].rpartition("@")[2]
    return (host or "").lower().endswith(".invalid")


def test_placeholder_route_is_dropped_once_a_real_mirror_is_given(repo, tmp_path):
    manifest = _build(repo, tmp_path / "out", "--mirror", "https://forge.example.org/knitweb/bt.git")
    assert not any(route.get("placeholder") for route in manifest["recovery_routes"])


def test_placeholder_route_still_appears_with_only_a_github_mirror(repo, tmp_path):
    """A GitHub-only mirror list is not a non-GitHub recovery route."""
    manifest = _build(repo, tmp_path / "out", "--mirror", "https://github.com/Knitweb/bt.git")
    assert any(route.get("placeholder") for route in manifest["recovery_routes"])


@pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="ssh-keygen not available")
def test_signed_tag_is_recorded_when_the_tag_carries_a_signature(repo, tmp_path):
    assert _build(repo, tmp_path / "out1")["signed_tag"] is None  # v0.1.0 is a lightweight tag

    key = tmp_path / "id_ed25519"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    signers = tmp_path / "allowed_signers"
    signers.write_text(f"bt@example.invalid {key.with_suffix('.pub').read_text()}\n")
    subprocess.run(
        ["git", "-C", str(repo), "-c", "gpg.format=ssh", "-c", f"user.signingkey={key}",
         "-c", f"gpg.ssh.allowedSignersFile={signers}", "tag", "-s", "-m", "signed", "v0.2.0"],
        env=GIT_ENV, check=True, capture_output=True, text=True,
    )
    manifest = _build(repo, tmp_path / "out2")
    assert manifest["signed_tag"] == "v0.2.0"


def test_manifest_records_nothing_about_the_build_machine(repo, tmp_path):
    _git(repo, "remote", "add", "origin", "https://user:secret-token@example.org/bt.git")
    manifest = _build(repo, tmp_path / "out")
    text = json.dumps(manifest)
    assert "secret-token" not in text and str(tmp_path) not in text
    assert not {"created_at", "remotes", "git_version", "branch"} & set(manifest)


def test_sign_command_gets_the_checksum_file(repo, tmp_path):
    """The hook is the operator's tool; the script only passes it the .sha256 path."""
    hook = tmp_path / "fake_sign.py"
    hook.write_text("import sys, pathlib\np = pathlib.Path(sys.argv[-1])\n(p.parent / (p.name + '.sig')).write_text('signed ' + p.name)\n")
    output = tmp_path / "out"
    _build(repo, output, "--sign-command", f"{shlex.quote(sys.executable)} {shlex.quote(str(hook))}")
    (sums,) = output.glob("*.sha256")
    assert (output / f"{sums.name}.sig").read_text() == f"signed {sums.name}"


def test_tarball_hash_matches_one_built_on_another_machine(repo, tmp_path):
    """Recorded on macOS (Python 3.12, Git 2.39); CI on Linux must reproduce it byte for byte."""
    manifest = _build(repo, tmp_path / "out")
    assert manifest["source_tarball"]["sha256"] == "860e1dc955a3ba9e375fcb69761afb6676ef446acc38fa4165ef77d615d029dd"


@pytest.mark.parametrize(
    ("url", "github"),
    [
        ("https://github.com/Knitweb/bt.git", True),
        ("git@github.com:Knitweb/bt.git", True),
        ("ssh://git@GitHub.com/Knitweb/bt.git", True),
        ("https://codeberg.org/knitweb/bt.git", False),
        ("https://evil.example/github.com/bt.git", False),
        ("https://github.com.evil.example/bt.git", False),
        ("git@forge.example.org:knitweb/github.com.git", False),
    ],
)
def test_mirror_routes_are_flagged_github_by_host_only(url, github):
    spec = importlib.util.spec_from_file_location("make_source_bundle", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.is_github(url) is github
