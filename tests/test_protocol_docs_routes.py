# SPDX-License-Identifier: MIT
"""Every endpoint named in docs/protocol/*.md must be a route the node registers.

The docs are read for "GET /path" and "POST /path" mentions. The routes are
read from the node sources as text (no import, no network), so the test also
runs where the node's dependencies are not installed.

Sources and how they reach the running app:
  - node/rustchain_v2_integrated_v2.2.1_rip200.py: @app.route(...) at import time
  - node/service_catalog.py: blueprint with url_prefix "/catalog", registered
    by node/wsgi.py through register_service_catalog()
  - node/api_v1.py: blueprint with url_prefix "/api/v1", registered by the
    integrated node through register_api_v1()
"""
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
DOCS_DIR = REPO / "docs" / "protocol"
NODE_DIR = REPO / "node"

ROUTE_SOURCES = (
    "rustchain_v2_integrated_v2.2.1_rip200.py",
    "service_catalog.py",
    "api_v1.py",
)

_ROUTE_RE = re.compile(
    r"""\.route\(\s*(['"])(?P<path>[^'"]*)\1(?P<rest>[^)]*)\)""")
_METHODS_RE = re.compile(r"methods\s*=\s*[\[(](?P<list>[^\])]*)[\])]")
_PREFIX_RE = re.compile(r"""url_prefix\s*=\s*(['"])(?P<prefix>[^'"]*)\1""")
_DOC_ENDPOINT_RE = re.compile(r"\b(GET|POST)\s+(/[^\s`\"'|)\]]*)")
_PARAM_RE = re.compile(r"<[^>/]*>|\{[^}/]*\}")


def normalize(path):
    """Drop the query string and make every path parameter the same token."""
    path = path.split("?", 1)[0]
    path = _PARAM_RE.sub("*", path)
    path = path.rstrip(".,;:")
    if len(path) > 1:
        path = path.rstrip("/")
    return path


def registered_routes():
    routes = set()
    for name in ROUTE_SOURCES:
        text = (NODE_DIR / name).read_text(encoding="utf-8")
        prefixes = {m.group("prefix") for m in _PREFIX_RE.finditer(text)}
        assert len(prefixes) <= 1, f"{name}: more than one url_prefix"
        prefix = prefixes.pop() if prefixes else ""
        for match in _ROUTE_RE.finditer(text):
            methods_match = _METHODS_RE.search(match.group("rest"))
            if methods_match:
                methods = re.findall(r"[A-Z]+", methods_match.group("list"))
            else:
                methods = ["GET"]
            for method in methods:
                routes.add((method, normalize(prefix + match.group("path"))))
    return routes


def documented_endpoints():
    found = []
    for doc in sorted(DOCS_DIR.glob("*.md")):
        for number, line in enumerate(
                doc.read_text(encoding="utf-8").splitlines(), start=1):
            for method, path in _DOC_ENDPOINT_RE.findall(line):
                found.append((doc.name, number, method, normalize(path)))
    return found


ROUTES = registered_routes()
DOCUMENTED = documented_endpoints()


def test_route_parser_finds_the_known_routes():
    for route in (
        ("POST", "/attest/challenge"),
        ("POST", "/attest/submit"),
        ("GET", "/api/miners"),
        ("GET", "/epoch"),
        ("GET", "/governance/proposal/*"),
        ("POST", "/governance/vote"),
        ("GET", "/rewards/epoch/*"),
        ("GET", "/catalog/listings"),
        ("POST", "/catalog/orders/*/deliver"),
        ("GET", "/api/v1/miners"),
    ):
        assert route in ROUTES


def test_docs_name_endpoints():
    documented = {(method, path) for _, _, method, path in DOCUMENTED}
    assert len(documented) >= 20
    for route in (("POST", "/attest/submit"), ("GET", "/api/miners")):
        assert route in documented


def test_normalize_treats_all_parameter_styles_alike():
    assert normalize("/governance/proposal/<int:proposal_id>") == \
        normalize("/governance/proposal/<id>") == \
        normalize("/governance/proposal/{id}") == "/governance/proposal/*"
    assert normalize("/wallet/balance?miner_id=NAME") == "/wallet/balance"


@pytest.mark.parametrize(
    "doc,line,method,path", DOCUMENTED,
    ids=[f"{d}:{n}:{m} {p}" for d, n, m, p in DOCUMENTED])
def test_documented_endpoint_is_a_registered_route(doc, line, method, path):
    assert (method, path) in ROUTES, (
        f"docs/protocol/{doc} line {line} names {method} {path}, "
        f"which is not a route in {', '.join(ROUTE_SOURCES)}")
