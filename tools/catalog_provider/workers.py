# SPDX-License-Identifier: MIT
"""Shipped worker for the catalog provider daemon: a markdown docs lint.

A ``Worker`` is any object with a ``do(order, work_dir) -> Path`` method: it
receives the raw order dict from the catalog, produces the deliverable file
under ``work_dir/orders/<order_id>/`` and returns its path.

``DocsLintWorker`` is the worker shipped with this package. The buyer names a
**public https git repository and a commit** in the order note::

    repo: https://github.com/owner/name
    commit: 0123456789abcdef0123456789abcdef01234567

The worker fetches that one commit into a fresh directory under
``work_dir`` and reports two kinds of problem in the repository's markdown
files:

* relative links and images that point at a path which is not in the
  repository at that commit;
* fenced code blocks that are opened and never closed.

Safety rules, because the note is written by a stranger:

* The note is never treated as a local path. Anything that is not an https
  URL on an allowed host, with a full commit hash, is refused
  (:class:`OrderRejected`) and nothing is fetched.
* The fetched commit is **not checked out**. File names and sizes come from
  ``git ls-tree`` and markdown content from ``git cat-file``, so no file,
  symlink, hook or filter from the repository ever touches the provider's
  disk outside the ``.git`` object store of the fresh directory.
* The download is stopped when it passes a size limit or a time limit, and
  the tree is refused when it has too many files or the markdown is too big.

The report is deterministic: same repository, commit and order id give the
same bytes and the same sha256. It contains no model output; it lists what a
mechanical check found, nothing more.
"""

from __future__ import annotations

import os
import posixpath
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Protocol, Sequence, Tuple
from urllib.parse import unquote, urlsplit

DEFAULT_ALLOWED_HOSTS: FrozenSet[str] = frozenset(
    {"github.com", "gitlab.com", "codeberg.org", "bitbucket.org"}
)

_NOTE_REPO_RE = re.compile(r"^\s*repo\s*:\s*(\S+)\s*$", re.IGNORECASE | re.MULTILINE)
_NOTE_COMMIT_RE = re.compile(r"^\s*commit\s*:\s*(\S+)\s*$", re.IGNORECASE | re.MULTILINE)
_COMMIT_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_URL_PATH_RE = re.compile(r"^/[A-Za-z0-9._~-]+(?:/[A-Za-z0-9._~-]+)+/?$")
_MARKDOWN_SUFFIXES = (".md", ".markdown", ".mdx")


class OrderRejected(Exception):
    """The order cannot be served as written (bad note, or over a limit).

    The daemon records the reason and does not retry the order.
    """


@dataclass(frozen=True)
class Limits:
    """Bounds on what one order may make the provider download and read."""

    max_download_bytes: int = 50 * 1024 * 1024
    fetch_timeout_seconds: float = 120.0
    max_files: int = 20_000
    max_markdown_files: int = 2_000
    max_markdown_file_bytes: int = 1024 * 1024
    max_markdown_total_bytes: int = 20 * 1024 * 1024


@dataclass(frozen=True)
class RepoRequest:
    """A validated ``repo:`` + ``commit:`` pair from an order note."""

    url: str
    commit: str


@dataclass
class RepoSnapshot:
    """What the lint needs from one commit: all paths, and markdown text."""

    paths: FrozenSet[str]
    markdown: Dict[str, bytes] = field(default_factory=dict)


Fetcher = Callable[[RepoRequest, Path, Limits], RepoSnapshot]


class Worker(Protocol):
    """Pluggable worker interface used by :class:`catalog_provider.provider.CatalogProvider`."""

    def do(self, order: Dict[str, Any], work_dir: Path) -> Path:  # noqa: D401 - short protocol doc above
        ...


# ---------------------------------------------------------------------------
# Order note -> validated request
# ---------------------------------------------------------------------------


def parse_order_note(note: Any, allowed_hosts: FrozenSet[str] = DEFAULT_ALLOWED_HOSTS) -> RepoRequest:
    """Turn an order note into a :class:`RepoRequest`, or raise :class:`OrderRejected`.

    Never reads the filesystem and never opens a connection.
    """
    if not isinstance(note, str) or not note.strip():
        raise OrderRejected("order note is empty; expected 'repo: https://...' and 'commit: <sha>' lines")
    repo_match = _NOTE_REPO_RE.search(note)
    commit_match = _NOTE_COMMIT_RE.search(note)
    if not repo_match:
        raise OrderRejected("order note has no 'repo: https://...' line")
    if not commit_match:
        raise OrderRejected("order note has no 'commit: <full sha>' line")
    url = validate_repo_url(repo_match.group(1), allowed_hosts)
    commit = commit_match.group(1).strip().lower()
    if not _COMMIT_RE.match(commit):
        raise OrderRejected("commit must be a full 40- or 64-character hex commit hash")
    return RepoRequest(url=url, commit=commit)


def validate_repo_url(raw: str, allowed_hosts: FrozenSet[str] = DEFAULT_ALLOWED_HOSTS) -> str:
    """Accept only ``https://<allowed host>/<owner>/<name>...`` with no extras.

    Local paths, ``file://``, ``ssh://``, ``git://``, ``http://``, URLs with a
    user name, password, port, query or fragment, and hosts outside
    ``allowed_hosts`` are all refused.
    """
    if not isinstance(raw, str):
        raise OrderRejected("repo must be an https URL")
    url = raw.strip()
    if any(ch.isspace() for ch in url) or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        raise OrderRejected("repo URL contains whitespace or control characters")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise OrderRejected("repo is not a valid URL") from None
    if parts.scheme != "https":
        raise OrderRejected("repo must be an https URL to a public git repository (local paths are not accepted)")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise OrderRejected("repo URL must not contain credentials")
    if port is not None:
        raise OrderRejected("repo URL must not name a port")
    if parts.query or parts.fragment:
        raise OrderRejected("repo URL must not have a query or fragment")
    host = (parts.hostname or "").lower()
    if host not in allowed_hosts:
        allowed = ", ".join(sorted(allowed_hosts))
        raise OrderRejected(f"repo host {host or '(none)'!r} is not allowed; allowed hosts: {allowed}")
    if not _URL_PATH_RE.match(parts.path) or ".." in parts.path.split("/"):
        raise OrderRejected("repo URL path must look like /owner/name")
    return f"https://{host}{parts.path.rstrip('/')}"


# ---------------------------------------------------------------------------
# Fetch one commit without checking it out
# ---------------------------------------------------------------------------


def _git_env() -> Dict[str, str]:
    """A minimal environment: no user/system git config, no prompts."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "",
        "GIT_LFS_SKIP_SMUDGE": "1",
        "LC_ALL": "C",
    }
    return env


_GIT_SAFE_CONFIG: Tuple[str, ...] = (
    "-c", "protocol.allow=never",
    "-c", "protocol.https.allow=always",
    "-c", "core.hooksPath=" + os.devnull,
    "-c", "credential.helper=",
    "-c", "http.followRedirects=false",
    "-c", "fetch.recurseSubmodules=false",
    "-c", "gc.auto=0",
)


def _dir_bytes(root: Path) -> int:
    total = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            try:
                total += os.lstat(os.path.join(dirpath, name)).st_size
            except OSError:
                pass
    return total


def _git(git_dir: Path, args: Sequence[str], timeout: float = 60.0) -> bytes:
    """Run a local (no network) git command against *git_dir* and return stdout."""
    proc = subprocess.run(
        ["git", *_GIT_SAFE_CONFIG, "--git-dir", str(git_dir), *args],
        env=_git_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip().splitlines()[-1:] or [""]
        raise RuntimeError(f"git {args[0]} failed: {detail[0][:200]}")
    return proc.stdout


def fetch_commit(request: RepoRequest, git_dir: Path, limits: Limits) -> None:
    """Fetch exactly one commit into a new bare repository at *git_dir*.

    The fetch is killed when the directory grows past
    ``limits.max_download_bytes`` or runs longer than
    ``limits.fetch_timeout_seconds``. This is the only step that uses the
    network; tests replace it.
    """
    subprocess.run(
        ["git", *_GIT_SAFE_CONFIG, "init", "--quiet", "--bare", str(git_dir)],
        env=_git_env(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE, timeout=30, check=True,
    )
    proc = subprocess.Popen(
        [
            "git", *_GIT_SAFE_CONFIG, "--git-dir", str(git_dir),
            "fetch", "--quiet", "--depth", "1", "--no-tags", "--no-recurse-submodules",
            request.url, request.commit,
        ],
        env=_git_env(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    deadline = time.monotonic() + limits.fetch_timeout_seconds
    try:
        while True:
            try:
                proc.wait(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                pass
            if _dir_bytes(git_dir) > limits.max_download_bytes:
                raise OrderRejected(
                    f"repository download passed the {limits.max_download_bytes} byte limit"
                )
            if time.monotonic() > deadline:
                raise RuntimeError(f"fetch timed out after {limits.fetch_timeout_seconds:g}s")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    stderr = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
    if proc.stderr:
        proc.stderr.close()
    if proc.returncode != 0:
        last = (stderr.strip().splitlines() or [""])[-1][:200]
        raise RuntimeError(f"git fetch failed: {last}")
    if _dir_bytes(git_dir) > limits.max_download_bytes:
        raise OrderRejected(f"repository download passed the {limits.max_download_bytes} byte limit")


def snapshot_from_git_dir(git_dir: Path, commit: str, limits: Limits) -> RepoSnapshot:
    """Read paths and markdown blobs for *commit* straight from the object store.

    Nothing is checked out. Symlinks and submodules are listed as paths (so a
    link to them resolves) but their content is never read.
    """
    listing = _git(git_dir, ["ls-tree", "-r", "-l", "-z", "--full-tree", commit])
    paths: List[str] = []
    markdown_blobs: List[Tuple[str, str, int]] = []
    for entry in listing.split(b"\0"):
        if not entry:
            continue
        meta, _, raw_path = entry.partition(b"\t")
        fields = meta.split()
        if len(fields) != 4:
            continue
        mode, kind, sha, size = (f.decode("ascii", errors="replace") for f in fields)
        path = raw_path.decode("utf-8", errors="surrogateescape")
        paths.append(path)
        if len(paths) > limits.max_files:
            raise OrderRejected(f"repository has more than {limits.max_files} files")
        if kind == "blob" and mode in ("100644", "100755") and path.lower().endswith(_MARKDOWN_SUFFIXES):
            markdown_blobs.append((path, sha, int(size) if size.isdigit() else 0))
    if len(markdown_blobs) > limits.max_markdown_files:
        raise OrderRejected(f"repository has more than {limits.max_markdown_files} markdown files")
    total = 0
    markdown: Dict[str, bytes] = {}
    for path, sha, size in sorted(markdown_blobs):
        if size > limits.max_markdown_file_bytes:
            raise OrderRejected(
                f"markdown file {path!r} is larger than {limits.max_markdown_file_bytes} bytes"
            )
        total += size
        if total > limits.max_markdown_total_bytes:
            raise OrderRejected(
                f"markdown files total more than {limits.max_markdown_total_bytes} bytes"
            )
        markdown[path] = _git(git_dir, ["cat-file", "blob", sha])
    return RepoSnapshot(paths=frozenset(paths), markdown=markdown)


def git_fetcher(request: RepoRequest, scratch_dir: Path, limits: Limits) -> RepoSnapshot:
    """Default fetcher: one-commit bare fetch, then read from the object store."""
    git_dir = scratch_dir / "repo.git"
    fetch_commit(request, git_dir, limits)
    return snapshot_from_git_dir(git_dir, request.commit, limits)


# ---------------------------------------------------------------------------
# The lint
# ---------------------------------------------------------------------------

_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_INLINE_CODE_RE = re.compile(r"(`+)(?:(?!\1).)+?\1")
_INLINE_LINK_RE = re.compile(r"!?\[(?:[^\]\\]|\\.)*\]\(\s*(<[^>\n]*>|[^\s)]+)(?:\s+(?:\"[^\"]*\"|'[^']*'|\([^)]*\)))?\s*\)")
_REF_DEF_RE = re.compile(r"^ {0,3}\[(?:[^\]\\]|\\.)+\]:\s*(<[^>\n]*>|\S+)")
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    kind: str  # "broken-link" | "unclosed-fence"
    detail: str


def _directories(paths: FrozenSet[str]) -> FrozenSet[str]:
    dirs = {""}
    for p in paths:
        parent = posixpath.dirname(p)
        while parent and parent not in dirs:
            dirs.add(parent)
            parent = posixpath.dirname(parent)
    return frozenset(dirs)


def _resolve_link(source: str, target: str) -> Optional[str]:
    """Repository path a link target points at, or ``None`` if it leaves the root."""
    target = unquote(target)
    if target.startswith("/"):
        base = target.lstrip("/")
    else:
        base = posixpath.join(posixpath.dirname(source), target)
    normal = posixpath.normpath(base)
    if normal == ".":
        return ""
    if normal == ".." or normal.startswith("../") or normal.startswith("/"):
        return None
    return normal


def lint_markdown(path: str, text: str, paths: FrozenSet[str], dirs: FrozenSet[str]) -> List[Finding]:
    """Findings for one markdown file. Pure function of its arguments."""
    findings: List[Finding] = []
    fence_char = ""
    fence_len = 0
    fence_line = 0
    for number, line in enumerate(text.splitlines(), start=1):
        fence = _FENCE_RE.match(line)
        if fence_char:
            if fence and fence.group(1)[0] == fence_char and len(fence.group(1)) >= fence_len and not fence.group(2).strip():
                fence_char = ""
            continue
        if fence:
            marker, info = fence.group(1), fence.group(2)
            if not (marker[0] == "`" and "`" in info):
                fence_char, fence_len, fence_line = marker[0], len(marker), number
                continue
        if line.startswith("    ") or line.startswith("\t"):
            continue  # indented code block
        scan = _INLINE_CODE_RE.sub(lambda m: " " * len(m.group(0)), line)
        targets = [m.group(1) for m in _INLINE_LINK_RE.finditer(scan)]
        ref = _REF_DEF_RE.match(scan)
        if ref:
            targets.append(ref.group(1))
        for raw in targets:
            target = raw[1:-1] if raw.startswith("<") and raw.endswith(">") else raw
            target = target.strip()
            if not target or target.startswith("#") or target.startswith("//") or _SCHEME_RE.match(target):
                continue
            target = target.split("#", 1)[0].split("?", 1)[0]
            if not target:
                continue
            resolved = _resolve_link(path, target)
            if resolved is None:
                findings.append(Finding(path, number, "broken-link", f"`{raw}` points outside the repository"))
                continue
            stripped = resolved.rstrip("/")
            if stripped in paths or stripped in dirs:
                continue
            findings.append(Finding(path, number, "broken-link", f"`{raw}` -> `{resolved}` is not in the repository"))
    if fence_char:
        findings.append(
            Finding(path, fence_line, "unclosed-fence", f"code fence `{fence_char * fence_len}` opened here is never closed")
        )
    return findings


def lint_snapshot(snapshot: RepoSnapshot) -> List[Finding]:
    dirs = _directories(snapshot.paths)
    findings: List[Finding] = []
    for path in sorted(snapshot.markdown):
        text = snapshot.markdown[path].decode("utf-8", errors="replace")
        findings.extend(lint_markdown(path, text, snapshot.paths, dirs))
    return findings


def build_report(order_id: str, request: RepoRequest, snapshot: RepoSnapshot, findings: Sequence[Finding]) -> str:
    """Deterministic markdown report (no timestamps, sorted input)."""
    broken = [f for f in findings if f.kind == "broken-link"]
    unclosed = [f for f in findings if f.kind == "unclosed-fence"]
    lines = [
        "# Docs lint report",
        "",
        f"- order: `{order_id}`",
        f"- repository: {request.url}",
        f"- commit: `{request.commit}`",
        f"- markdown files checked: {len(snapshot.markdown)}",
        f"- broken relative links: {len(broken)}",
        f"- unclosed code fences: {len(unclosed)}",
        "",
        "This is a mechanical check by the catalog provider's `DocsLintWorker`. It "
        "looks for two things only: relative links or images whose target path is "
        "not in the repository at this commit, and fenced code blocks that are never "
        "closed. It does not check external URLs, heading anchors, spelling or "
        "whether the documentation is correct.",
        "",
        "## Findings",
        "",
    ]
    if not findings:
        lines.append("No problems of these two kinds were found.")
    else:
        lines.extend(["| file | line | kind | detail |", "| --- | --- | --- | --- |"])
        for f in findings:
            detail = f.detail.replace("|", "\\|")
            shown = f.path.encode("utf-8", errors="replace").decode("utf-8").replace("|", "\\|")
            lines.append(f"| {shown} | {f.line} | {f.kind} | {detail} |")
    lines.append("")
    return "\n".join(lines)


class DocsLintWorker:
    """Shipped worker: lint the markdown of a public repository at one commit.

    ``fetcher`` is the step that obtains the commit; the default uses git over
    https. Everything else is pure and offline.
    """

    DELIVERABLE_NAME = "docs-lint.md"

    def __init__(
        self,
        fetcher: Optional[Fetcher] = None,
        limits: Optional[Limits] = None,
        allowed_hosts: FrozenSet[str] = DEFAULT_ALLOWED_HOSTS,
    ) -> None:
        self.fetcher: Fetcher = fetcher or git_fetcher
        self.limits = limits or Limits()
        self.allowed_hosts = frozenset(allowed_hosts)

    def do(self, order: Dict[str, Any], work_dir: Path) -> Path:
        order_id = str(order.get("id") or "unknown")
        safe_id = "".join(ch for ch in order_id if ch.isalnum() or ch in "-_") or "unknown"
        request = parse_order_note(order.get("note", ""), self.allowed_hosts)

        out_dir = Path(work_dir) / "orders" / safe_id
        out_dir.mkdir(parents=True, exist_ok=True)
        scratch = out_dir / "fetch"
        if scratch.exists():
            shutil.rmtree(scratch)
        scratch.mkdir()
        try:
            snapshot = self.fetcher(request, scratch, self.limits)
            findings = lint_snapshot(snapshot)
            report = build_report(order_id, request, snapshot, findings)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        deliverable = out_dir / self.DELIVERABLE_NAME
        deliverable.write_text(report, encoding="utf-8")
        return deliverable
