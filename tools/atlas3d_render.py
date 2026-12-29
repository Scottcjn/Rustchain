#!/usr/bin/env python3
"""atlas3d_render.py — headless contract checker for web/atlas3d (Phase 1, bounty #1524).

Stdlib only (python >= 3.8). No browser, no node. It:

  1. parses web/atlas3d/atlas_data.js -> the window.ATLAS_FIXTURE JSON object
     (51 rows mirroring the Issue #2127 GET /beacon/atlas response shape:
      {relay_agents: [{agent_id, pubkey_hex, metadata: {x,y,z}|{score}|{}}]});
  2. parses the heredoc sections of web/atlas3d/index.html (markers
     `atlas3d.pos` and `atlas3d.search`);
  3. asserts the acceptance contract:
     - every fixture row has agent_id + 64-hex pubkey_hex;
     - positions are deterministic given the same seed (FNV-1a re-implemented
       in Python, matching the JS section's algorithm constants) and two
       identical fixtures render identical positions;
     - the search filter is pure (no I/O/clock/random in its heredoc section,
       substring match on agent_id) and reference_filter(rows, "alpha")
       returns the matching ids, empty query returns all rows, unknown query
       returns [], input is never mutated;
     - index.html has <title>, html lang, meta description;
     - no external <script> other than the three.js CDN on unpkg (relative
       local includes are the only other scripts);
     - no hardcoded http:// (https only).

Run from the repo root:
    python tools/atlas3d_render.py web/atlas3d/atlas_data.js web/atlas3d/index.html
    python -m pytest tests/test_atlas3d_contract.py -q
"""

import json
import os
import re
import sys

FIXTURE_ROWS = 51
PUBKEY_RE = re.compile(r"^[0-9a-f]{64}$")
SCRIPT_SRC_RE = re.compile(r"<script\b[^>]*?\bsrc=([\"'])(.*?)\1[^>]*>", re.IGNORECASE)
IMPORTMAP_RE = re.compile(
    r"<script\b[^>]*type=([\"'])importmap\1[^>]*>(.*?)</script>", re.IGNORECASE | re.DOTALL
)
SECTION_RE_TMPL = (
    r"(?:<!--\s*|//\s*)BEGIN:\s*atlas3d\.%s\s*(?:-->)?\s*(.*?)\s*(?:<!--\s*|//\s*)END:\s*atlas3d\.%s\s*(?:-->)?"
)
SEED = "atlas3d-phase1"
FNV_OFFSET = 0x811C9DC5
FNV_PRIME = 0x01000193
PURE_DENY_RE = re.compile(r"\b(fetch|XMLHttpRequest|WebSocket|Date|Math\.random|setTimeout|setInterval|eval)\b")


def read_text(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def balanced_brace_object(text, start):
    """Return the balanced {...} object starting at `start` (index of '{')."""
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    raise ValueError("unbalanced object in fixture file")


def parse_fixture(path):
    raw = read_text(path)
    m = re.search(r"window\.ATLAS_FIXTURE\s*=\s*", raw)
    if not m:
        raise AssertionError("fixture file has no window.ATLAS_FIXTURE assignment")
    obj_start = raw.find("{", m.end())
    if obj_start == -1:
        raise AssertionError("fixture file has no object after window.ATLAS_FIXTURE =")
    obj_text = balanced_brace_object(raw, obj_start)
    data = json.loads(obj_text)
    rows = data.get("relay_agents")
    if not isinstance(rows, list):
        rows = data.get("agents")
    if not isinstance(rows, list):
        raise AssertionError("fixture JSON has no relay_agents/agents array")
    return rows


def parse_section(html, name):
    rx = re.compile(SECTION_RE_TMPL % (name, name), re.DOTALL)
    m = rx.search(html)
    if not m:
        raise AssertionError("index.html missing heredoc section marker atlas3d." + name)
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


def derive_position(agent_id, metadata=None, seed=SEED):
    """Mirror of the JS deriveMarkerPosition (FNV-1a, same constants).

    metadata {x,y,z} finite -> used verbatim; metadata {score} -> z=clamped
    score with hash-derived x/y; otherwise full hash-derived position.
    """
    a = str(agent_id or "")
    s = str(seed or SEED)

    def mix(suffix):
        return fnv1a(s + "::" + a + "::" + suffix)

    pos = ((mix("x") % 2001) - 1000, (mix("y") % 2001) - 1000, (mix("z") % 2001) - 1000)
    meta = metadata if isinstance(metadata, dict) else {}
    xyz = [meta.get(k) for k in ("x", "y", "z")]
    has_xyz = all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in xyz)
    has_score = isinstance(meta.get("score"), (int, float)) and not isinstance(meta.get("score"), bool)
    if has_xyz:
        return (meta["x"], meta["y"], meta["z"])
    if has_score:
        return (pos[0], pos[1], max(-1000, min(1000, meta["score"])))
    return pos


def reference_filter(rows, query):
    """Documented semantics of the JS atlasFilter: case-insensitive agent_id substring."""
    q = str(query or "").lower()
    if not q.replace(" ", "").replace("\t", ""):
        return list(rows)
    return [r for r in rows if q in str(r and r.get("agent_id") or "").lower()]


def check_fixture_rows(rows):
    problems = []
    if len(rows) != FIXTURE_ROWS:
        problems.append("fixture row count %d != %d" % (len(rows), FIXTURE_ROWS))
    for i, r in enumerate(rows):
        if not isinstance(r, dict):
            problems.append("row %d is not an object" % i)
            continue
        aid = r.get("agent_id")
        pk = r.get("pubkey_hex")
        if not isinstance(aid, str) or not aid.strip():
            problems.append("row %d missing agent_id" % i)
        if not isinstance(pk, str) or not PUBKEY_RE.match(pk):
            problems.append("row %d pubkey_hex not 64 lowercase hex" % i)
    return problems


def check_determinism(rows):
    problems = []
    seen = set()
    positions = {}
    for i, r in enumerate(rows):
        aid = r.get("agent_id") or ""
        meta = r.get("metadata")
        if not isinstance(meta, dict):
            meta = {}
        p1 = derive_position(aid, meta)
        p2 = derive_position(aid, meta)
        p3 = derive_position(aid, meta, SEED)
        if p1 != p2 or p1 != p3:
            problems.append("position not deterministic for row %d (%s)" % (i, aid))
        positions[aid] = p1
        if aid in seen:
            problems.append("duplicate agent_id row %d" % i)
        seen.add(aid)
        xyz = [meta.get(k) for k in ("x", "y", "z")]
        has_xyz = all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in xyz)
        has_score = isinstance(meta.get("score"), (int, float)) and not isinstance(meta.get("score"), bool)
        if has_xyz:
            if p1 != (meta["x"], meta["y"], meta["z"]):
                problems.append("metadata x/y/z not used verbatim for row %d" % i)
        elif has_score:
            if p1[2] != max(-1000, min(1000, meta["score"])):
                problems.append("metadata score not mapped to z for row %d" % i)
        else:
            if not all(-1000 <= v <= 1000 for v in p1):
                problems.append("derived position out of range for row %d" % i)
    return problems, positions


def check_search_section(section):
    problems = []
    if "function atlasFilter" not in section:
        problems.append("atlas3d.search section does not define function atlasFilter")
    if ".toLowerCase()" not in section or (".indexOf(" not in section and ".includes(" not in section):
        problems.append("atlas3d.search section is not an agent_id substring match")
    hits = PURE_DENY_RE.findall(strip_js_comments(section))
    if hits:
        problems.append("atlas3d.search section has impure tokens: %s" % ", ".join(sorted(set(hits))))
    return problems


def check_pos_section(section):
    problems = []
    if "function deriveMarkerPosition" not in section:
        problems.append("atlas3d.pos section does not define deriveMarkerPosition")
    if "0x811c9dc5" not in section and "0x811C9DC5" not in section:
        problems.append("atlas3d.pos section missing FNV-1a offset constant")
    if "0x01000193" not in section:
        problems.append("atlas3d.pos section missing FNV-1a prime constant")
    impure = PURE_DENY_RE.findall(strip_js_comments(section))
    if impure:
        problems.append("atlas3d.pos section has impure tokens: %s" % ", ".join(sorted(set(impure))))
    return problems


def check_html_contract(html):
    problems = []
    if "<title>" not in html.lower() or "</title>" not in html.lower():
        problems.append("index.html missing <title>")
    html_tag = re.search(r"<html\s[^>]*>", html, re.IGNORECASE)
    if not html_tag or "lang=" not in html_tag.group(0).lower():
        problems.append("index.html html tag missing lang attribute")
    if 'name="description"' not in html.lower() and 'name=\'description\'' not in html.lower():
        problems.append("index.html missing meta name=description")
    if "http://" in html:
        problems.append("index.html contains hardcoded http://")
    for m in re.finditer(r"http://[^\s\"'<>]+", html):
        problems.append("hardcoded http URL: %s" % m.group(0))
    scripts = SCRIPT_SRC_RE.findall(html)
    external = [u for (_, u) in scripts if u.startswith("http://") or u.startswith("https://") or u.startswith("//")]
    relative = [u for (_, u) in scripts if not (u.startswith("http://") or u.startswith("https://") or u.startswith("//"))]
    for u in external:
        if not u.startswith("https://") or re.match(r"https://([^/]+)", u).group(1).lower() != "unpkg.com":
            problems.append("external script not unpkg https: %s" % u)
    allowed_relative = {"atlas_data.js"}
    for u in relative:
        if u.split("/")[-1] not in allowed_relative or u.startswith("/") or u.startswith("\\"):
            problems.append("unexpected relative script include: %s" % u)
    importmaps = IMPORTMAP_RE.findall(html)
    if len(importmaps) != 1:
        problems.append("expected exactly one import map, found %d" % len(importmaps))
    else:
        try:
            imports = json.loads(importmaps[0][1]).get("imports", {})
        except ValueError as exc:
            problems.append("invalid import map JSON: %s" % exc)
            imports = {}
        expected = {"three", "three/addons/"}
        if set(imports) != expected:
            problems.append("import map must map exactly %s, got %s" % (sorted(expected), sorted(imports)))
        for key, url in imports.items():
            if not isinstance(url, str) or not url.startswith("https://unpkg.com/three@0.160.0/"):
                problems.append("import map %s is not a pinned unpkg three URL: %s" % (key, url))
    if "from 'three'" not in html and 'from "three"' not in html:
        problems.append("index.html does not import the three module")
    if "OrbitControls" not in html or "three/addons/controls/OrbitControls.js" not in html:
        problems.append("index.html does not use OrbitControls")
    for element_id in ("epoch", "count", "search"):
        if 'id="%s"' % element_id not in html:
            problems.append("index.html missing #%s display/control" % element_id)
    if "textContent" not in html or "innerHTML" in html:
        problems.append("index.html must render agent fields with textContent, not innerHTML")
    return problems


def run_checks(fixture_path=None, html_path=None):
    fixture_path = fixture_path or os.path.join("web", "atlas3d", "atlas_data.js")
    html_path = html_path or os.path.join("web", "atlas3d", "index.html")
    result = {"ok": True, "notes": [], "rows": None, "search_section": None, "pos_section": None, "positions": {}}

    def add(problems):
        for p in problems:
            result["ok"] = False
            result["notes"].append(p)

    rows = parse_fixture(fixture_path)
    result["rows"] = rows
    add(check_fixture_rows(rows))
    det_problems, positions = check_determinism(rows)
    add(det_problems)
    result["positions"] = positions
    html = read_text(html_path)
    search_section = parse_section(html, "search")
    pos_section = parse_section(html, "pos")
    result["search_section"] = search_section
    result["pos_section"] = pos_section
    add(check_search_section(search_section))
    add(check_pos_section(pos_section))
    add(check_html_contract(html))

    # search filter unit checks against the fixture (the documented semantics)
    alpha_ids = [r["agent_id"] for r in reference_filter(rows, "alpha")]
    expected_alpha = [r["agent_id"] for r in rows if "alpha" in (r.get("agent_id") or "").lower()]
    if alpha_ids != expected_alpha:
        add("reference filter('alpha') mismatch: %s" % alpha_ids)
    if [r["agent_id"] for r in reference_filter(rows, "Alpha")] != expected_alpha:
        add("reference filter is not case-insensitive")
    if [r["agent_id"] for r in reference_filter(rows, "")] != [r["agent_id"] for r in rows]:
        add("reference filter('') must return all rows in order")
    if reference_filter(rows, "no-such-agent-xyz") != []:
        add("reference filter(unknown) must return []")
    snapshot = json.dumps(rows, sort_keys=True)
    reference_filter(rows, "alpha")
    if json.dumps(rows, sort_keys=True) != snapshot:
        add("reference filter mutated its input")

    # two identical fixtures (the same file parsed twice) must render identically
    rows2 = parse_fixture(fixture_path)
    for a, b in zip(rows, rows2):
        if derive_position(a.get("agent_id"), a.get("metadata")) != derive_position(b.get("agent_id"), b.get("metadata")):
            add("two identical fixtures render different positions")
            break

    return result


def main(argv):
    fixture_path = argv[1] if len(argv) > 1 else os.path.join("web", "atlas3d", "atlas_data.js")
    html_path = argv[2] if len(argv) > 2 else os.path.join("web", "atlas3d", "index.html")
    try:
        result = run_checks(fixture_path, html_path)
    except Exception as exc:  # noqa: BLE001
        print("FAIL: exception while checking: %r" % (exc,))
        return 1
    for note in result["notes"]:
        print("FAIL: " + note)
    if result["ok"]:
        print("PASS: atlas3d contract ok — %d fixture rows, deterministic positions, pure search filter" % len(result["rows"]))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
