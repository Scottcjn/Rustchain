# SPDX-License-Identifier: MIT
"""Nobody can use another miner's name to zero its epoch reward or claim its key."""

import importlib.util
import sqlite3
import sys
from pathlib import Path

import pytest

nacl_signing = pytest.importorskip("nacl.signing")

NODE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(NODE_DIR))
sys.path.insert(0, str(NODE_DIR / "tests"))
from test_attest_pin_survives_unsigned_attest import EXTRA_SCHEMA  # noqa: E402

GOOD = {
    "checks": {
        "anti_emulation": {"passed": True, "data": {"vm_indicators": []}},
        "clock_drift": {"passed": True, "data": {"cv": 0.05, "samples": 64}},
    },
    "all_passed": True,
}
BAD = {
    "checks": {"anti_emulation": {"passed": False, "data": {"vm_indicators": ["qemu"]}}},
    "all_passed": False,
}


class Node:
    def __init__(self, mod, db):
        self.mod, self.db, self.box = mod, db, 0

    def one(self, sql, *args):
        with sqlite3.connect(self.db) as conn:
            row = conn.execute(sql, args).fetchone()
        return row[0] if row else None

    def weight(self, miner):
        epoch = self.mod.slot_to_epoch(self.mod.current_slot())
        return self.one("SELECT weight FROM epoch_enroll WHERE epoch=? AND miner_pk=?", epoch, miner)

    def pin(self, miner):
        return self.one("SELECT signing_pubkey FROM miner_attest_recent WHERE miner=?", miner)

    def next_epoch(self):
        with sqlite3.connect(self.db) as conn:
            conn.execute("DELETE FROM epoch_enroll")

    def attest(self, miner, fingerprint=GOOD, key=None, box="owner-box"):
        app, mod = self.mod.app, self.mod
        with app.test_request_context("/attest/challenge", method="POST", json={}):
            nonce = mod.get_challenge().get_json()["nonce"]
        body = {
            "miner": miner,
            "miner_id": miner,
            "report": {"nonce": nonce, "commitment": "c0"},
            "device": {"family": "x86_64", "arch": "default", "model": box, "cores": 4},
            "signals": {"hostname": box, "macs": []},
            "fingerprint": fingerprint,
        }
        if key is not None:
            body["public_key"] = key.verify_key.encode().hex()
            body["signature"] = key.sign(f"{miner}|{miner}|{nonce}|c0".encode()).signature.hex()
        with app.test_request_context("/attest/submit", method="POST", json=body):
            resp = mod._submit_attestation_impl()
        resp, status = resp if isinstance(resp, tuple) else (resp, resp.status_code)
        return status, resp.get_json().get("code")


@pytest.fixture
def node(tmp_path, monkeypatch):
    db = str(tmp_path / "node.db")
    monkeypatch.setenv("RC_ADMIN_KEY", "0123456789abcdef0123456789abcdef")
    monkeypatch.setenv("RUSTCHAIN_DB_PATH", db)
    monkeypatch.setenv("DB_PATH", db)
    monkeypatch.delenv("RTC_ATTEST_ENFORCE_MODE", raising=False)
    path = NODE_DIR / "rustchain_v2_integrated_v2.2.1_rip200.py"
    spec = importlib.util.spec_from_file_location("rustchain_enroll_hijack", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.DB_PATH = db
    mod.HAVE_REPLAY_DEFENSE = False  # orthogonal; every attest harness disables it
    mod.init_db()
    with sqlite3.connect(db) as conn:
        for stmt in EXTRA_SCHEMA:
            conn.execute(stmt)
    return Node(mod, db)


def new_key():
    return nacl_signing.SigningKey.generate()


def test_miner_with_a_key_cannot_be_zeroed_by_an_unsigned_attestation(node):
    key = new_key()
    assert node.attest("alice", key=key)[0] == 200
    node.next_epoch()
    assert node.attest("alice", BAD, box="evil") == (400, "MISSING_SIGNATURE")
    assert node.weight("alice") is None
    assert node.attest("alice", key=key)[0] == 200
    assert node.weight("alice") > 0


def test_miner_with_a_key_cannot_be_attested_by_another_key(node):
    key = new_key()
    assert node.attest("alice", key=key)[0] == 200
    node.next_epoch()
    assert node.attest("alice", BAD, key=new_key(), box="evil") == (400, "SIGNING_KEY_MISMATCH")
    assert node.weight("alice") is None
    assert node.pin("alice") == key.verify_key.encode().hex()


@pytest.mark.parametrize("signed", [False, True])
def test_miner_without_a_key_cannot_be_zeroed_by_a_failed_attestation(node, signed):
    assert node.attest("vintage-g4")[0] == 200
    node.next_epoch()
    for _ in range(3):
        assert node.attest("vintage-g4", BAD, key=new_key() if signed else None, box="evil")[0] == 200
    assert node.weight("vintage-g4") is None
    assert node.attest("vintage-g4")[0] == 200
    assert node.weight("vintage-g4") > 0


def test_stranger_cannot_claim_the_key_of_a_miner_that_attests_unsigned(node):
    assert node.attest("vintage-g4")[0] == 200
    assert node.attest("vintage-g4", key=new_key(), box="evil")[0] == 200
    assert node.pin("vintage-g4") is None
    assert node.attest("vintage-g4")[0] == 200  # owner is not locked out


def test_new_miner_that_signs_first_is_still_pinned(node):
    key = new_key()
    assert node.attest("newcomer", key=key)[0] == 200
    assert node.pin("newcomer") == key.verify_key.encode().hex()


def test_rtc_address_can_start_signing_later(node):
    key = new_key()
    miner = node.mod.address_from_pubkey(key.verify_key.encode().hex())
    assert node.attest(miner)[0] == 200
    assert node.attest(miner, key=key)[0] == 200
    assert node.pin(miner) == key.verify_key.encode().hex()


def test_new_miner_that_fails_is_still_enrolled_at_zero(node):
    assert node.attest("vm-farm", BAD)[0] == 200
    assert node.weight("vm-farm") == 0


def test_owner_that_provably_fails_is_still_enrolled_at_zero(node):
    key = new_key()
    assert node.attest("alice", key=key)[0] == 200
    node.next_epoch()
    assert node.attest("alice", BAD, key=key)[0] == 200
    assert node.weight("alice") == 0


def test_log_only_still_turns_enforcement_off(node, monkeypatch):
    monkeypatch.setenv("RTC_ATTEST_ENFORCE_MODE", "log_only")
    assert node.attest("alice", key=new_key())[0] == 200
    node.next_epoch()
    assert node.attest("alice", BAD, box="evil")[0] == 200
    assert node.weight("alice") is None  # the enrollment guard does not depend on the mode


def test_database_without_the_key_column_still_accepts_attestations(node):
    with sqlite3.connect(node.db) as conn:
        conn.execute("DROP TABLE miner_attest_recent")
        for stmt in EXTRA_SCHEMA:
            conn.execute(stmt)
    assert node.attest("alice", key=new_key())[0] == 200
    assert node.pin("alice") is not None


def test_unreadable_key_store_refuses_instead_of_guessing(node, monkeypatch):
    def broken(_miner):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(node.mod, "_attest_identity_state", broken)
    assert node.attest("alice") == (503, "IDENTITY_STATE_UNAVAILABLE")
