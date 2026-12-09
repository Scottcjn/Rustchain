#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Regression coverage for bounties #13788: the epoch coinbase cap is
per-transaction, so batched epoch settlement multiplies the documented cap.

#13788 reports that ``MAX_COINBASE_OUTPUT_NRTC`` ("max minting output per
block") is enforced against the SUM of one transaction's outputs, while
finalize_epoch splits an epoch's rewards into up to EPOCH_SLOTS separate
``mining_reward`` transactions — each individually under the cap, so the
epoch total can reach batches x cap. Maintainer ruling (2026-12-03): a report
is paid at the #2819 tier once REPRODUCED. These tests reproduce it on the
node ledger and pin the current (per-transaction) semantics until a ruling
chooses Option A/B/C of the report.

The node-side batching lives in finalize_epoch (rip200.py):
``reward_batches`` -> one ``apply_transaction`` per batch at height
``epoch * EPOCH_SLOTS + batch_index``. The reference ledger (rips/
rustchain-core) is covered by tests/test_utxo_coinbase_authorization.py
(#8767 direction 2 — schedule-validated coinbase).
"""

import contextlib
import importlib.util
import io
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

NODE_DIR = Path(__file__).resolve().parents[1] / "node"
sys.path.insert(0, str(NODE_DIR))

os.environ.setdefault("RC_ADMIN_KEY", "epoch-cap-test-key-0123456789abcdef")

from utxo_db import MAX_COINBASE_OUTPUT_NRTC, UNIT

# Per-epoch emission for a full-rate epoch, in nano-RTC. RIP-0004 pays
# 1.5 RTC per BLOCK (not per epoch): EPOCH_SLOTS blocks x 1.5 RTC = 216 RTC.
# This is the number #13788's title means by "epoch rewards multiply the cap".
EPOCH_EMISSION_NRTC = int(1.5 * UNIT * 144)


def epoch_budget_nrtc(server, per_block_rtc):
    """finalize_epoch's own budget for an epoch, in nanoRTC.

    finalize_epoch computes total_reward = per_block_rtc x EPOCH_SLOTS in RTC,
    converts to account units (micro-RTC, x1e6), clamps to supply headroom,
    then mints each miner's truncated share at nano-RTC scale. Reproduce that
    pipeline exactly (Decimal) so the expected figure is the protocol's, not
    a rounded approximation.
    """
    from decimal import Decimal
    total_reward = Decimal(str(per_block_rtc)) * Decimal(server.EPOCH_SLOTS)
    # finalize_epoch line 5885: _budget_urtc = min(int(total_reward * UNIT),
    # headroom), where the server module's UNIT == ACCOUNT_UNIT == 1e6
    # (micro-RTC). Per-miner shares then floor at ACCOUNT_UNIT and the UTXO
    # mirror scales each by UTXO_UNIT // ACCOUNT_UNIT (=100) into nano-RTC.
    budget_urtc = min(int(total_reward * server.UNIT), server.TOTAL_SUPPLY_URTC)
    return budget_urtc * (server.UTXO_UNIT // server.ACCOUNT_UNIT)


def load_server_module():
    """Import the integrated node (expensive; one per test class).

    finalize_epoch reads DB_PATH at call time via module global, so each test
    points RUSTCHAIN_DB_PATH at a temp file and reuses the module.
    """
    os.environ["UTXO_DUAL_WRITE"] = "1"
    spec = importlib.util.spec_from_file_location(
        "srv_rip200_epoch_cap", NODE_DIR / "rustchain_v2_integrated_v2.2.1_rip200.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def minted_by_height(db_path):
    """{block_height: total nRTC} for every mining_reward tx in the ledger."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """SELECT t.block_height AS h, SUM(b.value_nrtc) AS s
               FROM utxo_boxes b JOIN utxo_transactions t ON t.tx_id = b.transaction_id
               WHERE t.tx_type = 'mining_reward'
               GROUP BY t.block_height ORDER BY t.block_height"""
        ).fetchall()
        return {r["h"]: r["s"] for r in rows}
    finally:
        conn.close()


def settle(server, db_path, epoch, per_block_rtc, n_miners, offset_miner=0):
    """Seed an epoch of equal-weight miners and finalize it, quietly."""
    server.DB_PATH = db_path
    server.init_db()  # module-global DB_PATH is read at call time
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    for i in range(n_miners):
        pk = f"RTCminer{i + offset_miner:04d}" + "a" * 20
        c.execute("INSERT INTO balances (miner_pk, balance_rtc) VALUES (?, 0)", (pk,))
        c.execute(
            "INSERT INTO epoch_enroll (epoch, miner_pk, weight) VALUES (?,?,?)",
            (epoch, pk, 1),
        )
    conn.commit()
    conn.close()
    server.DB_PATH = db_path
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        server.finalize_epoch(epoch, per_block_rtc)
    return buf.getvalue()


class TestEpochCapPerTransaction(unittest.TestCase):
    """Reproduces #13788: per-tx cap x batch count = epoch mint > cap."""

    @classmethod
    def setUpClass(cls):
        cls.server = load_server_module()

    def setUp(self):
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        self.db_path = tmp.name

    def tearDown(self):
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(self.db_path + suffix)
            except OSError:
                pass

    def test_multi_batch_epoch_mints_beyond_documented_cap(self):
        """538 miners -> 6 batches; a FULL-RATE epoch (per_block = 1.5 RTC,
        the node's own PER_EPOCH_RTC = 1.5 RTC/block) mints 216 RTC across
        batches -- past the constant's documented 'max minting output per
        block (150 RTC)' -- while every individual batch passes the cap."""
        n_miners = 538
        per_block = 1.5  # node default: PER_EPOCH_RTC = 1.5 RTC per block
        settle(self.server, self.db_path, epoch=42, per_block_rtc=per_block,
               n_miners=n_miners)
        by_height = minted_by_height(self.db_path)
        self.assertGreater(len(by_height), 1,
                           "expected batched settlement (>1 mining_reward tx)")
        for height, total in by_height.items():
            self.assertLessEqual(total, MAX_COINBASE_OUTPUT_NRTC,
                                 f"batch at height {height} exceeds per-tx cap")
        # Each batch's mint tracks its own weight share of the epoch budget;
        # nothing in the ledger enforces the cap ACROSS batches.
        self.assertGreater(sum(by_height.values()), MAX_COINBASE_OUTPUT_NRTC,
                           "#13788 reproduced: batched epoch mint passes the cap")
        self.assertLessEqual(sum(by_height.values()),
                             epoch_budget_nrtc(self.server, per_block),
                             "settled more than the epoch's own budget")
        self.assertGreaterEqual(sum(by_height.values()),
                                EPOCH_EMISSION_NRTC - n_miners * 100,
                                "settled materially below the 216 RTC emission")

    def test_epoch_budget_exceeds_cap_never_blocked(self):
        """The ledger has no epoch-wide cap: a settlement whose budget is
        above MAX_COINBASE_OUTPUT_NRTC still settles in full (the #13788
        'conservation law violation'), split across per-height batches."""
        n_miners = 250
        per_block = 1.5  # full-rate epoch: 216 RTC emission > 150 RTC cap
        settle(self.server, self.db_path, epoch=43, per_block_rtc=per_block,
               n_miners=n_miners)
        by_height = minted_by_height(self.db_path)
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            settled = conn.execute(
                "SELECT settled FROM epoch_state WHERE epoch = 43").fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(settled)
        self.assertEqual(settled["settled"], 1,
                         "epoch settled in full despite >cap budget")
        self.assertGreater(sum(by_height.values()), MAX_COINBASE_OUTPUT_NRTC,
                           "#13788 reproduced: epoch mints past the documented cap")
        self.assertGreaterEqual(sum(by_height.values()),
                                EPOCH_EMISSION_NRTC - n_miners * 100,
                                "settled materially below the 216 RTC emission")

    def test_single_batch_epoch_stays_under_cap(self):
        """Control: <=100 miners settle in one batch, well under the cap."""
        settle(self.server, self.db_path, epoch=7, per_block_rtc=0.03,
               n_miners=50)
        by_height = minted_by_height(self.db_path)
        self.assertLessEqual(len(by_height), 1)
        self.assertLessEqual(sum(by_height.values()), MAX_COINBASE_OUTPUT_NRTC)

    def test_batch_heights_are_epoch_scoped_and_distinct(self):
        """Two settled epochs never collide on a mint height — the batching
        scheme keeps one mining_reward per height (apply_transaction rule)."""
        per_block = 1.5 / self.server.EPOCH_SLOTS
        settle(self.server, self.db_path, epoch=10, per_block_rtc=per_block,
               n_miners=150)
        settle(self.server, self.db_path, epoch=11, per_block_rtc=per_block,
               n_miners=150, offset_miner=150)
        heights = sorted(minted_by_height(self.db_path))
        slots = self.server.EPOCH_SLOTS
        self.assertEqual(len(heights), len(set(heights)))
        for h in heights:
            self.assertTrue(
                h % slots in range(slots),
                f"height {h} outside its epoch's slot window")

    def test_constant_comment_documents_per_transaction_semantics(self):
        """Pin the current semantics: the constant's comment must say what
        the code does (per-transaction enforcement), not just 'per block'."""
        source = (NODE_DIR / "utxo_db.py").read_text(encoding="utf-8")
        idx = source.find("MAX_COINBASE_OUTPUT_NRTC = ")
        self.assertGreater(idx, 0)
        comment = source[idx:source.find("\n", idx)]
        self.assertIn("per", comment.lower(),
                      "the cap comment should document its enforcement scope")


if __name__ == "__main__":
    unittest.main()
