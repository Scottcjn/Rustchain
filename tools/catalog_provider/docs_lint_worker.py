# SPDX-License-Identifier: MIT
"""DocsLintWorker: a real, dependency-free worker for the ``docs`` category.

The buyer pastes the markdown to check into the order note (or, when a
fetcher is configured, names a public raw-markdown URL or a
``repo: owner/name path: FILE`` spec). The worker lints the markdown and
returns a deterministic markdown report as the deliverable:

- heading hierarchy (skipped levels, more than one H1, first heading not H1)
- broken relative-link syntax (empty targets, unclosed ``](``, images
  without alt text, links to anchors that no heading defines)
- trailing whitespace
- lines longer than the configured limit (reported, with line numbers)
- unbalanced code fences

The report is a pure function of (order id, source bytes): no timestamps,
no randomness, findings sorted by line. The same order always produces the
same deliverable and therefore the same sha256, which is what makes the
daemon's restart-safe delivery meaningful. The order id is part of the
report header, so two buyers ordering a lint of identical text still get
distinct deliverables (the catalog refuses one hash on two live orders).

Fetching is deliberately outside the worker's core: pass ``fetcher`` (a
callable ``url -> bytes``) to enable URL/repo notes. Without a fetcher,
only inline-markdown notes are accepted and anything else raises
:class:`WorkerError` with a message the buyer can act on. Tests inject a
fake fetcher; production can pass the small urllib fetcher below. No model,
no network dependency in the lint itself: standard library only.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from .worker import Worker, WorkerError

_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_FENCE = re.compile(r"^\s*(```+|~~~+)")
_LINK = re.compile(r"(!?)\[([^\]]*)\]\(([^)]*)\)")
_UNCLOSED_LINK = re.compile(r"!?\[[^\]]*\]\([^)]*$")
_ANCHOR_STRIP = re.compile(r"[^a-z0-9 _-]")


def _anchor(text: str) -> str:
    """GitHub-style heading anchor: lowercase, punctuation dropped, spaces to -."""
    return _ANCHOR_STRIP.sub("", text.strip().lower()).replace(" ", "-")


class DocsLintWorker(Worker):
    """Lint markdown from an order note; deliver a deterministic report."""

    category = "docs"
    name = "docs-lint"

    def __init__(self, max_line_length: int = 100,
                 fetcher: Optional[Callable[[str], bytes]] = None):
        self.max_line_length = int(max_line_length)
        self._fetcher = fetcher

    # -- input -----------------------------------------------------------

    def _source(self, order: Dict[str, Any]) -> Tuple[str, str]:
        """Return (source_label, markdown_text) for this order's note."""
        note = str(order.get("note") or "").strip()
        if not note:
            raise WorkerError(
                "empty order note: paste the markdown to lint, or name a "
                "public raw-markdown URL / 'repo: owner/name path: FILE'")
        lowered = note.lower()
        if lowered.startswith(("http://", "https://")) and "\n" not in note:
            return self._fetch(note, note)
        if lowered.startswith("repo:"):
            match = re.match(r"repo:\s*([\w.-]+/[\w.-]+)(?:\s+path:\s*(\S+))?",
                             note, re.IGNORECASE)
            if not match:
                raise WorkerError(f"cannot parse repo spec in note: {note[:80]!r}")
            repo, path = match.group(1), match.group(2) or "README.md"
            url = f"https://raw.githubusercontent.com/{repo}/HEAD/{path}"
            return self._fetch(url, f"{repo}/{path}")
        # Anything else is treated as the markdown itself.
        return "order note", note

    def _fetch(self, url: str, label: str) -> Tuple[str, str]:
        if self._fetcher is None:
            raise WorkerError(
                f"note names {label}, but this provider instance has no "
                "fetcher configured; paste the markdown into the note instead")
        try:
            raw = self._fetcher(url)
        except Exception as exc:  # fetcher errors are buyer-actionable
            raise WorkerError(f"could not fetch {label}: {exc}") from None
        try:
            return label, raw.decode("utf-8")
        except UnicodeDecodeError:
            raise WorkerError(f"{label} is not UTF-8 markdown") from None

    # -- lint ------------------------------------------------------------

    def lint(self, text: str) -> List[Tuple[int, str, str]]:
        """Return [(line_no, rule, message)] sorted by (line, rule)."""
        findings: List[Tuple[int, str, str]] = []
        lines = text.split("\n")
        headings: List[Tuple[int, int, str]] = []  # (line, level, anchor)
        in_fence = False
        fence_open_line = 0
        prev_level = 0
        h1_count = 0

        for idx, line in enumerate(lines, start=1):
            fence = _FENCE.match(line)
            if fence:
                if in_fence:
                    in_fence = False
                else:
                    in_fence, fence_open_line = True, idx
                continue
            if in_fence:
                continue  # code samples are not prose; do not lint inside

            if line != line.rstrip():
                findings.append((idx, "trailing-whitespace",
                                 "trailing whitespace"))
            if len(line) > self.max_line_length:
                findings.append((idx, "line-length",
                                 f"line is {len(line)} chars "
                                 f"(limit {self.max_line_length})"))

            heading = _HEADING.match(line)
            if heading:
                level, title = len(heading.group(1)), heading.group(2)
                headings.append((idx, level, _anchor(title)))
                if level == 1:
                    h1_count += 1
                    if h1_count > 1:
                        findings.append((idx, "multiple-h1",
                                         "more than one H1 heading"))
                if prev_level and level > prev_level + 1:
                    findings.append((idx, "heading-skip",
                                     f"heading level jumps H{prev_level} -> H{level}"))
                prev_level = level
                continue

            if _UNCLOSED_LINK.search(line):
                findings.append((idx, "link-unclosed",
                                 "link target is never closed with ')'"))
            for bang, label, target in _LINK.findall(line):
                target = target.strip()
                if not target:
                    findings.append((idx, "link-empty-target",
                                     f"link [{label}] has an empty target"))
                elif bang and not label.strip():
                    findings.append((idx, "image-alt",
                                     f"image {target} has no alt text"))

        if in_fence:
            findings.append((fence_open_line, "fence-unbalanced",
                             "code fence opened here is never closed"))
        if headings and headings[0][1] != 1:
            findings.append((headings[0][0], "first-heading",
                             f"first heading is H{headings[0][1]}, not H1"))

        anchors = {anchor for _, _, anchor in headings}
        for idx, line in enumerate(lines, start=1):
            if _FENCE.match(line):
                continue
            for _bang, label, target in _LINK.findall(line):
                target = target.strip()
                if target.startswith("#") and target[1:] not in anchors:
                    findings.append((idx, "anchor-missing",
                                     f"link [{label}] points at {target}, "
                                     "which no heading defines"))

        findings.sort(key=lambda f: (f[0], f[1], f[2]))
        return findings

    # -- deliverable -----------------------------------------------------

    def run(self, order: Dict[str, Any]) -> bytes:
        label, text = self._source(order)
        findings = self.lint(text)
        source_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
        order_id = str(order.get("id") or "unknown")
        out = [
            "# Docs lint report",
            "",
            f"- Order: `{order_id}`",
            f"- Source: {label}",
            f"- Source sha256: `{source_sha}`",
            f"- Lines checked: {len(text.splitlines())}",
            f"- Findings: {len(findings)}",
            "",
        ]
        if findings:
            out += ["| Line | Rule | Finding |", "| ---: | --- | --- |"]
            out += [f"| {line} | `{rule}` | {msg} |"
                    for line, rule, msg in findings]
        else:
            out.append("No findings. The document passes every check "
                       "(heading hierarchy, link syntax, trailing "
                       "whitespace, line length, code-fence balance).")
        out += [
            "",
            "Checks: heading hierarchy, relative-link and anchor syntax, "
            "image alt text, trailing whitespace, "
            f"line length (limit {self.max_line_length}), code-fence balance. "
            "This report is a deterministic function of the source above: "
            "re-running the lint on the same bytes reproduces it exactly.",
            "",
        ]
        return "\n".join(out).encode("utf-8")


def urllib_fetcher(timeout: float = 20.0) -> Callable[[str], bytes]:
    """Production fetcher for public raw-markdown URLs (stdlib only)."""
    import urllib.request

    def fetch(url: str) -> bytes:
        req = urllib.request.Request(
            url, headers={"User-Agent": "rustchain-catalog-provider"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310 - public URL named by buyer
            return resp.read(1_000_000)

    return fetch
