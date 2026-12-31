# SPDX-License-Identifier: MIT
"""RTC at an address made by the pre-#8380 Python SDK can be spent by its key.

Until #8380 the SDK showed ``RTC + SHA256(SHA256(b"address" + pubkey))[:20]``
while the node expected ``RTC + SHA256(pubkey)[:40]``, so funds sent to an SDK
wallet were unspendable (rustchain-bounties#16491). These tests use the real
endpoint and the real signature verifier.
"""

import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SDK_PATH = ROOT / "sdk" / "python"
if str(SDK_PATH) not in sys.path:
    sys.path.insert(0, str(SDK_PATH))

from rustchain_sdk.wallet import RustChainWallet  # noqa: E402

integrated_node = sys.modules["integrated_node"]

TO = "RTC" + "b" * 40
RFC8032_SEEDS = [
    "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
    "4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
    "c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7",
    "f5e5767cf153319517630f226876b86c8160cc583bc013744c6bf255f5cc0ee5",
    "833fe62409237b9d62ec77587520911e9a759cec1d19755b7da901b96dca3d42",
]


def _wallet(private_key: bytes) -> RustChainWallet:
    return RustChainWallet(
        address=RustChainWallet._generate_address(private_key),
        private_key=private_key,
        seed_phrase=[],
        public_key=RustChainWallet._derive_public_key(private_key),
    )


@pytest.fixture
def node(monkeypatch, tmp_path):
    db_path = tmp_path / "node.sqlite3"
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE balances (miner_id TEXT PRIMARY KEY, amount_i64 INTEGER NOT NULL);
            CREATE TABLE pending_ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL,
                epoch INTEGER NOT NULL, from_miner TEXT NOT NULL, to_miner TEXT NOT NULL,
                amount_i64 INTEGER NOT NULL, reason TEXT, status TEXT DEFAULT 'pending',
                created_at INTEGER NOT NULL, confirms_at INTEGER NOT NULL, tx_hash TEXT,
                voided_by TEXT, voided_reason TEXT, confirmed_at INTEGER
            );
            CREATE TABLE transfer_nonces (
                from_address TEXT NOT NULL, nonce TEXT NOT NULL, used_at INTEGER NOT NULL,
                PRIMARY KEY (from_address, nonce)
            );
            """
        )
    monkeypatch.setattr(integrated_node, "DB_PATH", str(db_path))
    monkeypatch.setattr(integrated_node, "current_slot", lambda: 12345)
    monkeypatch.setitem(integrated_node.app.config, "TESTING", True)

    class Node:
        chain_id = integrated_node.CHAIN_ID

        def fund(self, address, rtc):
            with sqlite3.connect(db_path) as conn:
                conn.execute("INSERT INTO balances VALUES (?, ?)", (address, rtc * 1_000_000))

        def post(self, body):
            return integrated_node.app.test_client().post("/wallet/transfer/signed", json=body)

        def pending(self):
            with sqlite3.connect(db_path) as conn:
                return conn.execute(
                    "SELECT from_miner, to_miner, amount_i64 FROM pending_ledger"
                ).fetchall()

    return Node()


def test_both_sides_reproduce_the_reported_address():
    # Public key and address published in rustchain-bounties#16491.
    pub = "b707252e9973270184f33d071b71720439666263700cb35d01ee6632223cb4ef"
    expected = "RTC90182c386cc09a24c03ffd58e62c39ac4ea750bc"
    assert integrated_node.legacy_sdk_address_from_pubkey(pub) == expected
    sdk = RustChainWallet(
        address="", private_key=b"\0" * 32, seed_phrase=[], public_key=bytes.fromhex(pub)
    )
    assert sdk.legacy_address == expected


def test_owner_can_spend_from_legacy_address(node):
    wallet = _wallet(bytes([21]) * 32)
    assert wallet.legacy_address != wallet.address
    node.fund(wallet.legacy_address, 50)

    def send(amount, nonce):
        return node.post(wallet.sign_transfer(
            TO, amount, chain_id=node.chain_id, nonce=nonce, from_legacy_address=True
        ))

    r = send(20, 1000)
    assert r.status_code == 200, r.get_json()
    assert node.pending() == [(wallet.legacy_address, TO, 20_000_000)]
    replay = send(20, 1000)
    assert (replay.status_code, replay.get_json()["code"]) == (400, "REPLAY_DETECTED")
    overspend = send(31, 1001)
    assert overspend.status_code == 400
    assert overspend.get_json()["error"] == "Insufficient available balance"
    assert send(30, 1002).status_code == 200
    assert len(node.pending()) == 2


def test_another_key_cannot_spend_it(node):
    owner, thief = _wallet(bytes([22]) * 32), _wallet(bytes([23]) * 32)
    node.fund(owner.legacy_address, 50)
    forged = thief.sign_transfer(TO, 50, chain_id=node.chain_id, from_legacy_address=True)
    for key in ("from", "from_address"):
        forged[key] = owner.legacy_address
    assert node.post(forged).status_code == 400
    # Claiming the owner's public key does not help without the owner's signature.
    forged["public_key"] = owner.public_key_hex
    assert node.post(forged).status_code == 401
    assert node.pending() == []


def test_signature_for_one_address_is_not_valid_for_the_other(node):
    wallet = _wallet(bytes([24]) * 32)
    node.fund(wallet.address, 50)
    node.fund(wallet.legacy_address, 50)
    for from_legacy, other in ((False, wallet.legacy_address), (True, wallet.address)):
        body = wallet.sign_transfer(
            TO, 5, chain_id=node.chain_id, from_legacy_address=from_legacy
        )
        body["from"] = body["from_address"] = other
        assert node.post(body).status_code == 401
    assert node.pending() == []


@pytest.mark.parametrize("seed", RFC8032_SEEDS)
@pytest.mark.parametrize("reformat", [str, str.upper, lambda k: k[:2] + " " + k[2:]])
def test_published_test_keys_never_unlock_a_legacy_address(node, seed, reformat):
    wallet = _wallet(bytes.fromhex(seed))
    node.fund(wallet.legacy_address, 16)
    body = wallet.sign_transfer(TO, 16, chain_id=node.chain_id, from_legacy_address=True)
    body["public_key"] = reformat(body["public_key"])
    r = node.post(body)
    assert r.status_code == 400
    assert r.get_json()["error"] == "Public key does not match from_address"
    body["from"] = body["from_address"] = None
    assert node.post(body).status_code == 400
    assert node.pending() == []


def test_default_sender_and_derivation_are_unchanged(node):
    wallet = _wallet(bytes([25]) * 32)
    node.fund(wallet.address, 5)
    body = wallet.sign_transfer(TO, 5, chain_id=node.chain_id)
    assert body["from_address"] == wallet.address
    assert integrated_node.address_from_pubkey(wallet.public_key_hex) == wallet.address
    assert node.post(body).status_code == 200


@pytest.mark.parametrize("bad", ["zz", "abc", ""])
def test_malformed_public_key_is_a_clean_400(node, bad):
    body = _wallet(bytes([26]) * 32).sign_transfer(
        TO, 5, chain_id=node.chain_id, from_legacy_address=True
    )
    body["public_key"] = bad
    assert node.post(body).status_code == 400
