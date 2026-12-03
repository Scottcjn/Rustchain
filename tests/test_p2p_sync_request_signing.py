# SPDX-License-Identifier: MIT
"""RC-P2P-SYNC-v1 request signing for the legacy block-sync endpoints.

Client (P2PAuthManager.sign_request) and server (create_p2p_auth_middleware)
must agree on one canonical pre-image covering method, target node, path,
sorted query, body hash, timestamp and nonce. Tampering with any of those,
replaying, or running without a configured key must fail.
"""
import importlib.util
import json
import logging
import sqlite3
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from flask import Flask, jsonify, request

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "node" / "rustchain_p2p_sync_secure.py"

spec = importlib.util.spec_from_file_location("p2p_sync_secure_signing_ut", MODULE_PATH)
p2p = importlib.util.module_from_spec(spec)
sys.modules["p2p_sync_secure_signing_ut"] = p2p
spec.loader.exec_module(p2p)

DUMMY_KEY = "unit-test-dummy-key-not-a-secret"
NODE = "http://node-a.example:8099"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for var in ("RC_P2P_KEY", "RC_P2P_SECRET", "RC_P2P_KEY_PREVIOUS", "RC_P2P_SELF_URLS",
                "RUSTCHAIN_DISABLE_P2P_AUTO_START", "RUSTCHAIN_ENABLE_P2P_BLOCK_SYNC"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("RC_P2P_KEY", DUMMY_KEY)
    # The server's own ids; required, Host is never trusted as the target.
    monkeypatch.setenv("RC_P2P_SELF_URLS", "http://node-a.example:8099,https://node-a.example")


def make_server(auth=None):
    auth = auth or p2p.P2PAuthManager()
    require = p2p.create_p2p_auth_middleware(auth)
    app = Flask(__name__)

    @app.route("/p2p/blocks", methods=["GET"])
    @require
    def blocks():
        return jsonify({"ok": True, "args": sorted(request.args.items(multi=True))})

    @app.route("/p2p/ping", methods=["POST"])
    @require
    def ping():
        return jsonify({"ok": True})

    @app.route("/p2p/add_peer", methods=["POST"])
    @require
    def add_peer():
        return jsonify({"ok": True})

    return app.test_client(), auth


def send(client, method, url, headers, body=b"", base_url=None):
    parts = urlsplit(url)
    path = parts.path + (f"?{parts.query}" if parts.query else "")
    return client.open(path, method=method, headers=headers, data=body,
                       base_url=base_url or f"{parts.scheme}://{parts.netloc}")


# --------------------------------------------------------------------------
# happy paths
# --------------------------------------------------------------------------

def test_signed_get_without_query_verifies():
    client, _ = make_server()
    signer = p2p.P2PAuthManager()
    url = f"{NODE}/p2p/blocks"
    resp = send(client, "GET", url, signer.sign_request("GET", url))
    assert resp.status_code == 200, resp.get_json()


def test_signed_get_with_query_verifies_regardless_of_param_order():
    client, _ = make_server()
    signer = p2p.P2PAuthManager()
    url = f"{NODE}/p2p/blocks?start=5&limit=10&note=a%20b"
    headers = signer.sign_request("GET", url)
    # Same params, different order on the wire.
    resp = send(client, "GET", f"{NODE}/p2p/blocks?note=a%20b&limit=10&start=5", headers)
    assert resp.status_code == 200, resp.get_json()


def test_signed_post_with_body_verifies():
    client, _ = make_server()
    signer = p2p.P2PAuthManager()
    url = f"{NODE}/p2p/add_peer"
    body = b'{"peer_url": "https://peer.example"}'
    resp = send(client, "POST", url, signer.sign_request("POST", url, body), body)
    assert resp.status_code == 200, resp.get_json()


def test_https_default_port_target_matches_host_without_port():
    client, _ = make_server()
    signer = p2p.P2PAuthManager()
    url = "https://node-a.example/p2p/blocks"
    resp = send(client, "GET", url, signer.sign_request("GET", url),
                base_url="https://node-a.example:443")
    assert resp.status_code == 200, resp.get_json()


def test_gossip_secret_is_not_a_fallback(monkeypatch):
    # RC_P2P_SECRET crosses the wire in cleartext (gossip X-P2P-Key), so it
    # must never be usable as, or to derive, the block-sync key.
    monkeypatch.delenv("RC_P2P_KEY")
    monkeypatch.setenv("RC_P2P_SECRET", "unit-test-dummy-fleet-secret")
    auth = p2p.P2PAuthManager()
    assert not auth.configured and auth.key_source is None
    with pytest.raises(p2p.P2PAuthNotConfigured):
        auth.sign_request("GET", f"{NODE}/p2p/blocks")


def test_sniffed_gossip_secret_cannot_mint_signatures(monkeypatch):
    # Attacker knows RC_P2P_SECRET (sniffed from gossip) and the public
    # derivation; the server keyed with a distinct RC_P2P_KEY rejects it.
    monkeypatch.setenv("RC_P2P_SECRET", "unit-test-dummy-fleet-secret")
    client, _ = make_server()
    monkeypatch.setenv("RC_P2P_KEY", "unit-test-dummy-fleet-secret")
    monkeypatch.delenv("RC_P2P_SECRET")
    attacker = p2p.P2PAuthManager()
    url = f"{NODE}/p2p/add_peer"
    body = b'{"peer_url": "https://evil.example"}'
    resp = send(client, "POST", url, attacker.sign_request("POST", url, body), body)
    assert resp.status_code == 401


def test_key_equal_to_gossip_secret_refused(monkeypatch, caplog):
    monkeypatch.setenv("RC_P2P_KEY", "unit-test-same-dummy-value")
    monkeypatch.setenv("RC_P2P_SECRET", "unit-test-same-dummy-value")
    with caplog.at_level(logging.WARNING):
        auth = p2p.P2PAuthManager()
    assert not auth.configured
    assert "equals RC_P2P_SECRET" in auth.key_problem
    # The value itself is never logged.
    assert not any("unit-test-same-dummy-value" in r.getMessage() for r in caplog.records)
    monkeypatch.setenv("RUSTCHAIN_ENABLE_P2P_BLOCK_SYNC", "1")
    start, reason = p2p.block_sync_autostart_decision(auth)
    assert start is False and "RC_P2P_SECRET" in reason


def test_previous_key_equal_to_gossip_secret_ignored(monkeypatch):
    old_signer = p2p.P2PAuthManager()  # signs with DUMMY_KEY
    monkeypatch.setenv("RC_P2P_KEY", "unit-test-new-dummy-key")
    monkeypatch.setenv("RC_P2P_KEY_PREVIOUS", DUMMY_KEY)
    monkeypatch.setenv("RC_P2P_SECRET", DUMMY_KEY)
    client, _ = make_server()
    url = f"{NODE}/p2p/blocks"
    assert send(client, "GET", url, old_signer.sign_request("GET", url)).status_code == 401


def test_previous_key_accepted_during_rotation(monkeypatch):
    old_signer = p2p.P2PAuthManager()  # signs with DUMMY_KEY
    monkeypatch.setenv("RC_P2P_KEY", "unit-test-new-dummy-key")
    monkeypatch.setenv("RC_P2P_KEY_PREVIOUS", DUMMY_KEY)
    client, _ = make_server()
    url = f"{NODE}/p2p/blocks"
    assert send(client, "GET", url, old_signer.sign_request("GET", url)).status_code == 200


def test_unauthenticated_responses_do_not_leak_node_fingerprint():
    client, _ = make_server()
    resp = send(client, "GET", f"{NODE}/p2p/blocks", {})
    assert resp.status_code == 401
    assert "X-P2P-Node-Id" not in resp.headers
    assert "X-Peer-Response-Signature" not in resp.headers


def test_authenticated_response_is_signed_and_bound_to_nonce():
    client, auth = make_server()
    url = f"{NODE}/p2p/blocks"
    headers = auth.sign_request("GET", url)
    resp = send(client, "GET", url, headers)
    assert resp.status_code == 200
    node_id = resp.headers["X-P2P-Node-Id"]
    assert node_id == p2p.local_node_fingerprint()
    sig = resp.headers["X-Peer-Response-Signature"]
    body = resp.get_data()
    assert auth.verify_response(headers["X-Peer-Nonce"], 200, node_id, body, sig)
    # Any change to body, status, node id or nonce breaks it.
    assert not auth.verify_response(headers["X-Peer-Nonce"], 200, node_id, body + b" ", sig)
    assert not auth.verify_response(headers["X-Peer-Nonce"], 201, node_id, body, sig)
    assert not auth.verify_response(headers["X-Peer-Nonce"], 200, "other", body, sig)
    assert not auth.verify_response("f" * 32, 200, node_id, body, sig)


# --------------------------------------------------------------------------
# tampering
# --------------------------------------------------------------------------

def _signed(method="GET", url=f"{NODE}/p2p/blocks?start=1", body=b""):
    return p2p.P2PAuthManager().sign_request(method, url, body)


def test_tampered_path_rejected():
    client, _ = make_server()
    headers = _signed("POST", f"{NODE}/p2p/ping")
    assert send(client, "POST", f"{NODE}/p2p/add_peer", headers).status_code == 401


def test_tampered_query_rejected():
    client, _ = make_server()
    headers = _signed()
    assert send(client, "GET", f"{NODE}/p2p/blocks?start=2", headers).status_code == 401


def test_dropped_query_rejected():
    client, _ = make_server()
    headers = _signed()
    assert send(client, "GET", f"{NODE}/p2p/blocks", headers).status_code == 401


def test_tampered_body_rejected():
    client, _ = make_server()
    url = f"{NODE}/p2p/add_peer"
    headers = _signed("POST", url, b'{"peer_url": "https://good.example"}')
    resp = send(client, "POST", url, headers, b'{"peer_url": "https://evil.example"}')
    assert resp.status_code == 401


def test_tampered_method_rejected():
    client, _ = make_server()
    url = f"{NODE}/p2p/ping"
    headers = _signed("GET", url)
    assert send(client, "POST", url, headers).status_code == 401


def test_tampered_timestamp_rejected():
    client, _ = make_server()
    headers = _signed()
    headers["X-Peer-Timestamp"] = str(int(headers["X-Peer-Timestamp"]) - 1)
    assert send(client, "GET", f"{NODE}/p2p/blocks?start=1", headers).status_code == 401


def test_stale_timestamp_rejected(monkeypatch):
    client, _ = make_server()
    real_time = time.time
    monkeypatch.setattr(p2p.time, "time", lambda: real_time() - 3600)
    headers = _signed()
    monkeypatch.setattr(p2p.time, "time", real_time)
    assert send(client, "GET", f"{NODE}/p2p/blocks?start=1", headers).status_code == 401


def test_tampered_nonce_rejected():
    client, _ = make_server()
    headers = _signed()
    headers["X-Peer-Nonce"] = "0" * 32
    assert send(client, "GET", f"{NODE}/p2p/blocks?start=1", headers).status_code == 401


def test_tampered_target_header_rejected(monkeypatch):
    monkeypatch.setenv("RC_P2P_SELF_URLS", "http://node-b.example:8099")
    client, _ = make_server()
    headers = _signed()
    headers["X-Peer-Target"] = "node-b.example:8099"
    # node-b is an allowed target, but the signature is for node-a.
    resp = send(client, "GET", "http://node-b.example:8099/p2p/blocks?start=1", headers)
    assert resp.status_code == 401


def test_signature_for_one_node_replayed_to_another_rejected(monkeypatch):
    monkeypatch.setenv("RC_P2P_SELF_URLS", "http://node-b.example:8099")
    client, _ = make_server()
    headers = _signed()  # signed for node-a
    resp = send(client, "GET", "http://node-b.example:8099/p2p/blocks?start=1", headers)
    assert resp.status_code == 401


def test_cross_node_replay_with_forged_host_rejected_when_self_urls_set(monkeypatch):
    # Node B knows its own ids; an attacker replaying node-a's request with
    # "Host: node-a" can't make B accept it.
    monkeypatch.setenv("RC_P2P_SELF_URLS", "http://node-b.example:8099, https://node-b.example")
    client, _ = make_server()
    headers = _signed()
    resp = send(client, "GET", f"{NODE}/p2p/blocks?start=1", headers)
    assert resp.status_code == 401


def test_without_self_urls_server_fails_closed(monkeypatch):
    # Without RC_P2P_SELF_URLS the only target to check is the client's Host
    # header, which a replayer controls. Refuse instead of trusting it.
    monkeypatch.delenv("RC_P2P_SELF_URLS")
    client, _ = make_server()
    url = f"{NODE}/p2p/add_peer"
    body = b'{"peer_url": "https://peer.example"}'
    resp = send(client, "POST", url, _signed("POST", url, body), body)
    assert resp.status_code == 503
    assert "X-P2P-Node-Id" not in resp.headers


def test_self_urls_accept_any_listed_alias(monkeypatch):
    monkeypatch.setenv("RC_P2P_SELF_URLS", "http://node-b.example:8099,https://node-b.example")
    client, _ = make_server()
    url = "https://node-b.example/p2p/blocks"
    resp = send(client, "GET", url, p2p.P2PAuthManager().sign_request("GET", url),
                base_url="http://127.0.0.1:8099")  # behind a proxy
    assert resp.status_code == 200


def test_wrong_key_rejected(monkeypatch):
    client, _ = make_server()
    monkeypatch.setenv("RC_P2P_KEY", "unit-test-some-other-dummy-key")
    headers = _signed()
    assert send(client, "GET", f"{NODE}/p2p/blocks?start=1", headers).status_code == 401


@pytest.mark.parametrize("missing", ["X-Peer-Signature", "X-Peer-Timestamp",
                                     "X-Peer-Nonce", "X-Peer-Target"])
def test_missing_header_rejected(missing):
    client, _ = make_server()
    headers = _signed()
    del headers[missing]
    resp = send(client, "GET", f"{NODE}/p2p/blocks?start=1", headers)
    assert resp.status_code == 401
    assert resp.get_json() == {"error": "Missing authentication headers"}


def test_non_ascii_signature_rejected_not_crash():
    client, _ = make_server()
    headers = _signed()
    headers["X-Peer-Signature"] = "é" * 64
    assert send(client, "GET", f"{NODE}/p2p/blocks?start=1", headers).status_code == 401


# --------------------------------------------------------------------------
# replay
# --------------------------------------------------------------------------

def test_replay_rejected():
    client, _ = make_server()
    url = f"{NODE}/p2p/blocks?start=1"
    headers = _signed(url=url)
    assert send(client, "GET", url, headers).status_code == 200
    assert send(client, "GET", url, headers).status_code == 401


def test_replay_across_workers_sharing_the_db_rejected(tmp_path):
    # Two gunicorn workers = two managers, same node DB.
    db = str(tmp_path / "node.db")
    worker1, _ = make_server(p2p.P2PAuthManager(db_path=db))
    worker2, _ = make_server(p2p.P2PAuthManager(db_path=db))
    url = f"{NODE}/p2p/add_peer"
    body = b'{"peer_url": "https://peer.example"}'
    headers = _signed("POST", url, body)
    assert send(worker1, "POST", url, headers, body).status_code == 200
    assert send(worker2, "POST", url, headers, body).status_code == 401
    assert send(worker1, "POST", url, headers, body).status_code == 401


def test_invalid_signature_does_not_burn_nonce():
    client, _ = make_server()
    url = f"{NODE}/p2p/blocks?start=1"
    good = _signed(url=url)
    bad = dict(good, **{"X-Peer-Signature": "0" * 64})
    assert send(client, "GET", url, bad).status_code == 401
    assert send(client, "GET", url, good).status_code == 200


# --------------------------------------------------------------------------
# fail closed without a key
# --------------------------------------------------------------------------

def test_missing_key_fails_closed(monkeypatch, caplog):
    monkeypatch.delenv("RC_P2P_KEY")
    with caplog.at_level(logging.WARNING):
        auth = p2p.P2PAuthManager()
    assert not auth.configured
    assert sum("RC_P2P_KEY" in r.getMessage() for r in caplog.records) == 1
    with pytest.raises(p2p.P2PAuthNotConfigured):
        auth.sign_request("GET", f"{NODE}/p2p/blocks")

    # Two unconfigured managers (two gunicorn workers) never agree on a key.
    client, _ = make_server(auth)
    resp = send(client, "GET", f"{NODE}/p2p/blocks", {
        "X-Peer-Signature": "0" * 64, "X-Peer-Timestamp": str(int(time.time())),
        "X-Peer-Nonce": "a" * 32, "X-Peer-Target": "node-a.example:8099"})
    assert resp.status_code == 503


def test_rotate_keys_never_invents_a_key(monkeypatch):
    monkeypatch.delenv("RC_P2P_KEY")
    auth = p2p.P2PAuthManager()
    auth._rotate_keys()
    assert not auth.configured


def test_sync_loop_idle_without_key(monkeypatch, tmp_path):
    monkeypatch.delenv("RC_P2P_KEY")
    sync, calls, _ = _sync_rig(monkeypatch, tmp_path, peers=["http://peer.example:8099"])
    sync.sync_from_peers()
    assert calls == []


# --------------------------------------------------------------------------
# sync loop: self / dead peers / logging / auto-start
# --------------------------------------------------------------------------

class _Resp:
    def __init__(self, status, headers=None, body=None, sign=True):
        self.status_code = status
        self.ok = status < 400
        self.headers = dict(headers or {})
        self._body = body or {"blocks": []}
        self.content = json.dumps(self._body).encode()
        self.sign = sign

    def json(self):
        return json.loads(self.content)


def _sync_rig(monkeypatch, tmp_path, peers, respond=None):
    db = str(tmp_path / "peers.db")
    manager = p2p.SecurePeerManager(db_path=db, local_host="0.0.0.0", local_port=8099)
    sync = p2p.SecureBlockSync(manager, db_path=db)
    with sqlite3.connect(db) as conn:
        for url in peers:
            conn.execute("INSERT INTO peers (peer_url, is_active, is_banned) VALUES (?, 1, 0)", (url,))
    calls = []
    sync.requested_urls = []
    peer_auth = p2p.P2PAuthManager()  # a peer holding the same RC_P2P_KEY

    def fake_get(url, headers=None, timeout=None):
        sync.requested_urls.append(url)
        calls.append(url.split("?", 1)[0])
        resp = respond(url) if respond else _Resp(200)
        if resp.ok and resp.sign:
            node_id = resp.headers.setdefault("X-P2P-Node-Id", "remote-peer-node")
            resp.headers["X-Peer-Response-Signature"] = peer_auth.sign_response(
                headers["X-Peer-Nonce"], resp.status_code, node_id, resp.content)
        return resp

    monkeypatch.setattr(p2p.requests, "get", fake_get)
    return sync, calls, manager


def test_self_peer_from_config_and_loopback_skipped(monkeypatch, tmp_path):
    monkeypatch.setenv("RC_P2P_SELF_URLS", "https://node-a.example,http://node-a.example:8099")
    sync, calls, _ = _sync_rig(monkeypatch, tmp_path, peers=[
        "http://node-a.example:8099", "https://node-a.example", "http://127.0.0.1:8099",
        "http://localhost:8099", "http://peer.example:8099"])
    sync.sync_from_peers()
    assert calls == ["http://peer.example:8099/p2p/blocks"]


def test_self_peer_detected_by_node_fingerprint(monkeypatch, tmp_path):
    monkeypatch.delenv("RC_P2P_SELF_URLS")

    def respond(url):
        if "node-a" in url:
            return _Resp(200, {"X-P2P-Node-Id": p2p.local_node_fingerprint()})
        return _Resp(200)

    sync, calls, _ = _sync_rig(monkeypatch, tmp_path,
                               peers=["http://node-a.example:8099", "http://peer.example:8099"],
                               respond=respond)
    sync.sync_from_peers()
    assert "http://node-a.example:8099" in sync._self_peers
    calls.clear()
    sync._peer_failures.clear()
    sync.sync_from_peers()
    assert calls == ["http://peer.example:8099/p2p/blocks"]

    # The self mark expires rather than lasting until restart.
    sync._self_peers["http://node-a.example:8099"] = time.time() - 1
    calls.clear()
    sync.sync_from_peers()
    assert "http://node-a.example:8099/p2p/blocks" in calls


@pytest.mark.parametrize("resp", [
    _Resp(401, {"X-P2P-Node-Id": p2p.local_node_fingerprint()}),
    _Resp(200, {"X-P2P-Node-Id": p2p.local_node_fingerprint()}, sign=False),
])
def test_forged_self_id_does_not_silence_a_peer(monkeypatch, tmp_path, resp):
    # An on-path attacker echoing our fingerprint (on an error, or on an
    # unsigned 200) must not get the peer marked as "this node".
    monkeypatch.delenv("RC_P2P_SELF_URLS")
    peer = "http://peer.example:8099"
    sync, _, _ = _sync_rig(monkeypatch, tmp_path, peers=[peer], respond=lambda u: resp)
    sync.sync_from_peers()
    assert peer not in sync._self_peers
    assert peer in sync._peer_failures  # treated as a failure, retried later


def test_unsigned_response_blocks_are_not_processed(monkeypatch, tmp_path):
    peer = "http://peer.example:8099"
    block = {"block_index": 7, "hash": "x"}
    sync, _, manager = _sync_rig(
        monkeypatch, tmp_path, peers=[peer],
        respond=lambda u: _Resp(200, body={"blocks": [block]}, sign=False))
    seen = []
    monkeypatch.setattr(p2p.BlockValidator, "validate_block",
                        lambda self, b: seen.append(b) or (True, None))
    sync.sync_from_peers()
    assert seen == []
    assert peer not in manager.sybil_protection.peer_reputation


def test_sync_requests_from_last_seen_height(monkeypatch, tmp_path):
    peer = "http://peer.example:8099"
    blocks = [{"block_index": i} for i in (10, 11, 12)]
    sync, _, _ = _sync_rig(monkeypatch, tmp_path, peers=[peer],
                           respond=lambda u: _Resp(200, body={"blocks": blocks}))
    monkeypatch.setattr(p2p.BlockValidator, "validate_block", lambda self, b: (True, None))
    sync.sync_from_peers()
    sync.sync_from_peers()
    assert sync.requested_urls == [f"{peer}/p2p/blocks?start=0&limit=100",
                                   f"{peer}/p2p/blocks?start=13&limit=100"]


def test_stub_apply_does_not_claim_blocks_were_applied(caplog, tmp_path):
    manager = p2p.SecurePeerManager(db_path=str(tmp_path / "p.db"), local_host="0.0.0.0")
    sync = p2p.SecureBlockSync(manager, db_path=str(tmp_path / "p.db"))
    with caplog.at_level(logging.INFO):
        sync._apply_block({"block_index": 5})
    assert not any("Applied" in r.getMessage() for r in caplog.records)


def test_start_honours_opt_in_even_if_caller_does_not(monkeypatch, tmp_path):
    # A drifted main file may call block_sync.start() whenever DISABLE != 1.
    manager = p2p.SecurePeerManager(db_path=str(tmp_path / "p.db"), local_host="0.0.0.0")
    sync = p2p.SecureBlockSync(manager, db_path=str(tmp_path / "p.db"))
    monkeypatch.setattr(sync, "sync_from_peers", lambda: None)
    sync.start()
    assert not sync.running
    monkeypatch.setenv("RUSTCHAIN_ENABLE_P2P_BLOCK_SYNC", "1")
    sync.start()
    try:
        assert sync.running
    finally:
        sync.stop()


def test_dead_peer_backs_off_and_banned_peer_skipped(monkeypatch, tmp_path):
    dead, banned, good = ("http://dead.example:8099", "http://banned.example:8099",
                          "http://peer.example:8099")

    def respond(url):
        if url.startswith(dead):
            raise p2p.requests.ConnectionError("down")
        return _Resp(200)

    sync, calls, manager = _sync_rig(monkeypatch, tmp_path, peers=[dead, banned, good],
                                     respond=respond)
    manager.sybil_protection.banned_peers.add(banned)
    sync.sync_from_peers()
    assert calls == [f"{dead}/p2p/blocks", f"{good}/p2p/blocks"]
    calls.clear()
    sync.sync_from_peers()  # dead peer is in backoff now
    assert calls == [f"{good}/p2p/blocks"]


def test_non_ok_logged_with_status_and_rate_limited(monkeypatch, tmp_path, caplog):
    peer = "http://peer.example:8099"
    sync, _, _ = _sync_rig(monkeypatch, tmp_path, peers=[peer], respond=lambda u: _Resp(401))
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            sync._peer_failures.clear()
            sync.sync_from_peers()
    warnings = [r.getMessage() for r in caplog.records
                if r.levelno == logging.WARNING and peer in r.getMessage()]
    assert len(warnings) == 1
    assert "HTTP 401" in warnings[0]


def test_add_peer_validates_url(tmp_path):
    manager = p2p.SecurePeerManager(db_path=str(tmp_path / "p.db"), local_host="0.0.0.0")
    assert manager.add_peer("not a url")[0] is False
    assert manager.add_peer("ftp://x.example")[0] is False
    assert manager.add_peer("https://peer.example")[0] is True


@pytest.mark.parametrize("env,expected", [
    ({}, False),
    ({"RUSTCHAIN_ENABLE_P2P_BLOCK_SYNC": "1"}, True),
    ({"RUSTCHAIN_ENABLE_P2P_BLOCK_SYNC": "1", "RUSTCHAIN_DISABLE_P2P_AUTO_START": "1"}, False),
])
def test_autostart_is_opt_in(monkeypatch, env, expected):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    start, reason = p2p.block_sync_autostart_decision(p2p.P2PAuthManager())
    assert start is expected, reason


def test_autostart_refused_without_key(monkeypatch):
    monkeypatch.delenv("RC_P2P_KEY")
    monkeypatch.setenv("RUSTCHAIN_ENABLE_P2P_BLOCK_SYNC", "1")
    start, _ = p2p.block_sync_autostart_decision(p2p.P2PAuthManager())
    assert start is False
