# SPDX-License-Identifier: MIT
"""Shipped workers for the catalog provider daemon.

A ``Worker`` is any callable object with a ``do(order, work_dir) -> Path``
method: it receives the raw order dict from the catalog, produces the
deliverable file under ``work_dir/orders/<order_id>/`` and returns its path.
``CodeReviewWorker`` is the real worker shipped with this package: a
deterministic, offline, no-model-API-key markdown review of the repository
named in the order note (file inventory + heuristics: line counts, TODO
markers, extension mix).
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol, Sequence

# Marker tokens counted in source files. Deliberately a small fixed set so the
# output is deterministic.
_MARKER_RE = re.compile(r"(?:^|[^\w])(?:TODO|FIXME|HACK|XXX)[\w]*(?:$|[^\w])", re.IGNORECASE)

_REPO_NOTE_RE = re.compile(r"repo:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)


class Worker(Protocol):
    """Pluggable worker interface used by :class:`catalog_provider.provider.CatalogProvider`."""

    def do(self, order: Dict[str, Any], work_dir: Path) -> Path:  # noqa: D401 - short protocol doc above
        ...


def repo_path_from_note(note: str) -> str:
    """Extract the repository path from an order note.

    Accepts ``repo: <path>`` (anywhere in the note, path runs to end of line);
    falls back to the whole note trimmed. Never reads the filesystem.
    """
    if not isinstance(note, str):
        return ""
    match = _REPO_NOTE_RE.search(note)
    if match:
        return match.group(1).strip()
    return note.strip()


def _iter_files(root: Path) -> List[Path]:
    """Collect files under *root* deterministically (sorted, symlinks skipped)."""
    files: List[Path] = []
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames.sort()
            for name in sorted(filenames):
                p = Path(dirpath) / name
                if p.is_symlink():
                    continue
                files.append(p)
    except OSError:
        return []
    return sorted(files)


def _line_count(path: Path) -> Optional[int]:
    """Return the line count for *path*, or ``None`` if it is unreadable.

    ``None`` is deliberately distinct from ``0``: a real empty file returns
    ``0`` while an ``OSError`` (missing file, permission denied, ...) returns
    ``None`` so the caller cannot mistake a failed read for an empty file.
    """
    try:
        with open(path, "rb") as fh:
            count = sum(1 for _ in fh)
    except OSError:
        count = None
    return count


def _marker_count(path: Path) -> Optional[int]:
    """Return the marker count for *path*, or ``None`` if it is unreadable.

    ``None`` is deliberately distinct from ``0``: a real empty file returns
    ``0`` while an ``OSError`` (missing file, permission denied, ...) returns
    ``None`` so the caller cannot mistake a failed read for an empty file.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        markers = len(_MARKER_RE.findall(text))
    except OSError:
        markers = None
    return markers


def _extension(path: Path) -> str:
    suffix = path.suffix.lower()
    return suffix if suffix else "<none>"


def build_review(repo: Path) -> str:
    """Build the deterministic markdown review for *repo* (a directory).

    Files that cannot be read are listed as ``unreadable`` and excluded from
    the line/marker totals; they are never counted as empty files.
    """
    files = _iter_files(repo)
    total_lines = 0
    marker_total = 0
    unreadable_files: List[str] = []
    ext_files: Dict[str, int] = {}
    ext_lines: Dict[str, int] = {}
    rows: List[str] = []
    for f in files:
        rel = str(f.relative_to(repo)).replace(os.sep, "/")
        lines = _line_count(f)
        markers = _marker_count(f)
        if lines is None or markers is None:
            unreadable_files.append(rel)
            rows.append(f"| {rel} | unreadable | unreadable | unreadable |")
            continue
        total_lines += lines
        ext = _extension(f)
        digest = hashlib.sha256()
        try:
            with open(f, "rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    digest.update(chunk)
        except OSError:
            unreadable_files.append(rel)
            rows.append(f"| {rel} | {lines} | {markers} | unreadable |")
            continue
        marker_total += markers
        ext_files[ext] = ext_files.get(ext, 0) + 1
        ext_lines[ext] = ext_lines.get(ext, 0) + lines
        rows.append(f"| {rel} | {lines} | {markers} | {digest.hexdigest()} |")

    summary_rows = [
        f"| {ext} | {ext_files[ext]} | {ext_lines[ext]} |" for ext in sorted(ext_files)
    ]
    return "\n".join(
        [
            f"# Code review: {repo}",
            "",
            "Deterministic offline review produced by the catalog provider's "
            "``CodeReviewWorker``. No network, no model API key.",
            "",
            "## File inventory",
            "",
            "| file | lines | markers | sha256 |",
            "| --- | --- | --- | --- |",
            *rows,
            "",
            "## Heuristics summary",
            "",
            f"- files: {len(files)}",
            f"- total lines: {total_lines}",
            f"- markers (TODO/FIXME/HACK/XXX): {marker_total}",
            "",
            "## Extension mix",
            "",
            "| extension | files | lines |",
            "| --- | --- | --- |",
            *summary_rows,
            "",
            f"- unreadable_files: {len(unreadable_files)}",
            "",
            "Files that could not be read are marked ``unreadable`` above and "
            "excluded from line/marker totals.",
            "",
        ]
    )


def build_review_for_path(path: str) -> str:
    """Build a review for the path named in an order note.

    If the path is not an existing directory the review says so explicitly
    (still a valid deliverable, still deterministic).
    """
    repo = Path(path).expanduser().resolve()
    header = f"# Code review: {path}"
    if not repo.is_dir():
        return "\n".join(
            [
                header,
                "",
                "## Repository not found",
                "",
                f"The path named in the order note does not exist or is not a "
                f"directory: ``{path}``.",
                "",
                "Provide a repository path (e.g. ``repo: /path/to/repo``) and the "
                "worker will inventory it deterministically.",
                "",
            ]
        )
    return build_review(repo)


class CodeReviewWorker:
    """Real shipped worker: a deterministic markdown code review.

    Reads only the directory named in the order note (``repo: <path>``). Writes
    ``<work_dir>/orders/<order_id>/review.md`` and returns its path. No network,
    no model API key, same input → same bytes → same sha256.
    """

    def do(self, order: Dict[str, Any], work_dir: Path) -> Path:
        order_id = str(order.get("id") or "unknown")
        safe_id = "".join(ch for ch in order_id if ch.isalnum() or ch in "-_")
        if not safe_id:
            safe_id = "unknown"
        out_dir = work_dir / "orders" / safe_id
        out_dir.mkdir(parents=True, exist_ok=True)
        deliverable = out_dir / "review.md"
        note = order.get("note", "")
        path = repo_path_from_note(note) or "."
        review = build_review_for_path(path)
        deliverable.write_text(review, encoding="utf-8")
        return deliverable