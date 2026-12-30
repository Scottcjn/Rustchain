"""Tests for tools/beacon_atlas_client.py (bounty #2127).

Unit tests use httpx.MockTransport. The contract tests at the bottom drive the
real ``/beacon/join`` and ``/beacon/atlas`` handlers from ``node/beacon_api.py``
through the client, so a client/server mismatch fails here. No network traffic.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys

import httpx
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tools.beacon_atlas_client import (  # noqa: E402
    INVALID_PUBKEY_HEX_ERROR,
    AtlasClientError,
    _UrllibClient,
    atlas_list,
    join,
    validate_pubkey_hex,
)

VALID_PUBKEY = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
OTHER_PUBKEY = "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"


def _rows(n: int):
    """n agent rows shaped like the live GET /beacon/atlas list."""
    return [
        {"agent_id": f"bcn_{i:03d}", "name": f"agent-{i}", "relay": False, "status": "active"}
        for i in range(n)
    ]


def _mock_client(responses, calls):
    """httpx.Client with a MockTransport that records every request."""

    def handler(request: httpx.Request):
        calls.append(request)
        resp = responses.pop(0) if isinstance(responses, list) else responses
        if callable(resp):
            status, payload = resp(request)
        else:
            status, payload = resp
        return httpx.Response(
            status,
            content=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )

    return httpx.Client(transport=httpx.MockTransport(handler))


# ---------------------------------------------------------------------------
# validate_pubkey_hex
# ---------------------------------------------------------------------------
def test_validate_pubkey_hex_accepts_32_byte_keys():
    assert validate_pubkey_hex(VALID_PUBKEY) == VALID_PUBKEY
    assert validate_pubkey_hex("0x" + VALID_PUBKEY) == VALID_PUBKEY
    assert validate_pubkey_hex("A" * 64) == "a" * 64


@pytest.mark.parametrize(
    "bad",
    [
        "a" * 40,  # 20 bytes: the server answers "must be 32 bytes"
        "a" * 63,
        "a" * 65,
        "zz" * 32,
        "0x" + "a" * 63,
        "",
        None,
        123,
        "g" * 64,
    ],
)
def test_validate_pubkey_hex_rejects_invalid(bad):
    assert validate_pubkey_hex(bad) is None


# ---------------------------------------------------------------------------
# atlas_list
# ---------------------------------------------------------------------------
def test_atlas_list_returns_rows():
    calls = []
    client = _mock_client([(200, _rows(51))], calls)
    rows = atlas_list("https://rustchain.org", client=client)
    assert len(rows) == 51
    assert rows[0]["agent_id"] == "bcn_000"
    assert len(calls) == 1
    assert calls[0].method == "GET"
    assert calls[0].url.path == "/beacon/atlas"


def test_atlas_list_accepts_object_with_agents_list():
    """node/beacon_api.py answers {"agents": [...], "total": n, "timestamp": t}."""
    client = _mock_client([(200, {"agents": _rows(3), "total": 3, "timestamp": 1})], [])
    rows = atlas_list("https://rustchain.org", client=client)
    assert [row["agent_id"] for row in rows] == ["bcn_000", "bcn_001", "bcn_002"]


def test_atlas_list_raises_on_non_list_payload():
    client = _mock_client([(200, {"agent_id": "bcn_000"})], [])
    with pytest.raises(AtlasClientError):
        atlas_list("https://rustchain.org", client=client)


def test_atlas_list_raises_on_http_error():
    client = _mock_client([(404, {"error": "not found"})], [])
    with pytest.raises(AtlasClientError) as excinfo:
        atlas_list("https://rustchain.org", client=client)
    assert excinfo.value.status_code == 404


# ---------------------------------------------------------------------------
# join
# ---------------------------------------------------------------------------
def test_join_rejects_invalid_pubkey_client_side():
    calls = []
    client = _mock_client([(200, {"ok": True})], calls)
    result = join("https://rustchain.org", agent_id="bcn_test", pubkey_hex="not-a-key", client=client)
    assert result == INVALID_PUBKEY_HEX_ERROR
    assert result["status"] == 400
    assert len(calls) == 0


def test_join_sends_only_the_fields_the_server_reads():
    def responder(request: httpx.Request):
        assert request.method == "POST"
        assert request.url.path == "/beacon/join"
        assert json.loads(request.content) == {
            "agent_id": "relay-one",
            "pubkey_hex": "a" * 64,
            "name": "Relay One",
        }
        return 200, {"ok": True, "agent_id": "relay-one", "status": "active"}

    calls = []
    client = _mock_client([responder], calls)
    result = join(
        "https://rustchain.org",
        agent_id="relay-one",
        pubkey_hex="A" * 64,
        name="Relay One",
        client=client,
    )
    assert result["ok"] is True
    assert result["status"] == 200
    assert result["pubkey_hex"] == "a" * 64
    assert "error" not in result
    assert len(calls) == 1


def test_join_minimal_payload_has_no_optional_keys():
    def responder(request: httpx.Request):
        assert json.loads(request.content) == {"agent_id": "relay-two", "pubkey_hex": VALID_PUBKEY}
        return 200, {"ok": True}

    client = _mock_client([responder], [])
    assert join("https://rustchain.org", agent_id="relay-two", pubkey_hex=VALID_PUBKEY, client=client)["ok"]


@pytest.mark.parametrize("status", [403, 409, 422])
def test_join_reports_a_refusal_and_does_not_retry(status):
    """A refusal is reported as-is: one POST, no PUT or any second request."""
    calls = []
    client = _mock_client(
        [(status, {"error": "Cannot change pubkey_hex for existing agent"}), (200, {"ok": True})],
        calls,
    )
    result = join("https://rustchain.org", agent_id="relay-one", pubkey_hex=VALID_PUBKEY, client=client)
    assert result["ok"] is False
    assert result["status"] == status
    assert result["error"] == "Cannot change pubkey_hex for existing agent"
    assert [c.method for c in calls] == ["POST"]


def test_join_has_no_upsert_parameter():
    with pytest.raises(TypeError):
        join("https://rustchain.org", agent_id="a", pubkey_hex=VALID_PUBKEY, upsert=True)


def test_urllib_fallback_encodes_the_body(monkeypatch):
    """The fallback's ``json`` argument used to shadow the json module."""
    import urllib.request

    seen = {}

    class _Resp:
        status = 200

        def read(self):
            return b'{"ok": true}'

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(req, timeout=None):
        seen["data"] = req.data
        seen["method"] = req.get_method()
        return _Resp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    resp = _UrllibClient().request("POST", "https://rustchain.org/beacon/join", json={"agent_id": "x"})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert json.loads(seen["data"]) == {"agent_id": "x"}
    assert seen["method"] == "POST"


# ---------------------------------------------------------------------------
# Contract: the client against the real handlers in node/beacon_api.py
# ---------------------------------------------------------------------------
@pytest.fixture()
def beacon_app_client(tmp_path):
    """httpx.Client whose transport calls the real Beacon blueprint in-process."""
    flask = pytest.importorskip("flask")
    from node import beacon_api as beacon_module

    db_path = str(tmp_path / "beacon_atlas.db")
    app = flask.Flask("beacon_contract")
    app.config["TESTING"] = True
    app.config["DB_PATH"] = db_path
    app.register_blueprint(beacon_module.beacon_api)

    @app.before_request
    def _open_db():
        flask.g.db = sqlite3.connect(db_path)
        flask.g.db.row_factory = sqlite3.Row

    @app.teardown_request
    def _close_db(_exc):
        db = getattr(flask.g, "db", None)
        if db is not None:
            db.close()

    beacon_module.init_beacon_tables(db_path)
    test_client = app.test_client()

    def handler(request: httpx.Request):
        resp = test_client.open(
            request.url.path,
            method=request.method,
            data=request.content,
            headers={"Content-Type": request.headers.get("Content-Type", "application/json")},
        )
        return httpx.Response(resp.status_code, content=resp.get_data())

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_contract_new_agent_registers_and_is_listed(beacon_app_client):
    result = join(
        "https://rustchain.org",
        agent_id="contract-relay-1",
        pubkey_hex=VALID_PUBKEY,
        name="Contract Relay",
        client=beacon_app_client,
    )
    assert result["ok"] is True, result
    assert result["status"] == 200
    assert result["body"]["agent_id"] == "contract-relay-1"
    assert result["body"]["status"] == "active"

    rows = atlas_list("https://rustchain.org", client=beacon_app_client)
    assert "contract-relay-1" in [row["agent_id"] for row in rows]


def test_contract_same_id_with_another_key_is_refused(beacon_app_client):
    first = join("https://rustchain.org", agent_id="contract-relay-2", pubkey_hex=VALID_PUBKEY, client=beacon_app_client)
    assert first["ok"] is True, first
    second = join("https://rustchain.org", agent_id="contract-relay-2", pubkey_hex=OTHER_PUBKEY, client=beacon_app_client)
    assert second["ok"] is False
    assert second["status"] == 403
    assert "immutable" in second["error"]


def test_contract_server_rejects_the_40_hex_key_the_client_now_refuses(beacon_app_client):
    """Why the client moved from 40 to 64 hex characters: the server wants 32 bytes."""
    resp = beacon_app_client.request(
        "POST",
        "https://rustchain.org/beacon/join",
        json={"agent_id": "contract-relay-3", "pubkey_hex": "a" * 40},
    )
    assert resp.status_code == 400
    assert "32 bytes" in resp.json()["error"]
    assert validate_pubkey_hex("a" * 40) is None
