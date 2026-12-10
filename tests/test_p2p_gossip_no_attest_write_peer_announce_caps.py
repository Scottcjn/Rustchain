#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Gossip must not write miner state, and PEER_ANNOUNCE must be bounded.

Two standing weaknesses in node/rustchain_p2p_gossip.py:

1. A gossiped ATTESTATION upserted ``miner_attest_recent``. Gossip is
   authenticated by one fleet-wide shared secret, so any holder could create
   or refresh a miner's attestation row without passing /attest/submit
   (fingerprint, miner signature, hardware binding). The handler now observes
   the message in memory only.

2. PEER_ANNOUNCE added or overwrote peer-table entries without limit, so a
   secret holder could re-point an existing peer (including a configured
   one) at their own URL, or grow the table without bound. The table also
   feeds epoch-vote quorum.
"""
import os
import re
import sqlite3
import sys
import time

import pytest

os.environ.setdefault("RC_P2P_SECRET", "a" * 64)

NODE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "node")
if NODE_DIR not in sys.path:
    sys.path.insert(0, NODE_DIR)

import rustchain_p2p_gossip as gossip  # noqa: E402

GOSSIP_SRC = os.path.join(NODE_DIR, "rustchain_p2p_gossip.py")


def _make_db(tmp_path, name="p2p.db"):
    path = str(tmp_path / name)
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE miner_attest_recent ("
            "miner TEXT PRIMARY KEY, ts_ok INTEGER NOT NULL, device_family TEXT, "
            "device_arch TEXT, entropy_score REAL DEFAULT 0.0, "
            "fingerprint_passed INTEGER DEFAULT 0)"
        )
        conn.execute("CREATE TABLE epoch_state (epoch INTEGER, settled INTEGER)")
    return path


def _attest_rows(db_path):
    with sqlite3.connect(db_path) as conn:
        return conn.execute(
            "SELECT miner, ts_ok, device_family, device_arch, entropy_score, "
            "fingerprint_passed FROM miner_attest_recent ORDER BY miner"
        ).fetchall()


class _Layers:
    """A receiving GossipLayer plus a factory for signing senders."""

    def __init__(self, tmp_path, peers=None):
        self.tmp_path = tmp_path
        self.db_path = _make_db(tmp_path)
        self.receiver = gossip.GossipLayer("node1", dict(peers or {}), db_path=self.db_path)
        self.relayed = []
        self.receiver.broadcast = lambda msg, exclude_peer=None: self.relayed.append(msg)
        self._n = 0

    def sender(self, node_id):
        self._n += 1
        layer = gossip.GossipLayer(
            node_id, {}, db_path=_make_db(self.tmp_path, f"sender{self._n}.db")
        )
        layer.broadcast = lambda *a, **k: None
        return layer

    def announce(self, node_id, url, sender_id=None, extra=None, ttl=gossip.GOSSIP_TTL):
        payload = {"node_id": node_id, "url": url}
        if extra:
            payload.update(extra)
        msg = self.sender(sender_id or node_id).create_message(
            gossip.MessageType.PEER_ANNOUNCE, payload, ttl=ttl
        )
        return self.receiver.handle_message(msg)


@pytest.fixture
def layers(tmp_path):
    return _Layers(tmp_path)


# ---------------------------------------------------------------------------
# 1. Gossiped ATTESTATION must not touch miner_attest_recent
# ---------------------------------------------------------------------------

def test_gossiped_attestation_does_not_create_miner_attest_row(layers):
    now = int(time.time())
    msg = layers.sender("fake-g4-miner").create_message(
        gossip.MessageType.ATTESTATION,
        {
            "miner": "fake-g4-miner",
            "ts_ok": now,
            "device_family": "PowerPC",
            "device_arch": "G4",
            "entropy_score": 0.99,
            "fingerprint_passed": 1,
        },
    )

    result = layers.receiver.handle_message(msg)

    assert result["status"] == "ok"
    assert result["persisted"] is False
    assert _attest_rows(layers.db_path) == []
    # Still observed in memory for sync bookkeeping.
    assert layers.receiver.attestation_crdt.get("fake-g4-miner")["device_arch"] == "G4"


def test_gossiped_attestation_does_not_refresh_or_rewrite_existing_row(layers):
    """A real row written by /attest/submit must come through untouched:
    no ts_ok refresh (keeps a silent miner "fresh"), no arch change (picks
    the antiquity multiplier), no entropy/fingerprint change."""
    old_ts = int(time.time()) - 80000
    original = ("real-miner", old_ts, "x86_64", "modern", 0.25, 0)
    with sqlite3.connect(layers.db_path) as conn:
        conn.execute("INSERT INTO miner_attest_recent VALUES (?, ?, ?, ?, ?, ?)", original)

    msg = layers.sender("real-miner").create_message(
        gossip.MessageType.ATTESTATION,
        {
            "miner": "real-miner",
            "ts_ok": int(time.time()),
            "device_family": "PowerPC",
            "device_arch": "G4",
            "entropy_score": 0.99,
            "fingerprint_passed": 1,
        },
    )

    assert layers.receiver.handle_message(msg)["status"] == "ok"
    assert _attest_rows(layers.db_path) == [original]


def test_gossip_route_attestation_does_not_write_miner_attest_recent(tmp_path):
    """Same check through the real Flask route, as gunicorn serves it."""
    from flask import Flask

    db_path = _make_db(tmp_path)
    node = gossip.RustChainP2PNode("node1", db_path, {"node2": "https://node2.example"})
    node.gossip.broadcast = lambda *a, **k: None
    app = Flask(__name__)
    gossip.register_p2p_endpoints(app, node)

    sender = gossip.GossipLayer("ghost-miner", {}, db_path=_make_db(tmp_path, "s.db"))
    msg = sender.create_message(
        gossip.MessageType.ATTESTATION,
        {"miner": "ghost-miner", "ts_ok": int(time.time()), "device_arch": "g4"},
    )

    response = app.test_client().post(
        "/p2p/gossip", json=msg.to_dict(), headers={"X-P2P-Key": gossip.P2P_SECRET}
    )

    assert response.status_code == 200
    assert response.get_json()["status"] == "ok"
    assert _attest_rows(db_path) == []


def test_state_sync_does_not_write_miner_attest_recent(layers):
    """STATE merges stay in memory too (guards against the write moving)."""
    now = int(time.time())
    sender = layers.sender("node2")
    state = {"attestations": {"node2": {"ts": now, "value": {"miner": "node2", "device_arch": "g4"}}}}
    msg = sender.create_message(gossip.MessageType.STATE, {"state": state})

    assert layers.receiver.handle_message(msg)["status"] == "ok"
    assert _attest_rows(layers.db_path) == []


def test_gossip_module_has_no_sql_write_to_reward_eligibility_tables():
    """The gossip module may read miner_attest_recent, never write it (nor
    the enrollment / balance tables that decide rewards)."""
    with open(GOSSIP_SRC, "r", encoding="utf-8") as fh:
        src = fh.read()
    tables = r"(miner_attest_recent|epoch_enroll|balances|epoch_rewards|ledger|hardware_bindings)"
    writes = re.findall(
        rf"(INSERT\s+(?:OR\s+\w+\s+)?INTO|UPDATE|DELETE\s+FROM|REPLACE\s+INTO)\s+{tables}\b",
        src,
        flags=re.IGNORECASE,
    )
    assert writes == []
    assert not hasattr(gossip.GossipLayer, "_save_attestation_to_db")


# ---------------------------------------------------------------------------
# 2. PEER_ANNOUNCE: caps, no overwrite, URL validation, static peers
# ---------------------------------------------------------------------------

def test_legitimate_single_peer_announce_is_added_and_relayed(layers):
    result = layers.announce("node-b", "https://node-b.example:8099/")

    assert result == {
        "status": "peer_added",
        "node_id": "node-b",
        "url": "https://node-b.example:8099",
    }
    assert layers.receiver.peers == {"node-b": "https://node-b.example:8099"}
    assert len(layers.relayed) == 1
    assert layers.relayed[0].ttl == gossip.GOSSIP_TTL - 1


def test_plain_http_ip_announce_from_upnp_still_works(layers):
    """UPnP discovery advertises http://<public-ip>:<port>."""
    result = layers.announce("nat-node", "http://203.0.113.7:8099")

    assert result["status"] == "peer_added"
    assert layers.receiver.peers["nat-node"] == "http://203.0.113.7:8099"


def test_repeat_announce_with_same_url_is_idempotent(layers):
    assert layers.announce("node-b", "https://node-b.example:8099")["status"] == "peer_added"

    again = layers.announce("node-b", "https://node-b.example:8099")

    assert again["status"] == "peer_known"
    assert layers.receiver.peers == {"node-b": "https://node-b.example:8099"}


def test_announce_cannot_overwrite_existing_peer_url(layers):
    assert layers.announce("node-b", "https://node-b.example:8099")["status"] == "peer_added"
    relayed_before = len(layers.relayed)

    hijack = layers.announce("node-b", "https://attacker.example")

    assert hijack["status"] == "peer_announce_rejected"
    assert hijack["reason"] == "peer_url_change"
    assert layers.receiver.peers == {"node-b": "https://node-b.example:8099"}
    assert len(layers.relayed) == relayed_before, "a refused announce must not be relayed"


def test_announce_cannot_replace_statically_configured_peer(tmp_path):
    layers = _Layers(tmp_path, peers={"node2": "https://50.28.86.153"})

    hijack = layers.announce("node2", "https://attacker.example")

    assert hijack["status"] == "peer_announce_rejected"
    assert hijack["reason"] == "static_peer"
    assert layers.receiver.peers == {"node2": "https://50.28.86.153"}
    assert layers.relayed == []


def test_static_peer_stays_protected_even_if_dropped_from_live_table(tmp_path):
    """The startup snapshot is the anchor, not the mutable dict."""
    layers = _Layers(tmp_path, peers={"node2": "https://50.28.86.153"})
    layers.receiver.peers.pop("node2")

    hijack = layers.announce("node2", "https://attacker.example")

    assert hijack["status"] == "peer_announce_rejected"
    assert hijack["reason"] == "static_peer"
    assert "node2" not in layers.receiver.peers


def test_announce_must_name_the_sender_itself(layers):
    """One node cannot introduce (or pre-empt the id of) another."""
    result = layers.announce("node-victim", "https://attacker.example", sender_id="node-evil")

    assert result["status"] == "peer_announce_rejected"
    assert result["reason"] == "node_id_sender_mismatch"
    assert layers.receiver.peers == {}
    assert layers.relayed == []


def test_total_peer_cap_is_enforced(layers, monkeypatch):
    monkeypatch.setattr(gossip, "P2P_MAX_PEERS", 3)

    statuses = [
        layers.announce(f"node-{i}", f"https://node-{i}.example")["status"] for i in range(6)
    ]

    assert statuses[:3] == ["peer_added"] * 3
    assert statuses[3:] == ["peer_announce_rejected"] * 3
    assert sorted(layers.receiver.peers) == ["node-0", "node-1", "node-2"]
    assert len(layers.relayed) == 3


def test_peer_cap_counts_configured_peers(tmp_path, monkeypatch):
    monkeypatch.setattr(gossip, "P2P_MAX_PEERS", 2)
    layers = _Layers(tmp_path, peers={"node2": "https://n2.example", "node3": "https://n3.example"})

    result = layers.announce("node-x", "https://node-x.example")

    assert result["status"] == "peer_announce_rejected"
    assert result["reason"] == "peer_limit"
    assert sorted(layers.receiver.peers) == ["node2", "node3"]


def test_default_peer_cap_is_a_small_bounded_number():
    assert 1 <= gossip.P2P_MAX_PEERS <= gossip.MAX_P2P_MAX_PEERS
    assert gossip.DEFAULT_P2P_MAX_PEERS <= 64
    assert gossip.MAX_PEER_ANNOUNCE_PEERS_PER_MESSAGE == 1


@pytest.mark.parametrize(
    "extra",
    [
        {"peers": [{"node_id": "a", "url": "https://a.example"}, {"node_id": "b", "url": "https://b.example"}]},
        {"peers": {"a": "https://a.example"}},
        {"urls": ["https://a.example", "https://b.example"]},
    ],
)
def test_batched_announce_payload_is_refused_whole(layers, extra):
    """Per-message cap: one message introduces one peer, never a list."""
    result = layers.announce("node-b", "https://node-b.example", extra=extra)

    assert result["status"] == "invalid_peer_announce"
    assert layers.receiver.peers == {}
    assert layers.relayed == []


@pytest.mark.parametrize(
    "bad_url",
    [
        "ftp://node-b.example",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "node-b.example:8099",
        "//node-b.example",
        "https://",
        "https://node2@attacker.example",
        "https://user:pw@attacker.example",
        "https://node-b.example/?next=https://attacker.example",
        "https://node-b.example/#frag",
        "https://node-b.example:notaport",
        "https://node-b.example:99999",
        "https://node-b.example:0",
        "https://node b.example",
        "https://node-b.example/\npath",
        "https://node-b.example\\@attacker.example",
        "http://localhost:8099",
        "http://127.0.0.1:8099",
        "http://[::1]:8099",
        "http://0.0.0.0:8099",
        "http://169.254.169.254/latest",
        "http://[::ffff:127.0.0.1]:8099",
        "http://2130706433:8099",
        "http://0x7f.0.0.1:8099",
        "http://127.1:8099",
        "https://" + "a" * 300 + ".example",
        "",
        None,
        12345,
        ["https://node-b.example"],
        {"url": "https://node-b.example"},
    ],
)
def test_bad_announce_urls_are_rejected(layers, bad_url):
    result = layers.announce("node-b", bad_url)

    assert result["status"] == "invalid_peer_announce"
    assert layers.receiver.peers == {}
    assert layers.relayed == []


def test_self_announce_is_still_ignored(layers):
    result = layers.announce("node1", "https://attacker.example")

    assert result["status"] == "ignored_self_announce"
    assert layers.receiver.peers == {}


# ---------------------------------------------------------------------------
# 3. Sender side
# ---------------------------------------------------------------------------

def _node_with_captured_broadcast(tmp_path, advertised_url):
    node = gossip.RustChainP2PNode(
        "node-a", _make_db(tmp_path, "node-a.db"), {"node2": "https://n2.example"},
        advertised_url=advertised_url,
    )
    sent = []
    node.gossip.broadcast = lambda msg, exclude_peer=None: sent.append(msg)
    return node, sent


def test_sender_announces_exactly_one_peer_itself(tmp_path):
    node, sent = _node_with_captured_broadcast(tmp_path, "https://node-a.example:8099/")

    node.announce_peer()

    assert len(sent) == 1
    assert sent[0].msg_type == gossip.MessageType.PEER_ANNOUNCE.value
    assert sent[0].payload == {"node_id": "node-a", "url": "https://node-a.example:8099"}


def test_sender_announce_is_accepted_by_receiver(tmp_path, layers):
    """Round trip: what this version sends, this version accepts."""
    node, sent = _node_with_captured_broadcast(tmp_path, "http://203.0.113.9:8099")
    node.announce_peer()

    result = layers.receiver.handle_message(sent[0])

    assert result["status"] == "peer_added"
    assert layers.receiver.peers == {"node-a": "http://203.0.113.9:8099"}


@pytest.mark.parametrize("bad", ["https://user:pw@node-a.example", "http://127.0.0.1:8099", "ftp://x"])
def test_sender_does_not_announce_an_unacceptable_url(tmp_path, bad):
    node, sent = _node_with_captured_broadcast(tmp_path, bad)

    node.announce_peer()

    assert sent == []
