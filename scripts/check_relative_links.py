#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""
check_relative_links.py — Enforce that every relative markdown link target
exists on disk.

Runs from the repository root. Scans all ``*.md`` files under the repo
(excluding .git/venv/node_modules/__pycache__) and fails with a non-zero exit
code when a relative markdown link — inline ``[text](link)`` or reference-style
``[label]: link`` — points at a path that does not exist.

External URLs, anchors, mailto: links and ``{{var}}`` placeholders are skipped.
Content inside fenced code blocks (``` ... ``` and ~~~ ... ~~~) is skipped so
that example/template text does not produce false positives.

A leading "/" is treated as repository-root-relative.
"""

import os
import re
import sys

FENCE = re.compile(r"^(\s*)(`{3,}|~{3,})")
INLINE_LINK = re.compile(r"\[([^\]]*)\]\(([^)]+)\)")
REF_LINK = re.compile(r"^\s*\[([^\]]+)\]:\s*(\S+)\s*$")

SKIP_PREFIXES = ("#", "http://", "https://", "mailto:", "{{", "data:", "{")


def _split_fence_lines(lines):
    """Yield (line, inside_fence) while tracking fenced code blocks."""
    inside = False
    fence_opener = None
    for line in lines:
        m = FENCE.match(line)
        if m and not inside:
            inside = True
            fence_opener = m.group(2)
            yield line, True
            continue
        if m and inside and m.group(2).startswith(fence_opener[0]) and len(m.group(2)) >= len(fence_opener):
            inside = False
            fence_opener = None
            yield line, True
            continue
        yield line, inside


def check_file(file_path, repo_root):
    broken = []
    try:
        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()
    except OSError:
        return broken

    file_dir = os.path.dirname(file_path)
    content_lines = []
    fence_lines = set()
    for i, (line, inside) in enumerate(_split_fence_lines(lines)):
        if inside:
            fence_lines.add(i)
        content_lines.append(line)

    def _check_target(text, link, lineno):
        link = link.strip()
        if link.startswith(SKIP_PREFIXES):
            return
        # strip anchor/query
        target = link.split("#")[0].split("?")[0].strip()
        if not target:
            return
        if target.startswith("/"):
            target_path = os.path.normpath(os.path.join(repo_root, target.lstrip("/")))
        else:
            target_path = os.path.normpath(os.path.join(file_dir, target))
        if not os.path.exists(target_path):
            rel_file = os.path.relpath(file_path, repo_root)
            broken.append((rel_file, lineno, text, link, target))

    for lineno, (line, inside) in enumerate(_split_fence_lines(lines), start=1):
        if inside:
            continue
        for text, link in INLINE_LINK.findall(line):
            _check_target(text, link, lineno)
        m = REF_LINK.match(line)
        if m:
            _check_target(m.group(1), m.group(2), lineno)
    return broken


def main():
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    print(f"Scanning markdown files in {repo_root} for broken relative links...")

    all_broken = []
    for root, dirs, files in os.walk(repo_root):
        dirs[:] = [d for d in dirs if d not in (".git", "venv", ".venv", "node_modules", "__pycache__")]
        for f in files:
            if f.endswith(".md"):
                p = os.path.join(root, f)
                all_broken.extend(check_file(p, repo_root))

    if all_broken:
        print(f"\n❌ Found {len(all_broken)} broken relative link(s):")
        for rel_file, lineno, text, link, target in all_broken:
            print(f"  • {rel_file}:{lineno}: [{text}]({link}) -> '{target}' not found")
        sys.exit(1)

    print("\n✅ All relative links resolved successfully.")
    sys.exit(0)


if __name__ == "__main__":
    main()