# SPDX-License-Identifier: MIT
"""Regression tests for unreadable files in the code-review worker.

A failed read must never look like a successful empty read: ``OSError`` is
surfaced as ``None`` and the review reports the file as ``unreadable`` instead
of silently counting it as zero lines/markers.
"""

from __future__ import annotations

import builtins
from pathlib import Path

from catalog_provider.workers import _line_count, _marker_count, build_review


def _deny_reads(monkeypatch, target: Path) -> None:
    """Make both helpers raise ``OSError`` for *target* only."""
    real_open = builtins.open

    def fake_open(file, *args, **kwargs):
        if Path(file) == target:
            raise OSError("permission denied")
        return real_open(file, *args, **kwargs)

    real_read_text = Path.read_text

    def fake_read_text(self, *args, **kwargs):
        if self == target:
            raise OSError("permission denied")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr("catalog_provider.workers.open", fake_open, raising=False)
    monkeypatch.setattr(Path, "read_text", fake_read_text)


def test_missing_file_is_none_not_zero(tmp_path):
    missing = tmp_path / "missing.py"
    assert _line_count(missing) is None
    assert _marker_count(missing) is None


def test_real_empty_file_is_zero_not_none(tmp_path):
    empty = tmp_path / "empty.py"
    empty.write_text("", encoding="utf-8")
    assert _line_count(empty) == 0
    assert _marker_count(empty) == 0


def test_unreadable_file_is_none_not_zero(tmp_path, monkeypatch):
    target = tmp_path / "secret.py"
    target.write_text("line one\nline two\n# TODO: hidden\n", encoding="utf-8")
    _deny_reads(monkeypatch, target)

    assert _line_count(target) is None
    assert _marker_count(target) is None


def test_review_marks_unreadable_file_and_excludes_it_from_totals(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "empty.py").write_text("", encoding="utf-8")
    (repo / "good.py").write_text("print('hi')\n# TODO: fix\n", encoding="utf-8")
    bad = repo / "bad.py"
    bad.write_text("line one\nline two\nline three\n# TODO: hidden\n", encoding="utf-8")
    _deny_reads(monkeypatch, bad)

    body = build_review(repo)

    # The unreadable file is named, not silently treated as empty.
    assert "| bad.py | unreadable | unreadable | unreadable |" in body
    assert "- unreadable_files: 1" in body
    assert "| bad.py | 0 |" not in body
    # The real empty file is still a genuine zero-line/zero-marker success.
    assert "| empty.py | 0 | 0 |" in body
    # Totals come only from readable files: good.py contributes 2 lines, 1 marker.
    assert "- files: 3" in body
    assert "- total lines: 2" in body
    assert "- markers (TODO/FIXME/HACK/XXX): 1" in body


def test_review_without_unreadable_files_reports_zero(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "ok.py").write_text("print('ok')\n", encoding="utf-8")

    body = build_review(repo)

    assert "- unreadable_files: 0" in body
    assert "unreadable |" not in body
    assert "- total lines: 1" in body