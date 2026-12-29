"""tests/test_atlas3d_contract.py — headless contract tests for web/atlas3d (bounty #1524, phase 1).

Stdlib + pytest only. Exercises tools/atlas3d_render.py (fixture parsing,
deterministic positions, pure search filter, html contract) and
tools/atlas3d_linkcheck.py (relative links resolve, https-only, unpkg-only
external scripts) against web/atlas3d/index.html + web/atlas3d/atlas_data.js.
"""

import json
import os
import re
import subprocess
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ATLAS_DIR = os.path.join(REPO_ROOT, "web", "atlas3d")
FIXTURE = os.path.join(ATLAS_DIR, "atlas_data.js")
HTML = os.path.join(ATLAS_DIR, "index.html")

sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, os.path.join(REPO_ROOT, "tools"))

import atlas3d_linkcheck  # noqa: E402
import atlas3d_render  # noqa: E402


def _rows():
    return atlas3d_render.parse_fixture(FIXTURE)


def _positions(rows):
    return {r["agent_id"]: atlas3d_render.derive_position(r.get("agent_id"), r.get("metadata")) for r in rows}


def test_fixture_shape_matches_2127_api():
    rows = _rows()
    assert len(rows) == atlas3d_render.FIXTURE_ROWS
    assert isinstance(rows, list)
    for r in rows:
        assert isinstance(r, dict)
        assert set(r.keys()) >= {"agent_id", "pubkey_hex", "metadata"}
        assert isinstance(r["metadata"], dict)


def test_every_fixture_row_has_agent_id_and_pubkey():
    rows = _rows()
    for i, r in enumerate(rows):
        assert isinstance(r.get("agent_id"), str) and r["agent_id"].strip(), "row %d missing agent_id" % i
        assert isinstance(r.get("pubkey_hex"), str), "row %d missing pubkey_hex" % i
        assert atlas3d_render.PUBKEY_RE.match(r["pubkey_hex"]), "row %d pubkey_hex not 64 lowercase hex" % i


def test_positions_deterministic_given_same_seed():
    rows = _rows()
    pos_a = _positions(rows)
    pos_b = _positions(rows)
    pos_c = {r["agent_id"]: atlas3d_render.derive_position(r.get("agent_id"), r.get("metadata"), "atlas3d-phase1") for r in rows}
    assert pos_a == pos_b == pos_c


def test_two_identical_fixtures_render_identically():
    rows_a = atlas3d_render.parse_fixture(FIXTURE)
    rows_b = atlas3d_render.parse_fixture(FIXTURE)
    assert json.dumps(rows_a, sort_keys=True) == json.dumps(rows_b, sort_keys=True)
    assert _positions(rows_a) == _positions(rows_b)


def test_metadata_and_hash_position_rules():
    rows = _rows()
    for i, r in enumerate(rows):
        meta = r["metadata"]
        if not isinstance(meta, dict):
            meta = {}
        p = atlas3d_render.derive_position(r.get("agent_id"), meta)
        xyz = [meta.get(k) for k in ("x", "y", "z")]
        has_xyz = all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in xyz)
        has_score = isinstance(meta.get("score"), (int, float)) and not isinstance(meta.get("score"), bool)
        if has_xyz:
            assert p == (meta["x"], meta["y"], meta["z"]), "row %d metadata x/y/z not used verbatim" % i
        elif has_score:
            assert p[2] == max(-1000, min(1000, meta["score"])), "row %d score not mapped to z" % i
        else:
            assert all(-1000 <= v <= 1000 for v in p), "row %d derived position out of range" % i


def test_search_filter_section_is_pure():
    html = atlas3d_render.read_text(HTML)
    section = atlas3d_render.parse_section(html, "search")
    assert "function atlasFilter" in section
    assert ".toLowerCase()" in section
    assert ".indexOf(" in section or ".includes(" in section
    assert not atlas3d_render.PURE_DENY_RE.findall(section), "impure tokens in search section"


def test_pos_section_is_deterministic_no_randomness():
    html = atlas3d_render.read_text(HTML)
    section = atlas3d_render.parse_section(html, "pos")
    assert "function deriveMarkerPosition" in section
    assert "0x811c9dc5" in section or "0x811C9DC5" in section
    assert "0x01000193" in section
    assert not atlas3d_render.PURE_DENY_RE.findall(atlas3d_render.strip_js_comments(section))


def test_search_filter_unit_alpha_matches_ids():
    rows = _rows()
    got = [r["agent_id"] for r in atlas3d_render.reference_filter(rows, "alpha")]
    expected = [r["agent_id"] for r in rows if "alpha" in (r.get("agent_id") or "").lower()]
    assert got == expected, "reference_filter('alpha') returned %s" % got
    got_upper = [r["agent_id"] for r in atlas3d_render.reference_filter(rows, "Alpha")]
    assert got_upper == expected, "reference_filter('Alpha') is not case-insensitive"


def test_search_filter_empty_returns_all_and_unknown_returns_empty_and_no_mutation():
    rows = _rows()
    assert [r["agent_id"] for r in atlas3d_render.reference_filter(rows, "")] == [r["agent_id"] for r in rows]
    assert [r["agent_id"] for r in atlas3d_render.reference_filter(rows, "   ")] == [r["agent_id"] for r in rows]
    assert atlas3d_render.reference_filter(rows, "no-such-agent-xyz") == []
    snap = json.dumps(rows, sort_keys=True)
    atlas3d_render.reference_filter(rows, "alpha")
    assert json.dumps(rows, sort_keys=True) == snap, "reference_filter mutated input"


def test_html_contract_title_lang_meta():
    html = atlas3d_render.read_text(HTML)
    assert "<title>" in html.lower() and "</title>" in html.lower()
    html_tag = re.search(r"<html\s[^>]*>", html, re.IGNORECASE)
    assert html_tag and "lang=" in html_tag.group(0).lower()
    assert 'name="description"' in html.lower()
    assert "http://" not in html


def test_html_scripts_only_unpkg_cdn_and_relative_fixture():
    html = atlas3d_render.read_text(HTML)
    scripts = atlas3d_render.SCRIPT_SRC_RE.findall(html)
    external = [u for (_, u) in scripts if u.startswith("http://") or u.startswith("https://") or u.startswith("//")]
    relative = [u for (_, u) in scripts if not (u.startswith("http://") or u.startswith("https://") or u.startswith("//"))]
    for _, u in external:
        assert u.startswith("https://") and re.match(r"https://([^/]+)", u).group(1).lower() == "unpkg.com", u
    assert all(u.split("/")[-1] == "atlas_data.js" for u in relative), relative
    importmaps = atlas3d_render.IMPORTMAP_RE.findall(html)
    assert len(importmaps) == 1, importmaps
    imports = json.loads(importmaps[0][1])["imports"]
    assert set(imports) == {"three", "three/addons/"}
    for url in imports.values():
        assert url.startswith("https://unpkg.com/three@0.160.0/"), url
    assert "three/addons/controls/OrbitControls.js" in html


def test_html_has_epoch_count_search_and_safe_text_rendering():
    html = atlas3d_render.read_text(HTML)
    assert 'id="epoch"' in html
    assert 'id="count"' in html
    assert 'id="search"' in html
    assert "textContent" in html
    assert "innerHTML" not in html


def test_fixture_is_marked_as_fixture_not_live():
    fixture = atlas3d_render.read_text(FIXTURE)
    assert "FIXTURE" in fixture
    assert "NOT live data" in fixture
    assert "fixture display value" in fixture


def test_no_http_hardcoded_in_web_atlas3d():
    scan_result = atlas3d_linkcheck.scan(ATLAS_DIR)
    http_errors = [e for e in scan_result["errors"] if "http://" in e]
    assert not http_errors, http_errors
    for name in os.listdir(ATLAS_DIR):
        p = os.path.join(ATLAS_DIR, name)
        if os.path.isfile(p):
            assert "http://" not in atlas3d_render.read_text(p), "http:// hardcoded in " + name


def test_relative_links_in_web_atlas3d_resolve():
    scan_result = atlas3d_linkcheck.scan(ATLAS_DIR)
    dangling = [e for e in scan_result["errors"] if "dangling" in e or "escapes" in e]
    assert not dangling, dangling


def test_tool_main_exits_zero():
    proc = subprocess.run(
        [sys.executable, os.path.join(REPO_ROOT, "tools", "atlas3d_render.py"), FIXTURE, HTML],
        capture_output=True, text=True, cwd=REPO_ROOT,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_linkcheck_main_exits_zero():
    proc = subprocess.run(
        [sys.executable, os.path.join(REPO_ROOT, "tools", "atlas3d_linkcheck.py"), ATLAS_DIR],
        capture_output=True, text=True, cwd=REPO_ROOT,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
