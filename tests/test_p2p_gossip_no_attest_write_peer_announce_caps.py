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

Round 2 (adversarial review of the first patch):

3. PEER_ANNOUNCE is off unless RC_P2P_ACCEPT_ANNOUNCE=1, because a shared
   secret cannot say which node is announcing.
4. The announced-URL check must agree with the URL ``requests`` really dials
   (percent-encoded and non-ASCII hosts).
5. The peer cap also bounds the peers a node is started with.
6. A relayed announce is refused at the next hop (ttl is signed, then
   decremented): issue #8781. Documented here, not fixed here.
"""
import logging
import os
import re
import sqlite3
import subprocess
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


@pytest.fixture(autouse=True)
def _announce_enabled(monkeypatch):
    """Most tests here exercise the announce handler, so switch it on.

    The shipped default is off; section 4 tests that default explicitly.
    """
    monkeypatch.setattr(gossip, "P2P_ACCEPT_ANNOUNCE", True)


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

def test_legitimate_single_peer_announce_is_added_and_passed_to_broadcast(layers):
    """Checks the first hop only: the peer is added and one copy, with ttl
    lowered by one, is handed to broadcast(). Whether the next node accepts
    that copy is a separate question; see the two relay tests below."""
    result = layers.announce("node-b", "https://node-b.example:8099/")

    assert result == {
        "status": "peer_added",
        "node_id": "node-b",
        "url": "https://node-b.example:8099",
    }
    assert layers.receiver.peers == {"node-b": "https://node-b.example:8099"}
    assert len(layers.relayed) == 1
    assert layers.relayed[0].ttl == gossip.GOSSIP_TTL - 1


def _relayed_copy_at_next_hop(layers):
    """node-b announces to node1; node1's relayed copy is delivered to node-c."""
    assert layers.announce("node-b", "https://node-b.example:8099")["status"] == "peer_added"
    wire = layers.relayed[0].to_dict()
    next_hop = gossip.GossipLayer(
        "node-c", {}, db_path=_make_db(layers.tmp_path, "next-hop.db")
    )
    next_hop.broadcast = lambda *a, **k: None
    return next_hop, next_hop.handle_message(gossip.GossipMessage.from_dict(wire))


def test_relayed_announce_copy_keeps_the_original_signature_over_a_changed_ttl(layers):
    """Why the next hop refuses it: the relay changes a signed field and
    does not (and, holding only the sender's signature, cannot) re-sign."""
    msg = layers.sender("node-b").create_message(
        gossip.MessageType.PEER_ANNOUNCE,
        {"node_id": "node-b", "url": "https://node-b.example:8099"},
    )
    signed_ttl, signature = msg.ttl, msg.signature

    assert layers.receiver.handle_message(msg)["status"] == "peer_added"

    copy = layers.relayed[0]
    assert copy.sender_id == "node-b"
    assert copy.signature == signature
    assert copy.ttl == signed_ttl - 1
    assert layers.receiver.verify_message(copy) is False


# xfail(strict=True) rather than asserting today's "invalid_signature": this
# states the behaviour a relay is supposed to have, so the suite does not
# pin a bug as correct, and the day the relay is fixed this test XPASSes,
# fails the run, and forces whoever fixed it to remove the marker.
@pytest.mark.xfail(
    strict=True,
    reason="Relayed gossip fails signature verification at the next hop: ttl is "
    "signed, then decremented without re-signing. Pre-existing on main. "
    "https://github.com/Scottcjn/Rustchain/issues/8781",
)
def test_relayed_peer_announce_is_accepted_by_next_hop(layers):
    next_hop, result = _relayed_copy_at_next_hop(layers)

    assert result["status"] == "peer_added"
    assert next_hop.peers == {"node-b": "https://node-b.example:8099"}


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


def test_startup_peers_over_the_cap_are_trimmed_to_the_first_n(tmp_path, monkeypatch, caplog):
    """RC_P2P_MAX_PEERS bounds the configured table too. Over the cap the node
    still starts, keeps the first N in configured order, and logs the rest."""
    monkeypatch.setattr(gossip, "P2P_MAX_PEERS", 2)
    configured = {
        "node2": "https://n2.example",
        "node3": "https://n3.example",
        "node4": "https://n4.example",
        "node5": "https://n5.example",
    }

    with caplog.at_level(logging.ERROR, logger=gossip.logger.name):
        layers = _Layers(tmp_path, peers=configured)

    assert layers.receiver.peers == {"node2": "https://n2.example", "node3": "https://n3.example"}
    assert len(layers.receiver.peers) <= gossip.P2P_MAX_PEERS
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert any("RC_P2P_MAX_PEERS=2" in m and "node4" in m and "node5" in m for m in errors)

    # No room for an announced peer either.
    assert layers.announce("node-x", "https://node-x.example")["reason"] == "peer_limit"
    # A configured id that was trimmed stays reserved: nobody can announce into it.
    hijack = layers.announce("node5", "https://attacker.example")
    assert (hijack["status"], hijack["reason"]) == ("peer_announce_rejected", "static_peer")
    assert sorted(layers.receiver.peers) == ["node2", "node3"]


def test_two_peer_production_list_is_untouched_at_the_default_cap(tmp_path, caplog):
    """The trim must never touch a normal fleet config."""
    configured = {"node1_ts": "http://100.125.31.50:8099", "node2": "https://50.28.86.153"}

    with caplog.at_level(logging.WARNING, logger=gossip.logger.name):
        layers = _Layers(tmp_path, peers=configured)

    assert gossip.P2P_MAX_PEERS >= 2
    assert layers.receiver.peers == configured
    assert not [r for r in caplog.records if "RC_P2P_MAX_PEERS" in r.getMessage()]


def test_startup_peers_exactly_at_the_cap_are_all_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(gossip, "P2P_MAX_PEERS", 2)
    configured = {"node2": "https://n2.example", "node3": "https://n3.example"}

    assert _Layers(tmp_path, peers=configured).receiver.peers == configured


def test_node_coordinator_and_consensus_use_the_trimmed_table(tmp_path, monkeypatch):
    """gossip fan-out, the sync loop, /p2p/peers and the consensus node list
    must all see the same (trimmed) table."""
    monkeypatch.setattr(gossip, "P2P_MAX_PEERS", 1)
    node = gossip.RustChainP2PNode(
        "node-a", _make_db(tmp_path, "node-a.db"),
        {"node2": "https://n2.example", "node3": "https://n3.example"},
    )

    assert node.peers is node.gossip.peers
    assert node.peers == {"node2": "https://n2.example"}
    assert node.consensus.nodes == ["node-a", "node2"]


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
        # --- round 2: percent-encoded host (requests decodes before dialling)
        "http://%31%32%37%2e%30%2e%30%2e%31:8099",
        "http://127.0.0.%31:8099",
        "http://127.0.0%2e1:8099",
        "http://%6c%6f%63%61%6c%68%6f%73%74:8099",
        "http://%4c%4f%43%41%4c%48%4f%53%54:8099",
        "http://%31%36%39%2e%32%35%34%2e%31%36%39%2e%32%35%34",
        "http://169.254.169.%32%35%34/latest",
        "http://%5b::1%5d:8099",
        "http://[::1%25lo]:8099",
        "http://[fe80::1%25eth0]:8099",
        "https://node-b.example%2eattacker.example",
        "https://node-b%00.example",
        "http://%30:8099",
        # --- non-ASCII hosts (IDNA / Unicode digits and dots)
        "http://\uff11\uff12\uff17.\uff10.\uff10.\uff11:8099",
        "http://127\u30020\u30020\u30021:8099",
        "http://127.0.0.1\u3002:8099",
        "http://\u2460\u2461\u2466.0.0.1:8099",
        "http://loc\u0430lhost:8099",
        "http://\u24db\u24de\u24d2\u24d0\u24db\u24d7\u24de\u24e2\u24e3:8099",
        "https://b\u00fccher.example",
        "https://node-b.example/p\u00e4th",
        # --- trailing dot
        "http://127.0.0.1.:8099",
        "http://localhost.:8099",
        "http://169.254.169.254.:80",
        "http://0.0.0.0.:8099",
        "http://127.0.0.1..:8099",
        "https://node-b.example..",
        # --- decimal / octal / hex / short integer IPv4 spellings
        "http://2130706433",
        "http://017700000001:8099",
        "http://0x7f000001:8099",
        "http://0X7F000001:8099",
        "http://0177.0.0.1:8099",
        "http://0177.0.0.01:8099",
        "http://0x7f.0x0.0x0.0x1:8099",
        "http://127.0.1:8099",
        "http://127.0x0.1:8099",
        "http://0:8099",
        "http://00.0.0.0:8099",
        "http://2852039166",          # 169.254.169.254
        "http://0xa9fea9fe",          # 169.254.169.254
        "http://0251.0376.0251.0376", # 169.254.169.254
        "http://169.254.43518",       # 169.254.169.254
        # --- IPv6 spellings of local addresses
        "http://[0:0:0:0:0:0:0:1]:8099",
        "http://[0000:0000:0000:0000:0000:0000:0000:0001]:8099",
        "http://[::]:8099",
        "http://[::ffff:7f00:1]:8099",
        "http://[::ffff:169.254.169.254]",
        "http://[::ffff:a9fe:a9fe]",
        "http://[0:0:0:0:0:ffff:127.0.0.1]:8099",
        "http://[::127.0.0.1]:8099",
        "http://[::7f00:1]:8099",
        "http://[64:ff9b::7f00:1]:8099",
        "http://[64:ff9b::a9fe:a9fe]",
        "http://[2002:7f00:1::]:8099",
        "http://[2002:a9fe:a9fe::1]",
        "http://[fe80::1]:8099",
        "http://[ff02::1]:8099",
        "http://[::1",
        "http://::1:8099",
        # --- other addresses that are never a peer
        "http://224.0.0.1:8099",
        "http://255.255.255.255:8099",
        "http://240.0.0.1:8099",
        # --- malformed host labels
        "https://-node.example",
        "https://node-.example",
        "https://node..example",
        "https://.example",
        "https://node!b.example",
        "https://node-b.example:8099:8099",
        "https://" + "a" * 64 + ".example",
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


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://%31%32%37%2e%30%2e%30%2e%31:8099",
        "http://127.0.0.%31:8099",
        "http://%31%36%39%2e%32%35%34%2e%31%36%39%2e%32%35%34",
        "http://\uff11\uff12\uff17.\uff10.\uff10.\uff11:8099",
        "http://[::ffff:7f00:1]:8099",
        "http://127.0.0.1.:8099",
        "http://017700000001:8099",
    ],
)
def test_url_validator_refuses_bypass_spellings_directly(bad_url):
    """Same check with no gossip machinery in the way."""
    assert gossip.GossipLayer._valid_peer_url(bad_url) is None


@pytest.mark.parametrize(
    "good_url, stored",
    [
        ("https://node-b.example", "https://node-b.example"),
        ("https://node-b.example:8099/", "https://node-b.example:8099"),
        ("https://NODE-B.Example:8099", "https://NODE-B.Example:8099"),
        ("https://node-b.example./", "https://node-b.example."),
        ("https://node-b.example/gossip/v1", "https://node-b.example/gossip/v1"),
        ("https://my_node.internal.example", "https://my_node.internal.example"),
        ("https://xn--bcher-kva.example", "https://xn--bcher-kva.example"),
        ("https://50.28.86.153", "https://50.28.86.153"),
        ("http://203.0.113.7:8099", "http://203.0.113.7:8099"),
        ("http://100.125.31.50:8099", "http://100.125.31.50:8099"),
        ("http://192.168.0.160:8099", "http://192.168.0.160:8099"),
        ("http://[2001:db8::7]:8099", "http://[2001:db8::7]:8099"),
        ("http://[2001:DB8:0:0:0:0:0:7]:8099", "http://[2001:DB8:0:0:0:0:0:7]:8099"),
        ("http://[fd7a:115c:a1e0::1]:8099", "http://[fd7a:115c:a1e0::1]:8099"),
        ("https://7.example", "https://7.example"),
    ],
)
def test_ordinary_peer_urls_are_still_accepted(layers, good_url, stored):
    """The tighter host check must not refuse real peers: DNS names, public,
    Tailscale and LAN IPv4, IPv6 literals, punycode."""
    result = layers.announce("node-b", good_url)

    assert result["status"] == "peer_added"
    assert layers.receiver.peers == {"node-b": stored}


def test_validated_url_and_dialled_url_name_the_same_host():
    """Validation must look at the host requests will connect to."""
    from requests.models import PreparedRequest
    from urllib3.util import parse_url

    for url in (
        "https://node-b.example:8099",
        "https://NODE-B.Example",
        "http://203.0.113.7:8099",
        "http://[2001:db8::7]:8099",
    ):
        accepted = gossip.GossipLayer._valid_peer_url(url)
        assert accepted == url
        prepared = PreparedRequest()
        prepared.prepare_url(f"{accepted}/p2p/gossip", None)
        dialled = parse_url(prepared.url).host.strip("[]")
        assert not gossip._peer_host_refused(dialled)
        assert gossip._requests_view_of_peer_url(accepted)[1] == dialled.lower()


def test_url_is_refused_when_requests_would_dial_a_different_host(monkeypatch):
    """Second line of defence: if requests' view of the URL ever differs from
    the validator's (a normalisation this code does not know about), refuse."""
    url = "https://node-b.example:8099"
    assert gossip.GossipLayer._valid_peer_url(url) == url

    monkeypatch.setattr(gossip, "_requests_view_of_peer_url", lambda u: ("https", "127.0.0.1", 8099))
    assert gossip.GossipLayer._valid_peer_url(url) is None

    monkeypatch.setattr(gossip, "_requests_view_of_peer_url", lambda u: ("https", "other.example", 8099))
    assert gossip.GossipLayer._valid_peer_url(url) is None

    monkeypatch.setattr(gossip, "_requests_view_of_peer_url", lambda u: ("https", "node-b.example", 443))
    assert gossip.GossipLayer._valid_peer_url(url) is None

    monkeypatch.setattr(gossip, "_requests_view_of_peer_url", lambda u: None)
    assert gossip.GossipLayer._valid_peer_url(url) is None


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


# ---------------------------------------------------------------------------
# 4. PEER_ANNOUNCE is off by default (RC_P2P_ACCEPT_ANNOUNCE)
# ---------------------------------------------------------------------------

def _flag_as_imported(env_value):
    """P2P_ACCEPT_ANNOUNCE as a fresh interpreter computes it at import."""
    env = {k: v for k, v in os.environ.items() if k != "RC_P2P_ACCEPT_ANNOUNCE"}
    env.setdefault("RC_P2P_SECRET", "a" * 64)
    if env_value is not None:
        env["RC_P2P_ACCEPT_ANNOUNCE"] = env_value
    out = subprocess.run(
        [sys.executable, "-c",
         "import sys; sys.path.insert(0, sys.argv[1]); "
         "import rustchain_p2p_gossip as g; print(g.P2P_ACCEPT_ANNOUNCE)",
         NODE_DIR],
        env=env, capture_output=True, text=True, timeout=120,
    )
    assert out.returncode == 0, out.stderr[-2000:]
    return out.stdout.strip().splitlines()[-1]


@pytest.mark.parametrize(
    "env_value, expected",
    [(None, "False"), ("", "False"), ("0", "False"), ("false", "False"),
     ("2", "False"), ("enable", "False"), ("1", "True"), (" TRUE ", "True")],
)
def test_accept_announce_env_default_is_off(env_value, expected):
    assert _flag_as_imported(env_value) == expected


def test_announce_is_refused_cleanly_when_disabled(layers, monkeypatch):
    monkeypatch.setattr(gossip, "P2P_ACCEPT_ANNOUNCE", False)

    result = layers.announce("node-b", "https://node-b.example:8099")

    assert result == {"status": "announce_disabled"}
    assert layers.receiver.peers == {}
    assert layers.relayed == [], "a refused announce must not be relayed"


def test_disabled_announce_cannot_fill_slots_or_grow_quorum(layers, monkeypatch):
    """The review's attack: one shared secret, many invented sender ids."""
    monkeypatch.setattr(gossip, "P2P_ACCEPT_ANNOUNCE", False)
    monkeypatch.setattr(gossip, "P2P_MAX_PEERS", 3)

    statuses = {
        layers.announce(f"forged-{i}", f"https://forged-{i}.example")["status"] for i in range(5)
    }

    assert statuses == {"announce_disabled"}
    assert layers.receiver.peers == {}
    assert layers.relayed == []


def test_disabled_announce_leaves_configured_peers_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(gossip, "P2P_ACCEPT_ANNOUNCE", False)
    layers = _Layers(tmp_path, peers={"node2": "https://50.28.86.153"})

    same = layers.announce("node2", "https://50.28.86.153")
    moved = layers.announce("node2", "https://attacker.example")

    assert same == {"status": "announce_disabled"}
    assert moved == {"status": "announce_disabled"}
    assert layers.receiver.peers == {"node2": "https://50.28.86.153"}


def test_disabled_announce_over_http_route_is_a_200_not_an_error(tmp_path, monkeypatch):
    """Mixed versions: an older node that still announces must get a normal
    reply (its sender only looks at the HTTP status)."""
    from flask import Flask

    monkeypatch.setattr(gossip, "P2P_ACCEPT_ANNOUNCE", False)
    node = gossip.RustChainP2PNode("node1", _make_db(tmp_path, "route.db"), {})
    node.gossip.broadcast = lambda *a, **k: None
    app = Flask(__name__)
    gossip.register_p2p_endpoints(app, node)
    sender = gossip.GossipLayer("node-old", {}, db_path=_make_db(tmp_path, "old.db"))
    msg = sender.create_message(
        gossip.MessageType.PEER_ANNOUNCE,
        {"node_id": "node-old", "url": "https://node-old.example:8099"},
    )

    resp = app.test_client().post(
        "/p2p/gossip", json=msg.to_dict(), headers={"X-P2P-Key": gossip.P2P_SECRET}
    )

    assert resp.status_code == 200
    assert resp.get_json() == {"status": "announce_disabled"}
    assert node.peers == {}


def test_other_message_types_still_work_when_announce_is_disabled(layers, monkeypatch):
    monkeypatch.setattr(gossip, "P2P_ACCEPT_ANNOUNCE", False)
    sender = layers.sender("node2")

    ping = layers.receiver.handle_message(sender.create_ping())

    assert ping["status"] == "ok"


def test_node_does_not_send_its_own_announce_when_disabled(tmp_path, monkeypatch):
    monkeypatch.setattr(gossip, "P2P_ACCEPT_ANNOUNCE", False)
    node, sent = _node_with_captured_broadcast(tmp_path, "https://node-a.example:8099")

    node.announce_peer()

    assert sent == []


def test_refused_announce_logging_is_rate_limited_per_sender(layers, monkeypatch, caplog):
    monkeypatch.setattr(gossip, "P2P_ACCEPT_ANNOUNCE", False)

    with caplog.at_level(logging.WARNING, logger=gossip.logger.name):
        for _ in range(25):
            layers.announce("node-b", "https://node-b.example")
        layers.announce("node-c", "https://node-c.example")

    lines = [r.getMessage() for r in caplog.records if "PEER_ANNOUNCE from" in r.getMessage()]
    assert len([m for m in lines if "from 'node-b' " in m]) == 1
    assert len([m for m in lines if "from 'node-c' " in m]) == 1
    assert "24 more refused" in [m for m in lines if "from 'node-c' " in m][0]


def test_refused_announce_logging_is_bounded_across_forged_senders(layers, monkeypatch, caplog):
    """sender_id is free text for a secret holder; it must not buy log lines."""
    monkeypatch.setattr(gossip, "P2P_ACCEPT_ANNOUNCE", False)
    monkeypatch.setattr(gossip, "ANNOUNCE_REFUSAL_LOG_SENDERS", 4)

    with caplog.at_level(logging.WARNING, logger=gossip.logger.name):
        for i in range(40):
            layers.announce(f"forged-{i}", f"https://forged-{i}.example")

    lines = [r for r in caplog.records if "PEER_ANNOUNCE from" in r.getMessage()]
    assert len(lines) == 4
    assert len(layers.receiver._announce_refusal_logged) == 4


def test_refused_announce_is_logged_again_after_the_interval(layers, monkeypatch, caplog):
    monkeypatch.setattr(gossip, "P2P_ACCEPT_ANNOUNCE", False)
    monkeypatch.setattr(gossip, "ANNOUNCE_REFUSAL_LOG_INTERVAL", 0)

    with caplog.at_level(logging.WARNING, logger=gossip.logger.name):
        layers.announce("node-b", "https://node-b.example")
        layers.announce("node-b", "https://node-b.example")

    assert len([r for r in caplog.records if "PEER_ANNOUNCE from" in r.getMessage()]) == 2


# ---------------------------------------------------------------------------
# 5. Enabled + an Ed25519 signing mode: an announce needs a registered key
# ---------------------------------------------------------------------------

class _Registry:
    def __init__(self, keys):
        self._keys = dict(keys)

    def get_pubkey(self, node_id):
        return self._keys.get(node_id)


def _ed25519_layers(tmp_path, registered=True):
    pytest.importorskip("cryptography")
    from p2p_identity import LocalKeypair

    layers = _Layers(tmp_path)
    keypair = LocalKeypair(str(tmp_path / "node-b.pem"))
    sender = layers.sender("node-b")
    sender._signing_mode = "dual"
    sender._keypair = keypair
    layers.receiver._signing_mode = "dual"
    layers.receiver._peer_registry = _Registry(
        {"node-b": keypair.pubkey_hex} if registered else {}
    )
    return layers, sender


def _announce_from(sender, node_id="node-b"):
    return sender.create_message(
        gossip.MessageType.PEER_ANNOUNCE,
        {"node_id": node_id, "url": f"https://{node_id}.example:8099"},
    )


def test_dual_mode_accepts_announce_signed_by_registered_ed25519_key(tmp_path):
    layers, sender = _ed25519_layers(tmp_path)

    result = layers.receiver.handle_message(_announce_from(sender))

    assert result["status"] == "peer_added"
    assert layers.receiver.peers == {"node-b": "https://node-b.example:8099"}


def test_dual_mode_refuses_hmac_only_announce(tmp_path):
    """The shared secret alone must not be enough to announce once per-node
    keys are in use: this is the forged-identity case from the review."""
    layers, _sender = _ed25519_layers(tmp_path)
    forger = layers.sender("node-forged")  # hmac mode: holds only the fleet secret

    msg = _announce_from(forger, "node-forged")
    assert layers.receiver.verify_message(msg) is True  # a valid gossip message...
    result = layers.receiver.handle_message(msg)

    assert result == {"status": "peer_announce_rejected", "reason": "ed25519_identity_required"}
    assert layers.receiver.peers == {}
    assert layers.relayed == []


def test_dual_mode_refuses_hmac_only_announce_under_a_registered_id(tmp_path):
    """Pre-empting a real node's id with only the shared secret."""
    layers, _sender = _ed25519_layers(tmp_path)
    forger = layers.sender("node-b")  # claims node-b, has no node-b key

    result = layers.receiver.handle_message(_announce_from(forger))

    assert result == {"status": "peer_announce_rejected", "reason": "ed25519_identity_required"}
    assert layers.receiver.peers == {}


def test_dual_mode_refuses_ed25519_announce_from_unregistered_key(tmp_path):
    layers, sender = _ed25519_layers(tmp_path, registered=False)

    result = layers.receiver.handle_message(_announce_from(sender))

    assert result["status"] in {"invalid_signature", "peer_announce_rejected"}
    assert layers.receiver.peers == {}


def test_hmac_mode_with_announce_enabled_warns_at_startup(tmp_path, caplog):
    """Opting in without per-node keys is allowed but must be said out loud."""
    with caplog.at_level(logging.WARNING, logger=gossip.logger.name):
        layers = _Layers(tmp_path)

    assert layers.receiver._signing_mode == "hmac"
    assert any("RC_P2P_ACCEPT_ANNOUNCE=1" in r.getMessage() for r in caplog.records)
    assert layers.announce("node-b", "https://node-b.example")["status"] == "peer_added"


def test_no_startup_warning_when_announce_is_disabled(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(gossip, "P2P_ACCEPT_ANNOUNCE", False)

    with caplog.at_level(logging.WARNING, logger=gossip.logger.name):
        _Layers(tmp_path)

    assert not any("RC_P2P_ACCEPT_ANNOUNCE" in r.getMessage() for r in caplog.records)
