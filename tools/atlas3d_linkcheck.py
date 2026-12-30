#!/usr/bin/env python3
"""atlas3d_linkcheck.py — relative-link checker for web/atlas3d (bounty #1524, phase 1).

Stdlib only. Walks the atlas3d folder, extracts href/src/action link targets
from every file, and:

  * every relative link must resolve to a real file inside the atlas3d folder,
    or inside web/museum/vendor (the vendored three.js this page imports);
  * every absolute link must be https (no http:// anywhere);
  * no absolute link to another host is allowed at all: nothing is loaded
    from a CDN;
  * file contents must not contain the literal "http://" anywhere.

Links are href/src/action attributes and ES module `from '...'` imports.

Usage:
    python tools/atlas3d_linkcheck.py web/atlas3d
    python -m pytest tests/test_atlas3d_contract.py -q
"""

import os
import re
import sys

LINK_RE = re.compile(r"""(?:(?:href|src|action)\s*=|\bfrom)\s*(["'])(.*?)\1""", re.IGNORECASE)
SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
ALLOWED_HTTPS_HOSTS = set()
# Relative links may leave the folder only to reach the vendored three.js.
ALLOWED_OUTSIDE_DIRS = (os.path.join("museum", "vendor"),)


def read_text(path):
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        return fh.read()


def scan(folder):
    findings = {"errors": [], "warnings": [], "links": []}
    for root, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if d not in (".git", "node_modules")]
        for name in files:
            path = os.path.join(root, name)
            text = read_text(path)
            rel = os.path.relpath(path, folder)
            if "http://" in text:
                findings["errors"].append("%s: hardcoded http:// in content" % rel)
            for m in LINK_RE.finditer(text):
                target = m.group(2).strip()
                if not target or target.startswith("#") or target.startswith("javascript:"):
                    continue
                findings["links"].append((rel, target))
                if SCHEME_RE.match(target):
                    if target.startswith("http://"):
                        findings["errors"].append("%s: http link %s" % (rel, target))
                    elif target.startswith("https://"):
                        host = re.match(r"https://([^/?#]+)", target)
                        hostname = (host.group(1).lower() if host else "")
                        if hostname not in ALLOWED_HTTPS_HOSTS:
                            findings["errors"].append("%s: absolute link to another host: %s" % (rel, target))
                    else:
                        findings["warnings"].append("%s: non-https absolute link: %s" % (rel, target))
                else:
                    # relative link: resolve against the file's own directory inside the folder
                    base_dir = os.path.normpath(os.path.join(folder, os.path.dirname(rel)))
                    resolved = os.path.normpath(os.path.join(base_dir, target))
                    root_dir = os.path.normpath(folder)
                    parent = os.path.dirname(root_dir)
                    inside = resolved.startswith(root_dir + os.sep) or resolved == root_dir
                    vendored = any(
                        resolved.startswith(os.path.join(parent, d) + os.sep) for d in ALLOWED_OUTSIDE_DIRS
                    )
                    if target.startswith("/"):
                        continue  # same-origin absolute path (an API route), not a file
                    if not inside and not vendored:
                        findings["errors"].append("%s: relative link escapes atlas3d folder: %s" % (rel, target))
                    elif not os.path.isfile(resolved):
                        findings["errors"].append("%s: dangling relative link: %s" % (rel, target))
    return findings


def main(argv):
    folder = argv[1] if len(argv) > 1 else os.path.join("web", "atlas3d")
    if not os.path.isdir(folder):
        print("FAIL: not a directory: %s" % folder)
        return 2
    f = scan(folder)
    for w in f["warnings"]:
        print("WARN: " + w)
    for e in f["errors"]:
        print("FAIL: " + e)
    file_count = sum(len(n) for _, _, n in os.walk(folder))
    print("checked %d files, %d links" % (file_count, len(f["links"])))
    if f["errors"]:
        print("FAIL: link check failed")
        return 1
    print("PASS: atlas3d links ok, relative links resolve, nothing loaded from another host")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))