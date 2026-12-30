# SPDX-License-Identifier: MIT
"""Tests for the static BCOS badge generator and its serving route."""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from flask import Flask

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "web" / "bcos" / "badge-generator.html"

sys.path.insert(0, str(ROOT / "node"))

import bcos_routes  # noqa: E402
from bcos_routes import register_bcos_routes  # noqa: E402


def _helper_script() -> str:
    html = PAGE.read_text(encoding="utf-8")
    start = html.index('<script id="badge-generator-helpers">')
    end = html.index("</script>", start)
    return html[start:end].split(">", 1)[1]


def _run_node(tmp_path, expression):
    if shutil.which("node") is None:
        pytest.skip("node is not installed")

    helper_path = tmp_path / "badge-helpers.cjs"
    helper_path.write_text(_helper_script(), encoding="utf-8")
    runner = (
        "const helpers = require(process.argv[1]);\n"
        "(async function () {\n"
        "  const result = await (function () { return " + expression + "; }());\n"
        "  process.stdout.write(JSON.stringify(result));\n"
        "}());\n"
    )
    completed = subprocess.run(
        ["node", "-e", runner, str(helper_path)],
        check=True,
        capture_output=True,
        text=True,
        timeout=20,
    )
    return json.loads(completed.stdout)


def test_page_has_required_controls_and_endpoints():
    html = PAGE.read_text(encoding="utf-8")

    assert 'id="certInput"' in html
    assert 'id="styleSelect"' in html
    assert 'id="generateBtn"' in html
    assert 'value="flat"' in html
    assert 'value="flat-square"' in html
    assert 'value="for-the-badge"' in html
    assert "/bcos/verify/" in html
    assert "/bcos/badge/" in html
    assert ".svg?style=" in html


def test_page_has_no_hardcoded_private_ip_or_unsafe_html_assignment():
    html = PAGE.read_text(encoding="utf-8")

    assert "50.28.86.131" not in html
    assert "192.168." not in html
    assert "127.0.0.1" not in html
    assert "innerHTML" not in html
    assert "insertAdjacentHTML" not in html


def test_cert_id_validation_rejects_path_quotes_spaces_and_schemes(tmp_path):
    result = _run_node(
        tmp_path,
        """[
          helpers.isValidCertId('BCOS-abc123'),
          helpers.isValidCertId('i8127-pad-1794599227'),
          helpers.isValidCertId('../BCOS-abc'),
          helpers.isValidCertId('BCOS-abc" onerror="x'),
          helpers.isValidCertId('BCOS-abc def'),
          helpers.isValidCertId('javascript:alert(1)'),
          helpers.isValidCertId(''),
          helpers.isValidCertId('a/b')
        ]""",
    )

    assert result == [True, True, False, False, False, False, False, False]


def test_extract_cert_id_accepts_direct_verify_and_badge_urls(tmp_path):
    result = _run_node(
        tmp_path,
        """[
          helpers.extractCertId('BCOS-abc123'),
          helpers.extractCertId('https://rustchain.org/bcos/verify/BCOS-abc123'),
          helpers.extractCertId('https://rustchain.org/bcos/badge/BCOS-abc123.svg'),
          helpers.extractCertId('https://evil.example/bcos/verify/BCOS-abc123'),
          helpers.extractCertId('javascript:alert(1)')
        ]""",
    )

    assert result == [
        "BCOS-abc123",
        "BCOS-abc123",
        "BCOS-abc123",
        None,
        None,
    ]


def test_repo_url_normalization_validates_and_encodes(tmp_path):
    result = _run_node(
        tmp_path,
        """[
          helpers.normalizeRepoInput('https://github.com/Scottcjn/Rustchain'),
          helpers.normalizeRepoInput('Scottcjn/Rustchain.git'),
          helpers.normalizeRepoInput('https://github.com/Scottcjn/Rustchain/issues'),
          helpers.normalizeRepoInput('https://evil.example/Scottcjn/Rustchain'),
          helpers.normalizeRepoInput('javascript:alert(1)'),
          helpers.normalizeRepoInput('https://github.com/Scottcjn/Rust chain')
        ]""",
    )

    assert result[0] == {
        "owner": "Scottcjn",
        "repo": "Rustchain",
        "slug": "Scottcjn/Rustchain",
        "url": "https://github.com/Scottcjn/Rustchain",
    }
    assert result[1]["slug"] == "Scottcjn/Rustchain"
    assert result[2:] == [None, None, None, None]


def test_badge_and_embed_urls_for_all_styles_use_public_https_base(tmp_path):
    result = _run_node(
        tmp_path,
        """helpers.BADGE_STYLES.map(function (style) {
          const embeds = helpers.buildEmbeds('BCOS-abc123', style, 'L1');
          return {
            style: style,
            url: helpers.buildBadgeUrl('BCOS-abc123', style),
            verify: helpers.buildVerifyUrl('BCOS-abc123'),
            markdown: embeds.markdown,
            html: embeds.html,
            embedUrl: embeds.url
          };
        })""",
    )

    assert [item["style"] for item in result] == [
        "flat",
        "flat-square",
        "for-the-badge",
    ]
    for item in result:
        style = item["style"]
        assert item["url"] == (
            "https://rustchain.org/bcos/badge/BCOS-abc123.svg?style=" + style
        )
        assert item["verify"] == "https://rustchain.org/bcos/verify/BCOS-abc123"
        assert item["embedUrl"] == item["url"]
        assert item["markdown"] == (
            "[![BCOS L1 Certified](" + item["url"] + ")](" + item["verify"] + ")"
        )
        assert item["html"] == (
            '<a href="' + item["verify"] + '">\n'
            '  <img src="' + item["url"] + '" alt="BCOS L1 Certified">\n'
            "</a>"
        )


def test_badge_urls_reject_bad_ids_styles_and_api_bases(tmp_path):
    result = _run_node(
        tmp_path,
        """[
          (function () { try { helpers.buildBadgeUrl('../x', 'flat'); return false; } catch (e) { return true; } }()),
          (function () { try { helpers.buildBadgeUrl('BCOS-ok', 'social'); return false; } catch (e) { return true; } }()),
          (function () { try { helpers.buildBadgeUrl('BCOS-ok', 'flat', 'http://127.0.0.1:8099'); return false; } catch (e) { return true; } }()),
          (function () { try { helpers.buildBadgeUrl('BCOS-ok', 'flat', 'https://evil.example'); return false; } catch (e) { return true; } }())
        ]""",
    )

    assert result == [True, True, True, True]


def test_embed_generation_escapes_html_and_markdown(tmp_path):
    result = _run_node(
        tmp_path,
        """[
          helpers.escapeHtml('<img src=x onerror="alert(1)">&'),
          helpers.escapeMarkdown('x](javascript:alert(1)) ![y'),
          helpers.buildEmbeds('BCOS-abc', 'flat', 'L1<script>alert(1)</script>')
        ]""",
    )

    assert result[0] == "&lt;img src=x onerror=&quot;alert(1)&quot;&gt;&amp;"
    assert result[1] == "x\\](javascript:alert(1)) !\\[y"
    assert "<script>" not in result[2]["html"]
    assert "<script>" not in result[2]["markdown"]


def test_verify_response_mapping_normalizes_fields_and_errors(tmp_path):
    result = _run_node(
        tmp_path,
        """[
          helpers.mapVerifyResponse({
            ok: true,
            verified: true,
            commitment_valid: true,
            cert_id: 'BCOS-abc123',
            repo: 'Scottcjn/Rustchain',
            tier: 'l2',
            trust_score: 91.6
          }),
          helpers.mapVerifyResponse({ok: false, error: 'No certificate found'}),
          helpers.mapVerifyResponse({ok: true, cert_id: '../bad'}),
          helpers.mapVerifyResponse(null)
        ]""",
    )

    assert result[0] == {
        "ok": True,
        "certId": "BCOS-abc123",
        "repo": "Scottcjn/Rustchain",
        "tier": "L2",
        "trustScore": 92,
        "verified": True,
        "commitmentValid": True,
    }
    assert result[1] == {"ok": False, "error": "No certificate found"}
    assert result[2]["ok"] is False
    assert result[3]["ok"] is False


def test_find_repo_certificate_uses_normalized_repo_match(tmp_path):
    result = _run_node(
        tmp_path,
        """[
          helpers.findRepoCertificate({certificates: [
            {cert_id: 'BCOS-one', repo: 'other/project'},
            {cert_id: 'BCOS-two', repo: 'Scottcjn/Rustchain'}
          ]}, 'https://github.com/Scottcjn/Rustchain.git'),
          helpers.findRepoCertificate({certificates: [
            {cert_id: '../bad', repo: 'Scottcjn/Rustchain'}
          ]}, 'Scottcjn/Rustchain')
        ]""",
    )

    assert result[0]["cert_id"] == "BCOS-two"
    assert result[1] is None


def test_verify_certificate_uses_same_origin_path_and_maps_response(tmp_path):
    result = _run_node(
        tmp_path,
        """(async function () {
          let requested = '';
          const cert = await helpers.verifyCertificate('BCOS-abc123', async function (path) {
            requested = path;
            return {
              ok: true,
              status: 200,
              json: async function () {
                return {ok: true, cert_id: 'BCOS-abc123', tier: 'L1', trust_score: 70};
              }
            };
          });
          return {requested: requested, certId: cert.certId, tier: cert.tier};
        }())""",
    )

    assert result == {
        "requested": "/bcos/verify/BCOS-abc123",
        "certId": "BCOS-abc123",
        "tier": "L1",
    }


def test_verify_certificate_handles_unreachable_endpoint(tmp_path):
    result = _run_node(
        tmp_path,
        """(async function () {
          try {
            await helpers.verifyCertificate('BCOS-abc123', async function () {
              throw new TypeError('network down');
            });
            return null;
          } catch (error) {
            return {code: error.code, message: error.message};
          }
        }())""",
    )

    assert result["code"] == "unreachable"
    assert "unreachable" in result["message"]


def test_badge_generator_route_serves_static_page(tmp_path):
    app = Flask(__name__)
    register_bcos_routes(app, str(tmp_path / "bcos.db"))
    app.config["TESTING"] = True

    response = app.test_client().get("/bcos/badge-generator")

    assert response.status_code == 200
    assert response.content_type.startswith("text/html")
    body = response.get_data(as_text=True)
    assert "BCOS Badge Generator" in body
    assert 'id="certInput"' in body


def test_badge_generator_route_does_not_accept_user_paths(tmp_path):
    app = Flask(__name__)
    register_bcos_routes(app, str(tmp_path / "bcos.db"))
    app.config["TESTING"] = True

    response = app.test_client().get("/bcos/badge-generator/../bcos_routes.py")

    assert response.status_code == 404
    assert b"def bcos_badge_generator" not in response.data


def test_badge_generator_dir_repo_layout():
    # In the repository the module lives in <repo>/node and web/ is one level up.
    base = os.path.join(os.sep, "srv", "Rustchain", "node")
    expected = os.path.join(os.sep, "srv", "Rustchain", "web", "bcos")
    assert bcos_routes._badge_generator_dir(base) == expected
    assert Path(bcos_routes.BADGE_GENERATOR_DIR) == ROOT / "web" / "bcos"


def test_badge_generator_dir_flat_layout():
    # On a deployed node the Python files sit flat; web/ is beside them.
    base = os.path.join(os.sep, "root", "rustchain")
    expected = os.path.join(os.sep, "root", "rustchain", "web", "bcos")
    assert bcos_routes._badge_generator_dir(base) == expected


def test_badge_generator_route_serves_page_from_flat_layout(tmp_path):
    """Copy the module into a flat directory (no node/ parent) and serve from there."""
    flat = tmp_path / "rustchain"
    (flat / "web" / "bcos").mkdir(parents=True)
    shutil.copy(ROOT / "node" / "bcos_routes.py", flat / "bcos_routes.py")
    shutil.copy(PAGE, flat / "web" / "bcos" / "badge-generator.html")

    spec = importlib.util.spec_from_file_location("bcos_routes_flat", flat / "bcos_routes.py")
    flat_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(flat_module)

    assert Path(flat_module.BADGE_GENERATOR_DIR) == flat / "web" / "bcos"

    app = Flask("flat_layout")
    flat_module.register_bcos_routes(app, str(tmp_path / "bcos.db"))
    app.config["TESTING"] = True
    response = app.test_client().get("/bcos/badge-generator")

    assert response.status_code == 200
    assert "BCOS Badge Generator" in response.get_data(as_text=True)
