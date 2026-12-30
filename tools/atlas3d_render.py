#!/usr/bin/env python3
"""atlas3d_render.py: headless contract checker for web/atlas3d.

Stdlib only. No browser. It checks that:

  * web/atlas3d/atlas_core.js defines the pure sections (atlas3d.pos,
    atlas3d.normalize, atlas3d.search) with no I/O, clock or randomness;
  * the Python mirror of the position hash is deterministic for the rows of
    an agent-list JSON file (the real response shape: a plain array of
    {agent_id, name, relay, status, ...});
  * web/atlas3d/index.html has title/lang/description, loads no script from
    another origin, hard-codes no host or IP, fetches only same-origin
    relative paths, ships no placeholder agent data, and renders agent
    fields with text nodes only.

Run from the repo root:
    python tools/atlas3d_render.py tests/fixtures/atlas3d_agents_sample.json
    python -m pytest tests/test_atlas3d_contract.py -q
"""

import json
import os
import re
import sys

SECTION_RE_TMPL = r"//\s*BEGIN:\s*atlas3d\.%s\s*(.*?)\s*//\s*END:\s*atlas3d\.%s"
SCRIPT_SRC_RE = re.compile(r"<script\b[^>]*?\bsrc=([\"'])(.*?)\1[^>]*>", re.IGNORECASE)
IMPORT_FROM_RE = re.compile(r"\bfrom\s+(['\"])(.*?)\1")
ABSOLUTE_URL_RE = re.compile(r"(?:https?:)?//[A-Za-z0-9.-]+\.[A-Za-z]{2,}|https?://\d|\b\d{1,3}(?:\.\d{1,3}){3}\b")
SEED = "atlas3d-phase1"
FNV_OFFSET = 0x811C9DC5
FNV_PRIME = 0x01000193
PURE_DENY_RE = re.compile(
    r"\b(fetch|XMLHttpRequest|WebSocket|Date|Math\.random|setTimeout|setInterval|eval|document|window)\b"
)
CORE_SECTIONS = ("pos", "normalize", "search")
ALLOWED_SCRIPT_SRC = {"atlas_core.js"}
ALLOWED_IMPORTS = {"../museum/vendor/three.module.js", "../museum/vendor/OrbitControls.js"}
REQUIRED_FETCH_PATHS = ("/beacon/atlas", "/beacon/api/agents")


def read_text(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def parse_section(source, name):
    m = re.search(SECTION_RE_TMPL % (name, name), source, re.DOTALL)
    if not m:
        raise AssertionError("atlas_core.js missing section marker atlas3d." + name)
    return m.group(1)


def strip_js_comments(code):
    """Remove // and /* */ comments so purity checks inspect executable code only."""
    out = []
    i = 0
    n = len(code)
    in_str = None
    while i < n:
        ch = code[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(code[i + 1])
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue
        if ch in "\"'`":
            in_str = ch
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and code[i + 1] == "/":
            j = code.find("\n", i + 2)
            i = n if j == -1 else j
            continue
        if ch == "/" and i + 1 < n and code[i + 1] == "*":
            j = code.find("*/", i + 2)
            i = n if j == -1 else j + 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def fnv1a(text):
    h = FNV_OFFSET
    for ch in text:
        h ^= ord(ch)
        h = (h * FNV_PRIME) & 0xFFFFFFFF
    return h


def derive_position(agent_id, seed=SEED):
    """Mirror of deriveMarkerPosition in atlas_core.js (ASCII agent ids)."""
    a = str(agent_id or "")
    s = str(seed or SEED)
    return tuple((fnv1a(s + "::" + a + "::" + axis) % 2001) - 1000 for axis in ("x", "y", "z"))


def load_agent_rows(path):
    """Load an agent list in any of the shapes normalizeAgents accepts."""
    data = json.loads(read_text(path))
    if isinstance(data, dict):
        data = data.get("agents") if isinstance(data.get("agents"), list) else data.get("relay_agents")
    if not isinstance(data, list):
        raise AssertionError("agent list file is not an array (or {agents|relay_agents: [...]})")
    return [r for r in data if isinstance(r, dict) and isinstance(r.get("agent_id"), str) and r["agent_id"].strip()]


def check_core(source):
    problems = []
    sections = {}
    for name in CORE_SECTIONS:
        try:
            sections[name] = parse_section(source, name)
        except AssertionError as exc:
            problems.append(str(exc))
            continue
        hits = PURE_DENY_RE.findall(strip_js_comments(sections[name]))
        if hits:
            problems.append("atlas3d.%s section has impure tokens: %s" % (name, ", ".join(sorted(set(hits)))))
    pos = sections.get("pos", "")
    if "function deriveMarkerPosition" not in pos:
        problems.append("atlas3d.pos section does not define deriveMarkerPosition")
    if "0x811c9dc5" not in pos.lower() or "0x01000193" not in pos:
        problems.append("atlas3d.pos section missing FNV-1a constants")
    norm = sections.get("normalize", "")
    if "function normalizeAgents" not in norm or "Array.isArray(payload)" not in norm:
        problems.append("atlas3d.normalize must accept a plain JSON array")
    if "function atlasFilter" not in sections.get("search", ""):
        problems.append("atlas3d.search section does not define atlasFilter")
    return problems


def check_determinism(rows):
    problems = []
    positions = {}
    for r in rows:
        aid = r["agent_id"]
        p = derive_position(aid)
        if p != derive_position(aid) or p != derive_position(aid, SEED):
            problems.append("position not deterministic for %s" % aid)
        if not all(-1000 <= v <= 1000 for v in p):
            problems.append("position out of range for %s" % aid)
        positions[aid] = p
    return problems, positions


def check_html_contract(html):
    problems = []
    low = html.lower()
    if "<title>" not in low or "</title>" not in low:
        problems.append("index.html missing <title>")
    html_tag = re.search(r"<html\s[^>]*>", html, re.IGNORECASE)
    if not html_tag or "lang=" not in html_tag.group(0).lower():
        problems.append("index.html html tag missing lang attribute")
    if 'name="description"' not in low:
        problems.append("index.html missing meta name=description")
    for m in ABSOLUTE_URL_RE.finditer(html):
        problems.append("index.html hard-codes a host or IP: %s" % m.group(0))
    for _, src in SCRIPT_SRC_RE.findall(html):
        if src not in ALLOWED_SCRIPT_SRC:
            problems.append("unexpected script include: %s" % src)
    if "importmap" in low:
        problems.append("index.html must not use an import map (three.js is vendored)")
    imports = {target for _, target in IMPORT_FROM_RE.findall(html)}
    if imports != ALLOWED_IMPORTS:
        problems.append("module imports must be exactly %s, got %s" % (sorted(ALLOWED_IMPORTS), sorted(imports)))
    if "new OrbitControls(" not in html:
        problems.append("index.html must construct the imported OrbitControls")
    for path in REQUIRED_FETCH_PATHS:
        if "'%s'" % path not in html:
            problems.append("index.html does not request %s" % path)
    if "ATLAS_FIXTURE" in html or "atlas_data.js" in html:
        problems.append("index.html must not ship placeholder agent data")
    if 'id="empty"' not in html:
        problems.append("index.html missing the empty state element")
    for element_id in ("epoch", "count", "search", "activeOnly", "status"):
        if 'id="%s"' % element_id not in html:
            problems.append("index.html missing #%s display/control" % element_id)
    if "textContent" not in html or "innerHTML" in html or "insertAdjacentHTML" in html:
        problems.append("index.html must render agent fields with text nodes, not HTML strings")
    return problems


def run_checks(agents_path, web_dir=None):
    web_dir = web_dir or os.path.join("web", "atlas3d")
    result = {"ok": True, "notes": [], "rows": [], "positions": {}}

    def add(problems):
        for p in problems:
            result["ok"] = False
            result["notes"].append(p)

    add(check_core(read_text(os.path.join(web_dir, "atlas_core.js"))))
    add(check_html_contract(read_text(os.path.join(web_dir, "index.html"))))
    if os.path.exists(os.path.join(web_dir, "atlas_data.js")):
        add(["web/atlas3d/atlas_data.js (placeholder agents) must not be shipped"])
    rows = load_agent_rows(agents_path)
    result["rows"] = rows
    if not rows:
        add(["agent list file has no usable rows"])
    det_problems, positions = check_determinism(rows)
    add(det_problems)
    result["positions"] = positions
    return result


def main(argv):
    if len(argv) < 2:
        print("usage: atlas3d_render.py <agents.json> [web/atlas3d]")
        return 2
    try:
        result = run_checks(argv[1], argv[2] if len(argv) > 2 else None)
    except Exception as exc:  # noqa: BLE001
        print("FAIL: exception while checking: %r" % (exc,))
        return 1
    for note in result["notes"]:
        print("FAIL: " + note)
    if result["ok"]:
        print("PASS: atlas3d contract ok, %d agent rows, deterministic positions" % len(result["rows"]))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
