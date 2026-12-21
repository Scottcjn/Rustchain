#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Regression tests for bounty #2819:
1. Under UTXO_DUAL_WRITE=1, every output of a transfer (recipient and sender
   change) must be registered in account_mirror_boxes, matching the #8388
   account-ledger shadow contract and preventing cross-ledger double spends.
2. Self-transfer rejection applies only in dual-write mode; ordinary UTXO
   self-consolidation remains supported when dual-write is disabled.
3. A mirror provenance uniqueness conflict must return a coded error and roll
   back the UTXO, account balance, and ledger changes atomically.
4. mempool admission pins the server timestamp when the client omits it, and
   claim matching rejects missing or mismatched timestamps.
"""
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch

NODE_DIR = os.path.abspath(os.path.dirname(__file__))
if NODE_DIR not in sys.path:
    sys.path.insert(0, NODE_DIR)

try:
    from flask import Flask
except ImportError:
    flask_mod = types.ModuleType("flask")
    class _Req:
        args = {}
        headers = {}
        _json = None
        def get_json(self, silent=False):
            return self._json
    request = _Req()
    class _Resp:
        def __init__(self, data, status=200):
            self._data = data
            self.status_code = status
        def get_json(self):
            return self._data
    def jsonify(obj):
        return obj
    class Blueprint:
        def __init__(self, name, import_name, url_prefix=""):
            self.routes = {}
        def route(self, path, methods=("GET",)):
            def dec(fn):
                self.routes[path] = fn
                return fn
            return dec
    class Flask:
        def __init__(self, name):
            self.config = {}
            self.bp = None
        def register_blueprint(self, bp):
            self.bp = bp
        def test_client(self):
            app = self
            class _Client:
                def post(self, path, json=None):
                    request._json = json
                    fn = app.bp.routes["/transfer"]
                    res = fn()
                    if isinstance(res, tuple):
                        return _Resp(res[0], res[1])
                    return _Resp(res, 200)
                def get(self, path):
                    fn = app.bp.routes[path.replace("/utxo", "")]
                    res = fn()
                    if isinstance(res, tuple):
                        return _Resp(res[0], res[1])
                    return _Resp(res, 200)
            return _Client()
    flask_mod.Blueprint = Blueprint
    flask_mod.Flask = Flask
    flask_mod.request = request
    flask_mod.jsonify = jsonify
    sys.modules["flask"] = flask_mod

import utxo_db
import utxo_endpoints
from utxo_db import UtxoDB, UNIT
from utxo_endpoints import register_utxo_blueprint

SENDER = "RTC" + "a" * 40
RECIPIENT = "RTC" + "b" * 40


class TestBounty2819DualWriteChangeAndMempoolTimestamp(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("CREATE TABLE balances (miner_id TEXT PRIMARY KEY, amount_i64 INTEGER DEFAULT 0)")
            conn.execute("CREATE TABLE ledger (ts INTEGER, epoch INTEGER, miner_id TEXT, delta_i64 INTEGER, reason TEXT)")
            conn.commit()
        self.utxo_db = UtxoDB(self.db_path)
        self.utxo_db.init_tables()
        self.app = Flask(__name__)
        self.app.config["TESTING"] = True
        register_utxo_blueprint(
            self.app, self.utxo_db, self.db_path,
            verify_sig_fn=lambda pk, msg, sig: True,
            addr_from_pk_fn=lambda pk: SENDER,
            current_slot_fn=lambda: 42,
            dual_write=True,
        )
        self.client = self.app.test_client()

    def tearDown(self):
        try:
            os.unlink(self.db_path)
        except OSError:
            pass

    def _seed(self, address, rtc):
        self.utxo_db.apply_transaction({
            "tx_type": "mining_reward", "inputs": [],
            "outputs": [{"address": address, "value_nrtc": rtc * UNIT}],
            "timestamp": int(time.time()), "_allow_minting": True,
        }, block_height=1)
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO balances (miner_id, amount_i64) VALUES (?, ?)",
                (address, rtc * utxo_endpoints.ACCOUNT_UNIT),
            )
            conn.commit()

    def test_dual_write_registers_all_outputs_and_blocks_utxo_respend(self):
        self._seed(SENDER, 100)
        r1 = self.client.post("/utxo/transfer", json={
            "from_address": SENDER, "to_address": RECIPIENT,
            "amount_rtc": 10.0, "public_key": "aa" * 32, "signature": "bb" * 64, "nonce": 1,
        })
        self.assertEqual(r1.status_code, 200, r1.get_json())
        self.assertEqual(r1.get_json()["change_rtc"], 90.0)
        self.assertEqual(self.utxo_db.get_balance(SENDER), 90 * UNIT)
        self.assertEqual(self.utxo_db.get_balance(RECIPIENT), 10 * UNIT)

        with sqlite3.connect(self.db_path) as conn:
            transfer_tx_id = conn.execute(
                "SELECT tx_id FROM utxo_transactions WHERE tx_type='transfer'"
            ).fetchone()[0]
            rows = conn.execute(
                """SELECT b.owner_address, b.output_index, m.box_id
                   FROM utxo_boxes AS b
                   LEFT JOIN account_mirror_boxes AS m ON m.box_id = b.box_id
                   WHERE b.transaction_id = ?
                   ORDER BY b.output_index""",
                (transfer_tx_id,),
            ).fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual([(r[0], r[1]) for r in rows], [(RECIPIENT, 0), (SENDER, 1)])
        self.assertTrue(all(r[2] is not None for r in rows))

        # Mirrored change is not UTXO-spendable; it must move through the account
        # path, otherwise the same shadow value could be spent in both ledgers.
        r2 = self.client.post("/utxo/transfer", json={
            "from_address": SENDER, "to_address": RECIPIENT,
            "amount_rtc": 15.0, "public_key": "aa" * 32, "signature": "bb" * 64, "nonce": 2,
        })
        self.assertEqual(r2.status_code, 409, r2.get_json())
        self.assertEqual(r2.get_json().get("code"), "ACCOUNT_MIRROR_BOX_NOT_SPENDABLE")
        self.assertEqual(self.utxo_db.get_balance(SENDER), 90 * UNIT)
        self.assertEqual(self.utxo_db.get_balance(RECIPIENT), 10 * UNIT)

    def test_self_transfer_is_rejected_only_in_dual_write_mode(self):
        self._seed(SENDER, 100)
        rejected = self.client.post("/utxo/transfer", json={
            "from_address": SENDER, "to_address": SENDER,
            "amount_rtc": 10.0, "public_key": "aa" * 32, "signature": "bb" * 64, "nonce": 1,
        })
        self.assertEqual(rejected.status_code, 400, rejected.get_json())
        self.assertEqual(rejected.get_json().get("code"), "SELF_TRANSFER_NOT_ALLOWED")

        # Re-register a separate app with dual-write disabled: plain UTXO
        # self-consolidation is a supported operation and must remain available.
        plain_app = Flask(__name__ + "_plain_utxo")
        plain_app.config["TESTING"] = True
        register_utxo_blueprint(
            plain_app, self.utxo_db, self.db_path,
            verify_sig_fn=lambda pk, msg, sig: True,
            addr_from_pk_fn=lambda pk: SENDER,
            current_slot_fn=lambda: 42,
            dual_write=False,
        )
        plain_client = plain_app.test_client()
        accepted = plain_client.post("/utxo/transfer", json={
            "from_address": SENDER, "to_address": SENDER,
            "amount_rtc": 10.0, "public_key": "aa" * 32, "signature": "bb" * 64, "nonce": 1,
        })
        self.assertEqual(accepted.status_code, 200, accepted.get_json())
        self.assertEqual(self.utxo_db.get_balance(SENDER), 100 * UNIT)

    def test_mirror_integrity_error_returns_coded_response_and_rolls_back(self):
        self._seed(SENDER, 100)
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("""CREATE TRIGGER reject_mirror_insert
                BEFORE INSERT ON account_mirror_boxes
                BEGIN SELECT RAISE(ABORT, 'simulated mirror uniqueness failure'); END""")

        response = self.client.post("/utxo/transfer", json={
            "from_address": SENDER, "to_address": RECIPIENT,
            "amount_rtc": 10.0, "public_key": "aa" * 32, "signature": "bb" * 64, "nonce": 1,
        })
        self.assertEqual(response.status_code, 409, response.get_json())
        self.assertEqual(response.get_json().get("code"), "DUAL_WRITE_MIRROR_CONFLICT")
        self.assertEqual(self.utxo_db.get_balance(SENDER), 100 * UNIT)
        self.assertEqual(self.utxo_db.get_balance(RECIPIENT), 0)
        with sqlite3.connect(self.db_path) as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM utxo_transactions WHERE tx_type='transfer'"
            ).fetchone()[0], 0)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM ledger WHERE miner_id IN (?, ?) AND reason LIKE 'utxo_transfer_%'",
                (SENDER, RECIPIENT),
            ).fetchone()[0], 0)

    def test_mempool_pins_server_timestamp_and_rejects_missing_or_mismatched_apply(self):
        self._seed(SENDER, 50)
        box_id = self.utxo_db.get_unspent_for_address(SENDER)[0]["box_id"]
        admission_time = 1_700_000_000
        fee_nrtc = 1
        outputs = [{
            "address": RECIPIENT,
            "value_nrtc": 50 * UNIT - fee_nrtc,
            "tokens_json": "[]",
            "registers_json": "{}",
        }]
        identity = {
            "tx_type": "transfer",
            "inputs": [box_id],
            "data_inputs": [],
            "outputs": outputs,
            "fee_nrtc": fee_nrtc,
            "timestamp": admission_time,
            "block_height": 2,
        }
        canonical_tx_id = hashlib.sha256(
            json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        tx_without_timestamp = {
            "tx_id": canonical_tx_id,
            "tx_type": "transfer",
            "inputs": [{"box_id": box_id, "spending_proof": "test-fixture-proof"}],
            "outputs": outputs,
            "fee_nrtc": fee_nrtc,
        }

        with patch.object(utxo_db.time, "time", return_value=admission_time):
            self.assertTrue(self.utxo_db.mempool_add(tx_without_timestamp))

        with sqlite3.connect(self.db_path) as conn:
            raw = conn.execute(
                "SELECT tx_data_json FROM utxo_mempool WHERE tx_id = ?",
                (canonical_tx_id,),
            ).fetchone()[0]
        pinned_tx = json.loads(raw)
        self.assertEqual(pinned_tx["timestamp"], admission_time)

        # A later node clock must not silently substitute a new timestamp.
        with patch.object(utxo_db.time, "time", return_value=admission_time + 100):
            self.assertFalse(
                self.utxo_db.apply_transaction(tx_without_timestamp, block_height=2),
                "applying the original timestamp-less request must fail closed",
            )
            self.assertTrue(
                self.utxo_db.apply_transaction(pinned_tx, block_height=2),
                "the exact server-pinned mempool payload must apply",
            )

        with sqlite3.connect(self.db_path) as conn:
            applied = conn.execute(
                "SELECT timestamp FROM utxo_transactions WHERE tx_id = ?",
                (canonical_tx_id,),
            ).fetchone()
        self.assertIsNotNone(applied)
        self.assertEqual(applied[0], admission_time)
        self.assertEqual(self.utxo_db.get_balance(RECIPIENT), 50 * UNIT - fee_nrtc)



if __name__ == "__main__":
    unittest.main()
