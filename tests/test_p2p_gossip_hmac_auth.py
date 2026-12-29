#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""P2P transport auth: signed requests replace the raw X-P2P-Key header.

The shared RC_P2P_SECRET used to travel in the clear on every gossip POST
(X-P2P-Key) over plain http between nodes. Requests are now authenticated by
an HMAC over method, path, body hash, timestamp, nonce and target host. The
legacy header stays accepted behind RC_P2P_ACCEPT_LEGACY_KEY during rollout.
All keys here are dummy test values.
"""
import json
import logging
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from flask import Flask

os.environ.setdefault("RC_P2P_SECRET", "unit-test-secret-0123456789abcdef")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "node"))

import rustchain_p2p_gossip as gossip  # noqa: E402

SECRET = gossip.P2P_SECRET
WRONG = "not-the-fleet-secret-0000000000000000"


@pytest.fixture(autouse=True)
def _clean_flags(monkeypatch):
    for name in ("RC_P2P_ACCEPT_LEGACY_KEY", "RC_P2P_SEND_LEGACY_KEY", "RC_P2P_ACCEPT_HOSTS",
                 "RC_P2P_SELF_URLS"):
        monkeypatch.delenv(name, raising=False)


class _FakeNode:
    def __init__(self, db_path, result=None):
        self.node_id = "node-a"
        self.db_path = db_path
        self.running = True
        self.peers = {"node-b": "http://node-b.example:8099"}
        self.handled = []
        self._result = result or {"status": "ok"}
        self.gossip = SimpleNamespace(
            attestation_crdt=SimpleNamespace(data={}),
            epoch_crdt=SimpleNamespace(items=set()),
        )

    def handle_gossip(self, data):
        self.handled.append(data)
        return self._result

    def get_full_state(self):
        return {"node_id": self.node_id}

    def get_attestation_state(self):
        return {"node_id": self.node_id, "attestations": {}}


def _client(tmp_path, result=None):
    app = Flask(__name__)
    app.config["TESTING"] = True
    node = _FakeNode(str(tmp_path / "p2p.db"), result)
    gossip.register_p2p_endpoints(app, node)
    return app.test_client(), node


def _body(payload=None):
    return json.dumps(payload or {"msg_type": "ping", "payload": {}}).encode()


def _signed(method, path, body=b"", secret=SECRET, host="localhost"):
    """Signature-only headers (what an upgraded sender sends once
    RC_P2P_SEND_LEGACY_KEY is narrowed/off), so receiver tests exercise the
    HMAC path rather than the legacy fallback."""
    headers = gossip.p2p_auth_headers(method, f"http://{host}{path}", body, secret=secret)
    headers.pop("X-P2P-Key", None)
    return headers


def _post(client, body, headers):
    return client.post("/p2p/gossip", data=body, headers=headers,
                       content_type="application/json")


# --- receiver ---------------------------------------------------------------

def test_signed_requests_accepted_on_every_gated_endpoint(tmp_path):
    client, node = _client(tmp_path)
    for path in ("/p2p/state", "/p2p/attestation_state", "/p2p/peers"):
        assert client.get(path, headers=_signed("GET", path)).status_code == 200
    body = _body()
    assert _post(client, body, _signed("POST", "/p2p/gossip", body)).status_code == 200
    assert len(node.handled) == 1


def test_wrong_key_rejected(tmp_path):
    client, node = _client(tmp_path)
    body = _body()
    resp = _post(client, body, _signed("POST", "/p2p/gossip", body, secret=WRONG))
    assert resp.status_code == 401
    assert resp.get_json()["reason"] == "bad_signature"
    assert client.get("/p2p/state", headers=_signed("GET", "/p2p/state", secret=WRONG)).status_code == 401
    assert node.handled == []


def test_tampered_body_rejected(tmp_path):
    client, node = _client(tmp_path)
    headers = _signed("POST", "/p2p/gossip", _body({"msg_type": "ping", "payload": {"a": 1}}))
    resp = _post(client, _body({"msg_type": "ping", "payload": {"a": 2}}), headers)
    assert resp.status_code == 401
    assert node.handled == []


def test_signature_bound_to_path(tmp_path):
    client, _ = _client(tmp_path)
    resp = client.get("/p2p/state", headers=_signed("GET", "/p2p/peers"))
    assert resp.status_code == 401


def test_stale_timestamp_rejected(tmp_path):
    client, node = _client(tmp_path)
    body = _body()
    old = time.time() - gossip.P2P_AUTH_WINDOW_S - 60
    with mock.patch.object(gossip.time, "time", return_value=old):
        headers = _signed("POST", "/p2p/gossip", body)
    resp = _post(client, body, headers)
    assert resp.status_code == 401
    assert resp.get_json()["reason"] == "stale_timestamp"
    assert node.handled == []


def test_replayed_nonce_rejected(tmp_path):
    client, node = _client(tmp_path)
    body = _body()
    headers = _signed("POST", "/p2p/gossip", body)
    assert _post(client, body, headers).status_code == 200
    resp = _post(client, body, headers)
    assert resp.status_code == 401
    assert resp.get_json()["reason"] == "replayed_nonce"
    assert len(node.handled) == 1


def test_replay_blocked_across_workers_sharing_the_db(tmp_path):
    # Two gunicorn workers = two registrations over the same SQLite DB.
    client_a, _ = _client(tmp_path)
    client_b, node_b = _client(tmp_path)
    body = _body()
    headers = _signed("POST", "/p2p/gossip", body)
    assert _post(client_a, body, headers).status_code == 200
    assert _post(client_b, body, headers).status_code == 401
    assert node_b.handled == []


def test_signature_for_another_host_rejected(tmp_path, monkeypatch):
    client, _ = _client(tmp_path)
    body = _body()
    headers = _signed("POST", "/p2p/gossip", body, host="50.28.86.153")
    assert _post(client, body, headers).status_code == 401
    # ...unless the operator says this node is also reached under that name.
    monkeypatch.setenv("RC_P2P_ACCEPT_HOSTS", "50.28.86.153")
    headers = _signed("POST", "/p2p/gossip", body, host="50.28.86.153")
    assert _post(client, body, headers).status_code == 200


def test_host_port_ignored_for_proxy_compat(tmp_path):
    # nginx's $host drops the port; a sender calling :8099 must still verify.
    client, _ = _client(tmp_path)
    headers = _signed("GET", "/p2p/peers", host="localhost:8099")
    assert client.get("/p2p/peers", headers=headers).status_code == 200


def test_missing_auth_rejected(tmp_path):
    client, node = _client(tmp_path)
    assert _post(client, _body(), {}).status_code == 401
    assert client.get("/p2p/state").status_code == 401
    assert node.handled == []


# --- legacy X-P2P-Key compatibility window ----------------------------------

def test_legacy_key_accepted_by_default_and_warns_once_per_ip(tmp_path, caplog):
    client, node = _client(tmp_path)
    with caplog.at_level(logging.WARNING, logger=gossip.logger.name):
        for _ in range(3):
            resp = _post(client, _body(), {"X-P2P-Key": SECRET})
            assert resp.status_code == 200
    warnings = [r.getMessage() for r in caplog.records if "DEPRECATED" in r.getMessage()]
    assert len(warnings) == 1
    assert "127.0.0.1" in warnings[0]
    assert SECRET not in warnings[0]
    assert len(node.handled) == 3


def test_legacy_key_accepted_when_flag_on(tmp_path, monkeypatch):
    monkeypatch.setenv("RC_P2P_ACCEPT_LEGACY_KEY", "1")
    client, _ = _client(tmp_path)
    assert client.get("/p2p/state", headers={"X-P2P-Key": SECRET}).status_code == 200


def test_legacy_key_rejected_when_flag_off(tmp_path, monkeypatch):
    monkeypatch.setenv("RC_P2P_ACCEPT_LEGACY_KEY", "0")
    client, node = _client(tmp_path)
    assert _post(client, _body(), {"X-P2P-Key": SECRET}).status_code == 401
    assert client.get("/p2p/state", headers={"X-P2P-Key": SECRET}).status_code == 401
    assert node.handled == []
    # Signed requests are unaffected.
    assert client.get("/p2p/state", headers=_signed("GET", "/p2p/state")).status_code == 200


def test_wrong_legacy_key_rejected(tmp_path):
    client, _ = _client(tmp_path)
    assert client.get("/p2p/state", headers={"X-P2P-Key": WRONG}).status_code == 401


# --- sender -----------------------------------------------------------------

def _capture_posts():
    captured = []

    def fake_post(url, data=None, json=None, headers=None, **kwargs):
        captured.append({"url": url, "data": data, "json": json, "headers": headers or {}})
        return SimpleNamespace(status_code=200, json=lambda: {})

    return captured, fake_post


def _layer(tmp_path):
    return gossip.GossipLayer("node-a", {"node-b": "http://node-b.example:8099"},
                              str(tmp_path / "sender.db"))


def test_sender_never_emits_raw_secret_when_legacy_send_off(tmp_path, monkeypatch):
    monkeypatch.setenv("RC_P2P_SEND_LEGACY_KEY", "0")
    layer = _layer(tmp_path)
    captured, fake_post = _capture_posts()
    with mock.patch.object(gossip.requests, "post", fake_post):
        layer.broadcast(layer.create_message(gossip.MessageType.PING, {"x": 1}))
        layer.request_full_sync("http://node-b.example:8099")
    assert len(captured) == 2
    for call in captured:
        assert "X-P2P-Key" not in call["headers"]
        assert all(SECRET not in str(v) for v in call["headers"].values())
        assert SECRET.encode() not in call["data"]
        assert call["json"] is None  # signed bytes are the bytes sent
        # The receiver-side check accepts exactly what was sent.
        ok, reason = gossip.verify_p2p_request_auth(
            "POST", "/p2p/gossip", call["data"], "node-b.example:8099",
            call["headers"], gossip.P2PNonceStore(None))
        assert (ok, reason) == (True, "ok")


def test_sender_adds_legacy_key_only_when_flag_on(tmp_path, monkeypatch):
    monkeypatch.setenv("RC_P2P_SEND_LEGACY_KEY", "1")
    layer = _layer(tmp_path)
    captured, fake_post = _capture_posts()
    with mock.patch.object(gossip.requests, "post", fake_post):
        layer.broadcast(layer.create_message(gossip.MessageType.PING, {"x": 1}))
    assert captured[0]["headers"]["X-P2P-Key"] == SECRET
    assert "X-P2P-Sig" in captured[0]["headers"]


def test_sender_sends_legacy_key_by_default_for_old_receivers(tmp_path):
    # Rollout step 1: an upgraded sender must still reach peers that only
    # check X-P2P-Key, or it goes dark toward every un-upgraded peer.
    layer = _layer(tmp_path)
    captured, fake_post = _capture_posts()
    with mock.patch.object(gossip.requests, "post", fake_post):
        layer.broadcast(layer.create_message(gossip.MessageType.PING, {"x": 1}))
        layer.request_full_sync("http://node-b.example:8099")
    assert len(captured) == 2
    for call in captured:
        assert call["headers"]["X-P2P-Key"] == SECRET
        assert "X-P2P-Sig" in call["headers"]


def test_old_receiver_accepts_default_sender(tmp_path):
    # Model of the pre-upgrade receiver gate: raw X-P2P-Key equality only.
    import hmac as _hmac
    layer = _layer(tmp_path)
    captured, fake_post = _capture_posts()
    with mock.patch.object(gossip.requests, "post", fake_post):
        layer.broadcast(layer.create_message(gossip.MessageType.PING, {}))
    provided = captured[0]["headers"].get("X-P2P-Key", "")
    assert provided and _hmac.compare_digest(provided, SECRET)


@pytest.mark.parametrize("flag,host,expected", [
    ("node-b.example", "node-b.example", True),
    ("10.0.0.9, NODE-B.example", "node-b.example", True),
    ("10.0.0.9", "node-b.example", False),
    ("off", "node-b.example", False),
    ("true", "anything", True),
])
def test_legacy_send_can_be_scoped_to_listed_peers(monkeypatch, flag, host, expected):
    monkeypatch.setenv("RC_P2P_SEND_LEGACY_KEY", flag)
    assert gossip.p2p_send_legacy_key(host) is expected
    headers = gossip.p2p_auth_headers("POST", f"http://{host}:8099/p2p/gossip", b"{}")
    assert ("X-P2P-Key" in headers) is expected
    assert "X-P2P-Sig" in headers


def test_end_to_end_sender_to_receiver(tmp_path):
    client, node = _client(tmp_path)
    layer = _layer(tmp_path)
    captured, fake_post = _capture_posts()
    with mock.patch.object(gossip.requests, "post", fake_post):
        layer._send_to_peer("http://localhost", layer.create_message(gossip.MessageType.PING, {}))
    call = captured[0]
    resp = _post(client, call["data"], call["headers"])
    assert resp.status_code == 200
    assert node.handled[0]["msg_type"] == gossip.MessageType.PING.value


# --- bad message signature is an auth failure, not 200 -----------------------

@pytest.mark.parametrize("result", [
    {"status": "invalid_signature"},
    {"status": "error", "error": "invalid_signature"},
    {"status": "error", "error": "missing_signature"},
])
def test_invalid_message_signature_returns_401(tmp_path, result):
    client, _ = _client(tmp_path, result=result)
    body = _body()
    resp = _post(client, body, _signed("POST", "/p2p/gossip", body))
    assert resp.status_code == 401
    assert resp.get_json() == result


def test_forged_gossip_message_through_real_layer_returns_401(tmp_path):
    layer = _layer(tmp_path)
    app = Flask(__name__)
    node = _FakeNode(str(tmp_path / "p2p.db"))
    node.handle_gossip = lambda data: layer.handle_message(gossip.GossipMessage.from_dict(data))
    gossip.register_p2p_endpoints(app, node)
    client = app.test_client()

    msg = layer.create_message(gossip.MessageType.PING, {"x": 1}).to_dict()
    msg["signature"] = "00" * 32
    body = json.dumps(msg).encode()
    resp = _post(client, body, _signed("POST", "/p2p/gossip", body))
    assert resp.status_code == 401
    assert resp.get_json()["status"] == "invalid_signature"


# --- review r2 ---------------------------------------------------------------

def test_forged_host_header_cannot_replay_to_another_node_when_self_urls_set(tmp_path, monkeypatch):
    # A request captured on its way to node1 is replayed to node2 with
    # "Host: <node1>". node2 has its own nonce table, so only the host
    # binding can stop it, and the Host header is chosen by the attacker.
    monkeypatch.setenv("RC_P2P_SELF_URLS", "https://50.28.86.153,http://50.28.86.153:8099")
    node2, handled = _client(tmp_path)
    body = _body()
    headers = _signed("POST", "/p2p/gossip", body, host="50.28.86.131")
    resp = node2.post("/p2p/gossip", data=body, headers=headers,
                      content_type="application/json", base_url="http://50.28.86.131:8099")
    assert resp.status_code == 401
    assert resp.get_json()["reason"] == "bad_signature"
    assert handled.handled == []
    # A request really addressed to node2 still verifies, whatever Host says.
    headers = _signed("POST", "/p2p/gossip", body, host="50.28.86.153")
    resp = node2.post("/p2p/gossip", data=body, headers=headers,
                      content_type="application/json", base_url="http://127.0.0.1:8099")
    assert resp.status_code == 200


def test_without_self_urls_host_header_is_trusted(tmp_path):
    # Documents the zero-config fallback (and why RC_P2P_SELF_URLS matters).
    node2, _ = _client(tmp_path)
    body = _body()
    headers = _signed("POST", "/p2p/gossip", body, host="50.28.86.131")
    resp = node2.post("/p2p/gossip", data=body, headers=headers,
                      content_type="application/json", base_url="http://50.28.86.131:8099")
    assert resp.status_code == 200


@pytest.mark.parametrize("header, value", [
    ("X-P2P-Sig", "\u00e9" * 64),
    ("X-P2P-Sig", "zz" * 32),
    ("X-P2P-Sig", "ab" * 31),
    ("X-P2P-Key", "\u00e9-not-the-secret"),
])
def test_malformed_auth_headers_get_401_not_500(tmp_path, header, value):
    client, node = _client(tmp_path)
    body = _body()
    headers = _signed("POST", "/p2p/gossip", body)
    if header == "X-P2P-Key":
        headers = {}
    headers[header] = value
    resp = _post(client, body, headers)
    assert resp.status_code == 401
    assert node.handled == []


def test_nonce_store_fails_closed_when_shared_db_errors(tmp_path):
    store = gossip.P2PNonceStore(str(tmp_path / "p2p.db"))
    assert store._db_ok
    store.db_path = str(tmp_path / "missing-dir" / "p2p.db")  # connect() now fails
    body = _body()
    headers = _signed("POST", "/p2p/gossip", body)
    ok, reason = gossip.verify_p2p_request_auth(
        "POST", "/p2p/gossip", body, "localhost", headers, store)
    assert (ok, reason) == (False, "nonce_store_unavailable")
    # ...and it did not quietly record the nonce in per-process memory.
    assert not store._mem.contains(headers["X-P2P-Nonce"])


def test_nonce_store_fails_closed_when_shared_db_unusable_at_startup(tmp_path):
    # The DB is configured but cannot be opened when the worker starts.
    # Falling back to per-process memory would let each gunicorn worker
    # accept the same signed request once, so the request must be refused.
    db = tmp_path / "not-yet" / "p2p.db"
    store = gossip.P2PNonceStore(str(db))
    body = _body()
    headers = _signed("POST", "/p2p/gossip", body)
    ok, reason = gossip.verify_p2p_request_auth(
        "POST", "/p2p/gossip", body, "localhost", headers, store)
    assert (ok, reason) == (False, "nonce_store_unavailable")
    assert not store._mem.contains(headers["X-P2P-Nonce"])


def test_nonce_store_recovers_when_shared_db_comes_back(tmp_path):
    # Two workers start while the DB is unusable, then it becomes reachable:
    # both must switch to the shared table, so a replay is still caught
    # across workers.
    db = tmp_path / "late" / "p2p.db"
    worker_a = gossip.P2PNonceStore(str(db))
    worker_b = gossip.P2PNonceStore(str(db))
    db.parent.mkdir()
    body = _body()
    headers = _signed("POST", "/p2p/gossip", body)
    assert gossip.verify_p2p_request_auth(
        "POST", "/p2p/gossip", body, "localhost", headers, worker_a) == (True, "ok")
    assert gossip.verify_p2p_request_auth(
        "POST", "/p2p/gossip", body, "localhost", headers, worker_b) == (
        False, "replayed_nonce")


def test_nonce_store_without_db_uses_memory(tmp_path):
    # No DB configured (single process / tests): memory is the only store.
    store = gossip.P2PNonceStore(None)
    assert store.check_and_add("ab" * 16) is True
    assert store.check_and_add("ab" * 16) is False


def test_nonce_store_empty_db_path_fails_closed(tmp_path):
    # An empty configured path is a broken DB setting, not "use memory".
    store = gossip.P2PNonceStore("")
    body = _body()
    headers = _signed("POST", "/p2p/gossip", body)
    ok, reason = gossip.verify_p2p_request_auth(
        "POST", "/p2p/gossip", body, "localhost", headers, store)
    assert (ok, reason) == (False, "nonce_store_unavailable")
    assert not store._mem.contains(headers["X-P2P-Nonce"])
