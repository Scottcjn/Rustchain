# SPDX-License-Identifier: MIT
"""Reproduction tests for bounties #13784 and #13791 (UTXO-BUG pair).

#13784 — mempool_add() timestamp-validation early exit held the
``BEGIN IMMEDIATE`` write lock until ``conn.close()``.  main carries the
fix (a manage_tx-guarded ROLLBACK on that path, added by the #2867 C1
sweep); pinned here two ways: a rejected bad-timestamp tx leaves no
mempool residue and the next admission succeeds, and — with the
connection close genuinely deferred — the write lock is released before
``mempool_add`` returns, so a second connection's ``BEGIN IMMEDIATE``
does not hit ``database is locked``.

#13791 — coin_select()'s largest-first >20-input cap: the cap's
``else: return [], 0`` branch IS reachable (the report's "25 equal
UTXOs" recipe forces it: 20 of 25 equal UTXOs cover less than the
target, the desc pass needs the 21st, and the top-20 total is short).
The ``if capped_total >= target_nrtc`` branch is the unreachable one:
a desc pass that needed more than 20 inputs has a top-20 total below
the target by construction.  Sub-dust change (< DUST_THRESHOLD) is
absorbed into the fee on every path.

Per #2819 ("a report is paid at the tier only once it is reproduced"),
both bug reports stay open awaiting a reproduction; the closed-unmerged
fix PRs (#7333/#7337) never landed on main, but the #2867 C1 sweep
carried the #13784 fix, so the lock test pins the CURRENT behaviour.
"""

import os
import sqlite3
import tempfile
import unittest

from node.utxo_db import DUST_THRESHOLD, UtxoDB, coin_select

UNIT = 100_000_000  # 1 RTC = 100_000_000 nanoRTC (node/utxo_db.py)


def make_db(tmp_dir, name="utxo.db"):
    db = UtxoDB(os.path.join(tmp_dir.name, name))
    db.init_tables()
    return db


def add_box(db, box_id, value_nrtc, addr="rt1addr", height=1):
    db.add_box({
        "box_id": box_id,
        "value_nrtc": value_nrtc,
        "proposition": addr,
        "owner_address": addr,
        "creation_height": height,
        "transaction_id": "tx_gen_" + box_id,
        "output_index": 0,
    })


def transfer_tx(tx_id, box_id, out_value, fee=UNIT, timestamp=None):
    tx = {
        "tx_id": tx_id,
        "inputs": [{"box_id": box_id}],
        "outputs": [{"address": "rt1out", "value_nrtc": out_value}],
        "fee_nrtc": fee,
    }
    if timestamp is not None:
        tx["timestamp"] = timestamp
    return tx


class _DeferredCloseConn:
    """Proxy whose close() is deferred into a sink list.

    ``mempool_add`` runs ``finally: conn.close()`` synchronously, so a
    test cannot otherwise observe the state between "return False" and
    the close — exactly the window the missing ROLLBACK left the write
    lock in.  The proxy captures each real connection instead of closing
    it; every other attribute passes through to the real connection.
    """

    def __init__(self, conn, sink):
        self._real = conn
        self._sink = sink

    def close(self):
        self._sink.append(self._real)

    def __getattr__(self, name):
        return getattr(self._real, name)


class Test13784MempoolTimestampLockLeak(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = make_db(self.tmp)
        add_box(self.db, "box_good", 10 * UNIT)

    def tearDown(self):
        self.tmp.cleanup()

    def test_bad_timestamp_leaves_no_mempool_residue_and_next_admission_succeeds(self):
        """Rejected bad-timestamp tx: False, no utxo_mempool row, no input
        claims, no open transaction — and the very next valid admission
        succeeds."""
        bad = transfer_tx("tx_bad_ts", "box_good", 9 * UNIT,
                          timestamp="not-an-int")
        self.assertFalse(self.db.mempool_add(bad))

        conn = self.db._conn()
        try:
            rows = conn.execute("SELECT tx_id FROM utxo_mempool").fetchall()
            claims = conn.execute("SELECT box_id FROM utxo_mempool_inputs").fetchall()
            in_transaction = conn.in_transaction
        finally:
            conn.close()
        self.assertEqual([r["tx_id"] for r in rows], [])
        self.assertEqual([r["box_id"] for r in claims], [])
        self.assertFalse(in_transaction)

        good = transfer_tx("tx_good", "box_good", 9 * UNIT)
        self.assertTrue(self.db.mempool_add(good),
                        "valid admission right after a bad-timestamp rejection")

    def test_timestamp_rejection_releases_the_write_lock_before_conn_close(self):
        """#13784 pin: the timestamp path's ROLLBACK releases the
        ``BEGIN IMMEDIATE`` lock BEFORE the function returns, so a
        deferred ``conn.close()`` does not hold the write lock — a second
        connection's ``BEGIN IMMEDIATE`` runs immediately.  Remove the
        ROLLBACK from the timestamp path and the probe below sees
        'database is locked': the pre-fix DoS the report described."""
        real_conn = self.db._conn
        deferred = []

        def late_close_conn():
            return _DeferredCloseConn(real_conn(), deferred)

        self.db._conn = late_close_conn
        try:
            bad = transfer_tx("tx_bad_ts2", "box_good", 9 * UNIT,
                              timestamp=-5)
            self.assertFalse(self.db.mempool_add(bad))

            probe = real_conn()
            try:
                probe.execute("BEGIN IMMEDIATE")
                probe.execute("COMMIT")
                locked = False
            except sqlite3.OperationalError as exc:
                self.assertIn("locked", str(exc).lower())
                locked = True
            finally:
                probe.close()

            self.assertFalse(
                locked,
                "the timestamp rejection must ROLLBACK before returning; "
                "with the close deferred the write lock would still be held")
        finally:
            self.db._conn = real_conn
            for conn in deferred:
                conn.close()


class Test13791CoinSelectDustAbsorption(unittest.TestCase):
    def test_largest_first_phase_restarts_and_stays_within_20(self):
        """50 distinct UTXOs of 0.1..5.0 RTC, target 25.0000007 RTC.

        Phase 1 (smallest-first) needs all 50 inputs (sum 127.5 RTC) ->
        restarts largest-first.  The desc prefix crosses the target at
        its 6th input (5.0+4.9+4.8+4.7+4.6 = 24.0 < target; +4.5 = 28.5
        >= target), so phase 2 stops at 6 inputs — under the 20 cap —
        and the 3.4999993 RTC change is returned, not absorbed (far
        above DUST_THRESHOLD)."""
        utxos = [{"box_id": f"b{i}", "value_nrtc": (i + 1) * UNIT // 10}
                 for i in range(50)]
        selected, change = coin_select(utxos, 25 * UNIT + 7)
        # largest-first prefix reaches the target with <= 20 inputs.
        self.assertLessEqual(len(selected), 20)
        self.assertGreaterEqual(sum(u["value_nrtc"] for u in selected),
                                25 * UNIT + 7)
        self.assertGreaterEqual(change, 0)

    def test_cap_forces_twentieth_largest_and_overshoot_is_returned_as_change(self):
        """Force the >20 cap on a 21-UTXO set: 20 x 1.2 RTC + 1 x 0.5 RTC.

        Case 1 — target 23.5 RTC: phase 1 (smallest-first) takes S0
        (0.5) then 20 x 1.2 = 24.5 RTC at 21 inputs, exceeding 20, so
        phase 2 restarts largest-first.  The desc prefix crosses the
        target at its 20th input (24.0 >= 23.5): exactly 20 selected,
        the cap branch is not even taken, and the 0.5 RTC overshoot is
        returned as change.

        Case 2 — target 24.0000001 RTC (just past the 20-UTXO desc
        prefix total of 24.0): the desc pass needs the 21st input, so
        the cap fires with capped_total = 24.0 < target and returns
        ``[], 0`` — the reachable ``else`` branch.  Case 3 pins the
        report's own "25 equal UTXOs" recipe the same way.
        """
        utxos = ([{"box_id": f"L{i}", "value_nrtc": 12 * UNIT // 10}
                  for i in range(20)]
                 + [{"box_id": "S0", "value_nrtc": UNIT // 2}])
        selected, change = coin_select(utxos, 235 * UNIT // 10)
        self.assertEqual(len(selected), 20)
        self.assertEqual(sum(u["value_nrtc"] for u in selected), 24 * UNIT)
        self.assertEqual(change, UNIT // 2)

        # Target just past the 20-UTXO desc prefix (24.0): the desc pass
        # needs the 21st input, the cap fires, capped_total = 24.0 <
        # target -> the else branch returns empty.
        selected2, change2 = coin_select(utxos, 24 * UNIT + 1)
        self.assertEqual(selected2, [])
        self.assertEqual(change2, 0)

        # The report's "25 equal UTXOs" recipe: 20 of 25 equal 1 RTC
        # UTXOs cover 20 RTC < 21 RTC target, so the desc pass needs the
        # 21st and the cap fires with capped_total = 20 RTC < target.
        equal = [{"box_id": f"e{i}", "value_nrtc": UNIT} for i in range(25)]
        selected3, change3 = coin_select(equal, 21 * UNIT)
        self.assertEqual(selected3, [])
        self.assertEqual(change3, 0)

    def test_cap_change_sub_dust_absorbed_as_fee(self):
        """25 equal UTXOs of 1 RTC, target 20 RTC - 1 nRTC.

        20 inputs cover the target exactly (20 RTC >= 20 RTC - 1 nRTC),
        so no phase 2 restart happens; the 1 nRTC of change is below
        DUST_THRESHOLD (1000 nRTC) and is absorbed into the fee — the
        selection reports change 0 while the caller paid 1 nRTC."""
        utxos = [{"box_id": f"e{i}", "value_nrtc": UNIT} for i in range(25)]
        selected, change = coin_select(utxos, 20 * UNIT - 1)
        self.assertEqual(len(selected), 20)
        self.assertEqual(change, 0)

    def test_change_at_dust_boundary_is_kept_and_below_is_absorbed(self):
        """DUST_THRESHOLD boundary on a non-cap path (120 small UTXOs,
        no phase 2): change == DUST_THRESHOLD survives; one nanoRTC less
        is absorbed into fee."""
        utxos = [{"box_id": f"d{i}", "value_nrtc": 100_000} for i in range(120)]
        target = 3 * 100_000 - DUST_THRESHOLD
        selected, change = coin_select(utxos, target)
        self.assertEqual(change, DUST_THRESHOLD)
        self.assertLessEqual(len(selected), 21)
        selected, change = coin_select(utxos, target + 1)
        self.assertEqual(change, 0)


if __name__ == "__main__":
    unittest.main()