#!/usr/bin/env python3
"""tests/test_explorer_fixes.py

Acceptance tests for bounty #29 (Block Explorer Fixes + Hardware Museum, Phase 1).

Covers:
  * link-check helper green on every page touched by the fix set;
  * the museum data fixture (web/museum/vintage_architectures.json) parses with
    stdlib json and every row carries arch + year + multiplier keys;
  * regression: no hardcoded http://50.28.86.131 in web/ HTML where a relative
    path exists (grep fixture), and the BCOS badge generator no longer pins
    any 50.28.86.131 host;
  * alt text present on every static <img> in the touched pages;
  * explorer nav links to the Hardware Museum page;
  * realtime.js no longer defaults to a hardcoded localhost:8080 origin;
  * museum asset hrefs (/museum/assets/* 404s) are gone;
  * the fixture regenerates from cpu_vintage_architectures.py (stdlib only).
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

# Site routes served by the node (not files in the static checkout) that pages
# legitimately link to. Anything else must resolve to a real file/dir.
ROUTE_PREFIXES = (
    "/api/",
    "/bcos",
    "/beacon",
    "/block/",
    "/blocks",
    "/claims",
    "/epoch",
    "/explorer",
    "/hall-of-fame",
    "/health",
    "/light-client",
    "/museum",
    "/museum.html",
    "/transactions",
    "/wallet",
    "/wallets.html",
)
# Root-absolute site-route "/" (e.g. dashboard "Dashboard" link) is a node route.
ROUTE_EXACT = {"/", "/explorer"}

TOUCHED_PAGES = [
    REPO / "web" / "museum" / "index.html",
    REPO / "web" / "museum" / "museum.html",
    REPO / "web" / "museum" / "museum3d.html",
    REPO / "web" / "bcos" / "badge-generator.html",
    REPO / "explorer" / "templates" / "ws_explorer.html",
    REPO / "explorer" / "templates" / "dashboard.html",
    REPO / "docs" / "hardware-museum-phase1.md",
]


def _iter_links(text: str) -> list[str]:
    """Collect href/src targets from HTML and markdown links in `text`."""
    links: list[str] = []
    for m in re.finditer(r'(?:href|src)\s*=\s*"([^"]*)"', text):
        links.append(m.group(1))
    for m in re.finditer(r"\[[^\]]*\]\(([^)]+)\)", text):
        links.append(m.group(1))
    return links


def _is_external_or_placeholder(link: str) -> bool:
    link = link.strip()
    if not link or link.startswith(("#", "http://", "https://", "mailto:", "data:", "//")):
        return True
    if link.startswith("{{") or "${" in link:
        return True
    return False


def _resolve_target(file_dir: Path, link: str) -> list[Path]:
    """Candidate filesystem locations for a link target (site docroot is web/)."""
    target = link.split("#")[0].split("?")[0].strip()
    if target.startswith("/"):
        stripped = target.lstrip("/")
        return [REPO / stripped, REPO / "web" / stripped]
    return [(file_dir / target).resolve()]


def check_links(path: Path, allow: tuple[str, ...] = ROUTE_PREFIXES) -> list[str]:
    """Return broken internal links found in `path` (empty list == green)."""
    broken: list[str] = []
    text = path.read_text(encoding="utf-8", errors="replace")
    file_dir = path.parent
    for link in _iter_links(text):
        if _is_external_or_placeholder(link):
            continue
        target = link.split("#")[0].split("?")[0].strip()
        if target in ROUTE_EXACT or any(target.startswith(p) or target == p.rstrip("/") for p in allow):
            continue
        resolved_candidates = _resolve_target(file_dir, link)
        if not any(p.exists() for p in resolved_candidates):
            first = resolved_candidates[0].relative_to(REPO)
            broken.append(f"{path.name}: [{link}] -> {first}")
    return broken


def test_link_check_green_on_touched_pages() -> None:
    broken_total = []
    for page in TOUCHED_PAGES:
        if not page.exists():
            raise AssertionError(f"touched page missing: {page.relative_to(REPO)}")
        broken_total.extend(check_links(page))
    assert broken_total == [], "broken internal links in touched pages:\n" + "\n".join(broken_total)


def _fixture_rows() -> list[dict]:
    fixture = REPO / "web" / "museum" / "vintage_architectures.json"
    assert fixture.exists(), "missing museum fixture web/museum/vintage_architectures.json"
    with fixture.open(encoding="utf-8") as f:
        data = json.load(f)
    return data.get("architectures", data) if isinstance(data, dict) else data


def test_museum_fixture_parses() -> None:
    rows = _fixture_rows()
    assert isinstance(rows, list) and len(rows) > 0, "fixture has no architecture rows"


def test_museum_fixture_row_keys() -> None:
    rows = _fixture_rows()
    assert isinstance(rows, list)
    missing = []
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            missing.append(f"row {i}: not an object")
            continue
        for key in ("arch", "year", "multiplier"):
            if key not in row:
                missing.append(f"row {i} ({row.get('arch', '?')}) missing key {key}")
            elif key == "year" and not isinstance(row["year"], int):
                missing.append(f"row {i}: year is not int")
            elif key == "multiplier" and not isinstance(row["multiplier"], (int, float)):
                missing.append(f"row {i}: multiplier is not numeric")
    assert not missing, "fixture rows missing required keys:\n" + "\n".join(missing)


def test_museum_fixture_reproducible_from_python_tables() -> None:
    exporter = REPO / "tests" / "export_vintage_architectures_json.py"
    assert exporter.exists(), "missing fixture exporter tests/export_vintage_architectures_json.py"
    result = subprocess.run(
        [sys.executable, str(exporter)],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, f"fixture export failed: {result.stderr or result.stdout}"
    fixture = REPO / "web" / "museum" / "vintage_architectures.json"
    assert fixture.exists(), "exporter did not write web/museum/vintage_architectures.json"
    with fixture.open(encoding="utf-8") as f:
        data = json.load(f)
    rows = data.get("architectures", []) if isinstance(data, dict) else data
    assert isinstance(rows, list) and len(rows) > 0
    for row in rows:
        assert {"arch", "year", "multiplier"} <= set(row.keys())


def _web_html_files() -> list[Path]:
    return sorted((REPO / "web").rglob("*.html"))


def test_no_hardcoded_ip_where_relative_path_exists() -> None:
    pattern = re.compile(r"http://50\.28\.86\.131")
    hits = []
    for path in _web_html_files():
        text = path.read_text(encoding="utf-8", errors="replace")
        if pattern.search(text):
            hits.append(str(path.relative_to(REPO)))
    assert not hits, "http://50.28.86.131 still hardcoded in web/ HTML:\n" + "\n".join(hits)


def test_badge_generator_no_longer_pins_bcos_ip() -> None:
    path = REPO / "web" / "bcos" / "badge-generator.html"
    assert path.exists()
    text = path.read_text(encoding="utf-8", errors="replace")
    assert "50.28.86.131" not in text, "badge-generator.html still references host 50.28.86.131"
    assert "const API = '/bcos';" in text, "badge-generator API base not switched to relative path /bcos"


def test_img_alt_present_on_touched_pages() -> None:
    img_tag = re.compile(r"<img\b[^>]*>", re.IGNORECASE | re.DOTALL)
    bad = []
    for page in TOUCHED_PAGES:
        if page.suffix != ".html":
            continue
        text = page.read_text(encoding="utf-8", errors="replace")
        for m in img_tag.finditer(text):
            tag = m.group(0)
            if "alt=" not in tag.lower():
                bad.append(f"{page.name}: <img> without alt: {tag[:120]}")
    assert not bad, "images missing alt text:\n" + "\n".join(bad)


def test_explorer_nav_links_to_hardware_museum() -> None:
    ws = (REPO / "explorer" / "templates" / "ws_explorer.html").read_text(encoding="utf-8", errors="replace")
    dash = (REPO / "explorer" / "templates" / "dashboard.html").read_text(encoding="utf-8", errors="replace")
    for name, text in (("ws_explorer.html", ws), ("dashboard.html", dash)):
        assert "/museum/index.html" in text or "/museum" in text, f"{name} has no museum link in explorer nav"


def test_museum_asset_hrefs_fixed() -> None:
    for name in ("museum.html", "museum3d.html"):
        path = REPO / "web" / "museum" / name
        text = path.read_text(encoding="utf-8", errors="replace")
        assert "/museum/assets/" not in text, f"{name} still references nonexistent /museum/assets/*"


def test_realtime_js_no_hardcoded_localhost_origin() -> None:
    path = REPO / "explorer" / "static" / "js" / "realtime.js"
    assert path.exists()
    text = path.read_text(encoding="utf-8", errors="replace")
    assert "http://localhost:8080" not in text, "realtime.js still defaults httpBase to http://localhost:8080"
    assert "ws://localhost:8080" not in text, "realtime.js still defaults wsUrl to ws://localhost:8080"
    assert "window.location" in text, "realtime.js does not derive defaults from window.location"


def test_new_museum_page_loads_fixture_and_has_nav() -> None:
    page = REPO / "web" / "museum" / "index.html"
    assert page.exists(), "missing Phase-1 page web/museum/index.html"
    text = page.read_text(encoding="utf-8", errors="replace")
    assert "vintage_architectures.json" in text, "web/museum/index.html does not render from the JSON fixture"
    assert "explorer" in text.lower(), "web/museum/index.html has no link back to the explorer"
    assert "Phase 2" in text or "3D" in text, "web/museum/index.html does not note Phase 2 (3D) follow-up"
    js_local = "vintage_architectures.json"
    assert (page.parent / js_local).exists(), "fixture file missing next to the page"


def test_docs_link_added_and_resolvable() -> None:
    doc = REPO / "docs" / "hardware-museum-phase1.md"
    assert doc.exists(), "missing docs/hardware-museum-phase1.md"
    broken = check_links(doc)
    assert broken == [], "broken links in docs/hardware-museum-phase1.md:\n" + "\n".join(broken)
