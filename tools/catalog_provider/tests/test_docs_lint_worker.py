# SPDX-License-Identifier: MIT
"""Tests for the shipped DocsLintWorker.

No test here uses the network. The fetch step is replaced by a fake, or by a
copy of a small repository built on the spot with local git commands.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from catalog_provider import workers
from catalog_provider.workers import (
    DocsLintWorker,
    Limits,
    OrderRejected,
    RepoRequest,
    RepoSnapshot,
    build_report,
    fetch_commit,
    lint_markdown,
    lint_snapshot,
    parse_order_note,
    snapshot_from_git_dir,
    validate_repo_url,
)
from conftest import COMMIT, DEFAULT_NOTE, REPO_URL, FakeFetcher, demo_snapshot


# -- the order note ---------------------------------------------------------


def test_parse_order_note_accepts_https_repo_and_full_commit():
    req = parse_order_note(f"please check\nRepo: {REPO_URL}.git\nCommit: {COMMIT.upper()}\nthanks")
    assert req == RepoRequest(url=f"{REPO_URL}.git", commit=COMMIT)


@pytest.mark.parametrize(
    "repo",
    [
        "/etc/ssh",
        "/",
        ".",
        "../..",
        "~/secrets",
        "C:\\Users\\op",
        "file:///etc",
        "file://localhost/etc/passwd",
        "http://github.com/example/demo",
        "git://github.com/example/demo",
        "ssh://git@github.com/example/demo",
        "git@github.com:example/demo.git",
        "ext::sh",
        "https://user:pw@github.com/example/demo",
        "https://github.com:8443/example/demo",
        "https://github.com/example/demo?x=1",
        "https://github.com/example/demo#frag",
        "https://github.com/example",
        "https://github.com/example/../../etc",
        "https://127.0.0.1/example/demo",
        "https://localhost/example/demo",
        "https://192.168.0.160/example/demo",
        "https://evil.example/example/demo",
        "https://github.com.evil.example/example/demo",
        "https://github.com/a/b%2F..%2Fc",
        "--upload-pack=id",
    ],
)
def test_parse_order_note_refuses_anything_but_public_https(repo):
    with pytest.raises(OrderRejected):
        parse_order_note(f"repo: {repo}\ncommit: {COMMIT}")


@pytest.mark.parametrize("commit", ["main", "HEAD", "abc123", "0123456", COMMIT[:-1], COMMIT + "0", "--all", "g" * 40])
def test_parse_order_note_refuses_anything_but_a_full_commit_hash(commit):
    with pytest.raises(OrderRejected):
        parse_order_note(f"repo: {REPO_URL}\ncommit: {commit}")


@pytest.mark.parametrize("note", ["", "   ", None, 7, "just a path", f"repo: {REPO_URL}", f"commit: {COMMIT}"])
def test_parse_order_note_refuses_incomplete_notes(note):
    with pytest.raises(OrderRejected):
        parse_order_note(note)


def test_validate_repo_url_allowlist_is_configurable():
    hosts = frozenset({"git.example.org"})
    assert validate_repo_url("https://git.example.org/a/b/", hosts) == "https://git.example.org/a/b"
    with pytest.raises(OrderRejected):
        validate_repo_url("https://github.com/a/b", hosts)


# -- the lint ---------------------------------------------------------------


def _lint(text, path="docs/page.md", paths=("docs/page.md", "docs/other.md", "docs/img/a.png", "README.md", "src/x.py")):
    paths = frozenset(paths)
    return lint_markdown(path, text, paths, workers._directories(paths))


def test_good_relative_links_are_not_reported():
    text = (
        "[a](other.md) [b](./other.md#section) [c](../README.md) [d](/src/x.py)\n"
        "![img](img/a.png \"title\") [dir](img/) [dir2](../docs) [e](<other.md>)\n"
        "[ref]: other.md\n"
    )
    assert _lint(text) == []


def test_external_anchor_and_mail_links_are_skipped():
    text = "[a](https://example.org/x.md) [b](#top) [c](mailto:a@b.c) [d](//cdn.example/x) [e](tel:123)\n"
    assert _lint(text) == []


def test_broken_relative_links_are_reported_with_line_numbers():
    text = "ok\n[a](missing.md)\n\n![x](img/none.png) and [y](../nope/z.md#h)\n[ref]: gone.md\n"
    found = _lint(text)
    assert [(f.line, f.kind) for f in found] == [(2, "broken-link"), (4, "broken-link"), (4, "broken-link"), (5, "broken-link")]
    assert "docs/missing.md" in found[0].detail
    assert "docs/img/none.png" in found[1].detail
    assert "nope/z.md" in found[2].detail


def test_link_that_leaves_the_repository_is_reported():
    (finding,) = _lint("[x](../../../etc/passwd)\n")
    assert finding.kind == "broken-link" and "outside the repository" in finding.detail


def test_percent_encoded_link_is_decoded():
    paths = ("docs/page.md", "docs/my file.md")
    assert _lint("[x](my%20file.md)\n", paths=paths) == []


def test_links_inside_code_are_ignored():
    text = "`[a](missing.md)`\n\n```\n[b](missing.md)\n```\n\n    [c](missing.md)\n\n~~~text\n[d](missing.md)\n~~~\n"
    assert _lint(text) == []


def test_unclosed_fence_is_reported_at_the_opening_line():
    (finding,) = _lint("intro\n\n```python\nprint(1)\n\nmore text\n")
    assert (finding.line, finding.kind) == (3, "unclosed-fence")


def test_closed_and_nested_fences_are_fine():
    text = "````md\n```\ninner\n```\n````\n\n~~~\n```\n~~~\n\n```sh\nls\n```\n"
    assert _lint(text) == []


def test_shorter_or_different_fence_does_not_close():
    (finding,) = _lint("````\ncode\n```\n")
    assert finding.kind == "unclosed-fence" and finding.line == 1
    (finding,) = _lint("```\ncode\n~~~\n")
    assert finding.kind == "unclosed-fence"


def test_lint_snapshot_and_report_for_demo_repo():
    snapshot = demo_snapshot()
    findings = lint_snapshot(snapshot)
    assert [(f.path, f.line, f.kind) for f in findings] == [
        ("README.md", 3, "broken-link"),
        ("docs/guide.md", 5, "unclosed-fence"),
    ]
    report = build_report("ord_1", RepoRequest(REPO_URL, COMMIT), snapshot, findings)
    assert report.startswith("# Docs lint report\n")
    assert f"- repository: {REPO_URL}" in report and f"- commit: `{COMMIT}`" in report
    assert "- markdown files checked: 2" in report
    assert "- broken relative links: 1" in report and "- unclosed code fences: 1" in report
    assert "| README.md | 3 | broken-link |" in report
    assert "| docs/guide.md | 5 | unclosed-fence |" in report


def test_report_for_clean_repo_says_so():
    snapshot = RepoSnapshot(paths=frozenset({"README.md"}), markdown={"README.md": b"# ok\n"})
    report = build_report("ord_1", RepoRequest(REPO_URL, COMMIT), snapshot, lint_snapshot(snapshot))
    assert "No problems of these two kinds were found." in report


# -- the worker -------------------------------------------------------------


def test_worker_writes_deterministic_report_and_cleans_up(tmp_path):
    work = tmp_path / "work"
    worker = DocsLintWorker(fetcher=FakeFetcher())
    order = {"id": "ord_1", "note": DEFAULT_NOTE}
    first = worker.do(order, work)
    body = first.read_bytes()
    second = worker.do(order, work)
    assert first == second == work / "orders" / "ord_1" / "docs-lint.md"
    assert second.read_bytes() == body
    assert b"ord_1" in body
    assert sorted(p.name for p in (work / "orders" / "ord_1").iterdir()) == ["docs-lint.md"]
    other = worker.do({"id": "ord_2", "note": DEFAULT_NOTE}, work)
    assert other.read_bytes() != body


def test_worker_refuses_local_path_before_fetching_or_writing(tmp_path):
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "id_rsa").write_text("PRIVATE", encoding="utf-8")
    fetcher = FakeFetcher()
    worker = DocsLintWorker(fetcher=fetcher)
    work = tmp_path / "work"
    for note in (f"repo: {secret}", f"repo: {secret}\ncommit: {COMMIT}", f"repo: file://{secret}\ncommit: {COMMIT}", str(secret)):
        with pytest.raises(OrderRejected):
            worker.do({"id": "ord_x", "note": note}, work)
    assert fetcher.calls == []
    assert not work.exists()


def test_worker_order_id_cannot_escape_work_dir(tmp_path):
    work = tmp_path / "work"
    out = DocsLintWorker(fetcher=FakeFetcher()).do({"id": "../../escape", "note": DEFAULT_NOTE}, work)
    assert out.parent == work / "orders" / "escape"


def test_worker_removes_scratch_when_fetch_fails(tmp_path):
    work = tmp_path / "work"
    worker = DocsLintWorker(fetcher=FakeFetcher(error=RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        worker.do({"id": "ord_1", "note": DEFAULT_NOTE}, work)
    assert not (work / "orders" / "ord_1" / "fetch").exists()
    assert not (work / "orders" / "ord_1" / "docs-lint.md").exists()


# -- reading a commit from a git object store (local git, no network) --------


def _git(cwd: Path, *args: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(cwd),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.test",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.test",
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
    }
    return subprocess.run(["git", *args], cwd=str(cwd), env=env, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def source_repo(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    outside = tmp_path / "outside-secret.md"
    outside.write_text("# SECRET [x](nowhere.md)\n", encoding="utf-8")
    repo = tmp_path / "src"
    (repo / "docs").mkdir(parents=True)
    (repo / "README.md").write_text("# demo\n[guide](docs/guide.md) [gone](docs/gone.md) [l](link.md)\n", encoding="utf-8")
    (repo / "docs" / "guide.md").write_text("# guide\n```\nnever closed\n", encoding="utf-8")
    (repo / "main.py").write_text("print('hi')\n", encoding="utf-8")
    os.symlink(str(outside), str(repo / "link.md"))
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    return repo, _git(repo, "rev-parse", "HEAD"), outside


def test_snapshot_reads_markdown_from_objects_and_never_follows_symlinks(source_repo):
    repo, commit, outside = source_repo
    snap = snapshot_from_git_dir(repo / ".git", commit, Limits())
    assert snap.paths == frozenset({"README.md", "docs/guide.md", "main.py", "link.md"})
    # The symlink is a path, but its target outside the repository is not read.
    assert set(snap.markdown) == {"README.md", "docs/guide.md"}
    assert all(b"SECRET" not in body for body in snap.markdown.values())
    kinds = [(f.path, f.line, f.kind) for f in lint_snapshot(snap)]
    assert kinds == [("README.md", 2, "broken-link"), ("docs/guide.md", 2, "unclosed-fence")]


def test_snapshot_limits(source_repo):
    repo, commit, _ = source_repo
    with pytest.raises(OrderRejected, match="more than 3 files"):
        snapshot_from_git_dir(repo / ".git", commit, Limits(max_files=3))
    with pytest.raises(OrderRejected, match="more than 1 markdown files"):
        snapshot_from_git_dir(repo / ".git", commit, Limits(max_markdown_files=1))
    with pytest.raises(OrderRejected, match="larger than 10 bytes"):
        snapshot_from_git_dir(repo / ".git", commit, Limits(max_markdown_file_bytes=10))
    with pytest.raises(OrderRejected, match="total more than 70 bytes"):
        snapshot_from_git_dir(repo / ".git", commit, Limits(max_markdown_total_bytes=70))


def test_git_fetcher_with_mocked_fetch_step(source_repo, tmp_path, monkeypatch):
    """The network step is replaced; everything after it runs for real."""
    repo, commit, _ = source_repo
    seen = []

    def fake_fetch(request, git_dir, limits):
        seen.append((request, git_dir))
        shutil.copytree(repo / ".git", git_dir)

    monkeypatch.setattr(workers, "fetch_commit", fake_fetch)
    work = tmp_path / "work"
    out = DocsLintWorker().do({"id": "ord_9", "note": f"repo: {REPO_URL}\ncommit: {commit}"}, work)
    (request, git_dir), = seen
    assert request == RepoRequest(REPO_URL, commit)
    assert git_dir == work / "orders" / "ord_9" / "fetch" / "repo.git"
    body = out.read_text(encoding="utf-8")
    assert "| README.md | 2 | broken-link |" in body and "| docs/guide.md | 2 | unclosed-fence |" in body
    assert "SECRET" not in body
    # Nothing from the repository was checked out, and the object store is gone.
    assert sorted(p.name for p in out.parent.iterdir()) == ["docs-lint.md"]


def _has_objects(git_dir: Path) -> bool:
    pack_dir = git_dir / "objects" / "pack"
    packs = list(pack_dir.glob("*.pack")) if pack_dir.exists() else []
    loose = list((git_dir / "objects").glob("[0-9a-f][0-9a-f]/*"))
    return bool(packs or loose)


def test_fetch_refuses_local_repository_even_if_validation_is_bypassed(source_repo, tmp_path):
    """Second line of defence: git itself is told to use https only."""
    repo, commit, _ = source_repo
    for n, url in enumerate((str(repo), f"file://{repo}")):
        git_dir = tmp_path / f"g{n}"
        with pytest.raises(RuntimeError, match="git fetch failed"):
            fetch_commit(RepoRequest(url, commit), git_dir, Limits(fetch_timeout_seconds=20))
        assert not _has_objects(git_dir)


class _HangingFetch:
    """A fetch process that never finishes on its own."""

    def __init__(self):
        self.killed = False
        self.returncode = None
        self.stderr = None

    def wait(self, timeout=None):
        if self.killed:
            self.returncode = -9
            return self.returncode
        raise subprocess.TimeoutExpired("git", timeout)

    def poll(self):
        return self.returncode if self.killed else None

    def kill(self):
        self.killed = True


def test_fetch_is_killed_when_download_passes_size_limit(tmp_path, monkeypatch):
    proc = _HangingFetch()
    monkeypatch.setattr(workers.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0))
    monkeypatch.setattr(workers.subprocess, "Popen", lambda *a, **k: proc)
    monkeypatch.setattr(workers, "_dir_bytes", lambda root: 2048)
    with pytest.raises(OrderRejected, match="1024 byte limit"):
        fetch_commit(RepoRequest(REPO_URL, COMMIT), tmp_path / "g", Limits(max_download_bytes=1024))
    assert proc.killed


def test_fetch_is_killed_on_timeout(tmp_path, monkeypatch):
    proc = _HangingFetch()
    monkeypatch.setattr(workers.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0))
    monkeypatch.setattr(workers.subprocess, "Popen", lambda *a, **k: proc)
    monkeypatch.setattr(workers, "_dir_bytes", lambda root: 0)
    ticks = iter([0.0, 5.0])
    monkeypatch.setattr(workers.time, "monotonic", lambda: next(ticks, 500.0))
    with pytest.raises(RuntimeError, match="timed out"):
        fetch_commit(RepoRequest(REPO_URL, COMMIT), tmp_path / "g", Limits(fetch_timeout_seconds=60))
    assert proc.killed


def test_fetch_command_is_https_only_and_fetches_one_commit(tmp_path, monkeypatch):
    calls = []

    class Done(_HangingFetch):
        def wait(self, timeout=None):
            self.returncode = 0
            self.killed = True
            return 0

    def fake_popen(argv, **kwargs):
        calls.append((argv, kwargs))
        return Done()

    monkeypatch.setattr(workers.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0))
    monkeypatch.setattr(workers.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(workers, "_dir_bytes", lambda root: 0)
    fetch_commit(RepoRequest(REPO_URL, COMMIT), tmp_path / "g", Limits())
    (argv, kwargs), = calls
    assert argv[0] == "git" and argv[-2:] == [REPO_URL, COMMIT]
    joined = " ".join(argv)
    assert "protocol.allow=never" in joined and "protocol.https.allow=always" in joined
    assert "--depth 1" in joined and "--no-recurse-submodules" in joined and "--no-tags" in joined
    assert "checkout" not in joined and "clone" not in joined
    env = kwargs["env"]
    assert env["GIT_TERMINAL_PROMPT"] == "0" and env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert "SSH_AUTH_SOCK" not in env and env["HOME"] == os.devnull
