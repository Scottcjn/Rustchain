"""Contract tests for the Beacon Atlas 3D viewer (web/atlas3d).

The pure helpers in web/atlas3d/atlas_core.js are run under node against a
sample of the real /beacon/api/agents response; those tests skip when node is
not installed. The static checks need only Python.
"""

import json
import os
import shutil
import subprocess
import sys

import pytest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
WEB_DIR = os.path.join(REPO, "web", "atlas3d")
CORE_JS = os.path.join(WEB_DIR, "atlas_core.js")
INDEX_HTML = os.path.join(WEB_DIR, "index.html")
SAMPLE = os.path.join(REPO, "tests", "fixtures", "atlas3d_agents_sample.json")
TOOLS_DIR = os.path.join(REPO, "tools")

if TOOLS_DIR not in sys.path:
    sys.path.insert(0, TOOLS_DIR)

import atlas3d_linkcheck  # noqa: E402
import atlas3d_render  # noqa: E402

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")


def _sample():
    with open(SAMPLE, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _core(expression, payload):
    """Evaluate a JS expression with `core` (atlas_core.js) and `input` bound."""
    script = (
        "const core = require(process.argv[1]);"
        "const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
        "process.stdout.write(JSON.stringify(%s));" % expression
    )
    proc = subprocess.run(
        [NODE, "-e", script, CORE_JS],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _html():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        return fh.read()


def test_sample_is_the_real_response_shape():
    rows = _sample()
    assert isinstance(rows, list) and len(rows) == 14
    for row in rows:
        assert {"agent_id", "name", "relay", "status"} <= set(row)
    assert {r["status"] for r in rows} == {"active", "presumed_dead"}


@needs_node
def test_plain_array_response_is_rendered():
    rows = _core("core.normalizeAgents(input)", _sample())
    assert [r["agent_id"] for r in rows] == [r["agent_id"] for r in _sample()]
    assert rows[0]["name"] == _sample()[0]["name"]


@needs_node
def test_wrapped_responses_are_accepted():
    sample = _sample()
    for key in ("agents", "relay_agents"):
        rows = _core("core.normalizeAgents(input)", {key: sample})
        assert len(rows) == len(sample)


@needs_node
@pytest.mark.parametrize("payload", [None, {}, {"agents": "x"}, "text", 7, [None, 3, "a", [], {"name": "no id"}]])
def test_unusable_payloads_give_no_agents(payload):
    assert _core("core.normalizeAgents(input)", payload) == []


@needs_node
def test_status_counts_and_active_flag():
    counts = _core("core.countByStatus(core.normalizeAgents(input))", _sample())
    assert counts == {"total": 14, "active": 8, "inactive": 6}
    rows = _core("core.normalizeAgents(input)", _sample())
    assert all(r["active"] == (r["status"] == "active") for r in rows)


@needs_node
def test_active_only_filter_hides_inactive_agents():
    ids = _core("core.atlasFilter(core.normalizeAgents(input), '', true).map(r => r.agent_id)", _sample())
    expected = [r["agent_id"] for r in _sample() if r["status"] == "active"]
    assert ids == expected


@needs_node
def test_search_matches_id_or_name_case_insensitive_without_mutation():
    sample = _sample()
    out = _core(
        "(() => { const rows = core.normalizeAgents(input); const before = JSON.stringify(rows);"
        " return { byName: core.atlasFilter(rows, 'SOPHIA').map(r => r.agent_id),"
        " byId: core.atlasFilter(rows, 'BCN_BORIS').map(r => r.agent_id),"
        " all: core.atlasFilter(rows, '  ').length,"
        " none: core.atlasFilter(rows, 'no-such-agent-xyz').length,"
        " same: JSON.stringify(rows) === before }; })()",
        sample,
    )
    assert out["byName"] == ["bcn_sophia_elya"]
    assert out["byId"] == ["bcn_boris_volkov"]
    assert out["all"] == len(sample)
    assert out["none"] == 0
    assert out["same"] is True


@needs_node
def test_duplicates_dropped_and_fields_bounded():
    payload = [
        {"agent_id": "a1", "name": "x" * 500, "status": "ACTIVE", "relay": "yes"},
        {"agent_id": "a1", "name": "second", "status": "active"},
        {"agent_id": "b\n2", "name": 5},
    ]
    rows = _core("core.normalizeAgents(input)", payload)
    assert [r["agent_id"] for r in rows] == ["a1", "b 2"]
    assert len(rows[0]["name"]) == 160
    assert rows[0]["active"] is True and rows[0]["relay"] is False
    assert rows[1]["name"] == "" and rows[1]["status"] == "unknown" and rows[1]["active"] is False


@needs_node
def test_js_positions_match_python_mirror_and_are_stable():
    sample = _sample()
    js = _core("core.normalizeAgents(input).map(r => core.deriveMarkerPosition(r))", sample)
    again = _core("core.normalizeAgents(input).map(r => core.deriveMarkerPosition(r, core.POS_SEED))", sample)
    assert js == again
    for row, pos in zip(sample, js):
        assert (pos["x"], pos["y"], pos["z"]) == atlas3d_render.derive_position(row["agent_id"])
        assert all(-1000 <= pos[k] <= 1000 for k in "xyz")


@needs_node
def test_epoch_read_from_epoch_endpoint_shape():
    assert _core("core.epochFromPayload(input)", {"epoch": 392, "slot": 56561}) == 392
    assert _core("core.epochFromPayload(input)", [1, 2]) is None
    assert _core("core.epochFromPayload(input)", {"epoch": "392"}) is None


def test_core_sections_are_pure():
    with open(CORE_JS, "r", encoding="utf-8") as fh:
        assert atlas3d_render.check_core(fh.read()) == []


def test_html_contract_passes():
    assert atlas3d_render.check_html_contract(_html()) == []


def test_page_ships_no_placeholder_agents():
    assert not os.path.exists(os.path.join(WEB_DIR, "atlas_data.js"))
    html = _html()
    assert "ATLAS_FIXTURE" not in html
    assert 'id="empty"' in html and "Nothing to show" in html


def test_page_fetches_same_origin_paths_only():
    html = _html()
    assert "'/beacon/atlas'" in html and "'/beacon/api/agents'" in html
    assert "50.28.86.131" not in html and "https://" not in html and "http://" not in html


def test_page_uses_vendored_three_and_imported_orbit_controls():
    html = _html()
    assert "../museum/vendor/three.module.js" in html
    assert "../museum/vendor/OrbitControls.js" in html
    assert "unpkg" not in html and "importmap" not in html
    assert "new OrbitControls(" in html and "THREE.OrbitControls" not in html
    for name in ("three.module.js", "OrbitControls.js"):
        assert os.path.isfile(os.path.join(REPO, "web", "museum", "vendor", name))


def test_html_contract_rejects_the_old_page_patterns():
    html = _html()
    bad_ip = html.replace("'/beacon/atlas'", "'https://50.28.86.131/beacon/atlas'")
    assert any("host or IP" in p for p in atlas3d_render.check_html_contract(bad_ip))
    bad_html = html.replace("title.textContent =", "title.innerHTML =")
    assert any("text nodes" in p for p in atlas3d_render.check_html_contract(bad_html))
    bad_cdn = html.replace("../museum/vendor/three.module.js", "https://unpkg.com/three@0.160.0/build/three.module.js")
    assert atlas3d_render.check_html_contract(bad_cdn) != []


def test_links_resolve_and_nothing_external():
    findings = atlas3d_linkcheck.scan(WEB_DIR)
    assert findings["errors"] == []
    assert ("index.html", "../museum/vendor/three.module.js") in findings["links"]


def test_render_tool_main_exits_zero():
    proc = subprocess.run(
        [sys.executable, os.path.join(TOOLS_DIR, "atlas3d_render.py"), SAMPLE, WEB_DIR],
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "PASS" in proc.stdout


def test_linkcheck_main_exits_zero():
    proc = subprocess.run(
        [sys.executable, os.path.join(TOOLS_DIR, "atlas3d_linkcheck.py"), WEB_DIR],
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
