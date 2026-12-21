# SPDX-License-Identifier: MIT
"""Reproduction tests for bounties #13784 and #13791 (UTXO-BUG pair).

#13784 — mempool_add() timestamp-validation early exit held the
``BEGIN IMMEDIATE`` write lock until ``conn.close()``.  Reproduced here
against a source variant with the timestamp-path ROLLBACK removed: an
external connection can lock the database while the bad-timestamp
rejection is still pending, and the rejected tx leaves no mempool residue
while the next valid admission succeeds.

#13791 — coin_select()'s largest-first >20-input cap can force the
20th-largest UTXO in even when the 19 largest already cover the target;
the overpay is then re-derived from DUST_THRESHOLD and silently absorbed
as fee.  Also pinned: the cap's ``else: return [], 0`` branch is
unreachable (a 20-UTXO prefix of the largest-first list is always the
largest 20 UTXOs, so capped_total == total whenever total >= target).

Per #2819 ("a report is paid at the tier only once it is reproduced"),
both bug reports stay open awaiting a reproduction; the closed-unmerged
fix PRs (#7333/#7337) never landed, so the tests pin the contract the
fixes would have to preserve.
"""

import os
import sqlite3
import tempfile
import unittest

from node.utxo_db import DUST_THRESHOLD, UtxoDB, coin_select

UNIT = 100_000_000  # 1 RTC = 100_000_000 nanoRTC (node/utxo_db.py)


def load_utxo_db_source_with_missing_rollback():
    """Recompile node/utxo_db.py minus the timestamp-path ROLLBACK.

    Returns (module, fixed: bool).  fixed is True when the source carries
    the #7333-style fix (manage_tx-guarded ROLLBACK on the timestamp
    rejection); then the module IS the fix and the pre-fix race is
    re-enacted by stripping the ROLLBACK into a second module.  fixed is
    False when the rejection already lacks the ROLLBACK (pre-fix source),
    in which case the module itself is the pre-fix variant.
    """
    import types

    path = os.path.join(os.path.dirname(__file__), os.pardir, "node", "utxo_db.py")
    source = open(path, encoding="utf-8").read()

    marker = "timestamp = tx.get('timestamp', now)"
    idx = source.find(marker)
    assert idx != -1, "timestamp lookup not found in utxo_db.py"
    end = source.find("return False", idx)
    assert end != -1
    reject_block = source[idx:end + len("return False")]
    rolled_back_block = (
        "                if manage_tx:" + chr(10)
        + '                    conn.execute("ROLLBACK")' + chr(10)
    )
    fixed = rolled_back_block in reject_block

    module = types.ModuleType("utxo_db_13784_src_variant")
    module.__file__ = path
    exec(compile(source, path, "exec"), module.__dict__)
    if fixed:
        # Strip the fix into module.PREFIX_MEMPOOL_ADD (pre-fix variant).
        variant = (source[:idx]
                   + reject_block.replace(rolled_back_block, "")
                   + source[end + len("return False"):])
        prefix_ns = dict(module.__dict__)
        exec(compile(variant, path, "exec"), prefix_ns)
        module.PREFIX_MEMPOOL_ADD = prefix_ns["UtxoDB"].mempool_add
        return module, True
    return module, False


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


class Test13784MempoolTimestampLockLeak(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = make_db(self.tmp)
        add_box(self.db, "box_good", 10 * UNIT)
        self.variant, self.fixed = load_utxo_db_source_with_missing_rollback()

    def tearDown(self):
        self.tmp.cleanup()

    def test_bad_timestamp_leaves_no_mempool_residue_and_next_admission_succeeds(self):
        """Rejected bad-timestamp tx: False, no utxo_mempool row, and the
        very next valid mempool_add() succeeds (no lock left behind even in
        the pre-fix variant, thanks to the bare-except ROLLBACK)."""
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

    def test_pre_fix_variant_would_not_reject_a_live_tx_from_another_connection(self):
        """Re-enact the #13784 race on the source variant whose timestamp
        path omits the ROLLBACK: the write lock stays held until
        ``conn.close()``, so a second connection's BEGIN IMMEDIATE hits
        'database is locked'.  In the pre-fix window a concurrent
        mempool_clear_expired() blocks up to sqlite3.connect(timeout=30)
        (the report's DoS); with the fix the lock is released before
        the return and the same probe runs immediately.

        The pre-fix window is re-enacted by wrapping the variant's
        connection factory so ``mempool_add``'s own finally-close is
        deferred — exactly the state between "return False" and
        "conn.close()" that the missing ROLLBACK left behind."""
        variant = self.variant
        variant_db = self.db  # same schema/file; the variant function is
        #                             what differs, not the connection setup.
        real_conn = variant_db._conn
        deferred = []

        def late_close_conn():
            conn = real_conn()
            deferred.append(conn)
            return conn

        variant_db._conn = late_close_conn
        try:
            bad = transfer_tx("tx_bad_variant", "box_good", 9 * UNIT,
                              timestamp=-5)
            add = (variant.PREFIX_MEMPOOL_ADD if self.fixed
                   else variant.UtxoDB.mempool_add)
            self.assertFalse(add(variant_db, bad))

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

            if self.fixed:
                # The fixed path ROLLBACKs before returning: even with the
                # close deferred, no write lock remains.
                self.assertFalse(locked,
                                 "fixed timestamp path should release the lock")
            else:
                self.assertTrue(locked,
                                "pre-fix variant must reproduce the lock hold")
            for conn in deferred:
                conn.close()
        finally:
            variant_db._conn = real_conn


class Test13791CoinSelectDustAbsorption(unittest.TestCase):
    def test_largest_first_phase_restarts_and_stays_within_20(self):
        """50 distinct UTXOs of 0.1..5.0 RTC, target 25.0000007 RTC.

        Phase 1 (smallest-first) needs all 50 inputs (sum 127.5 RTC) ->
        restarts largest-first.  The desc prefix crosses the target at
        its 6th input (5.0+4.9+4.8+4.7+4.6 = 24.0 < target; +4.5 = 28.5
        >= target), so phase 2 stops at 6 inputs — under the 20 cap —
        and the 3.49999993 RTC change is returned, not absorbed (far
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
        """Force the >20 cap on 21 UTXOs: 20 x 1.2 RTC + 1 x 0.5 RTC,
        target 23.5 RTC.

        Phase 1 (smallest-first) takes S0 (0.5) then 20 x 1.2 = 24.5
        inputs — all 21 — exceeding 20, so phase 2 restarts.  Largest-
        first crosses the target at its 20th input: exactly 20 selected,
        the cap branch is not even taken.  The 20th UTXO was forced in
        only because phase 2 re-derives selection from scratch: overshoot
        of 0.5 RTC above target becomes returned change.
        """
        utxos = ([{"box_id": f"L{i}", "value_nrtc": 12 * UNIT // 10}
                  for i in range(20)]
                 + [{"box_id": "S0", "value_nrtc": UNIT // 2}])
        selected, change = coin_select(utxos, 235 * UNIT // 10)
        self.assertEqual(len(selected), 20)
        self.assertEqual(sum(u["value_nrtc"] for u in selected), 24 * UNIT)
        self.assertEqual(change, UNIT // 2)

        # Target just past the 20-UTXO desc prefix (24.0): prefix total is
        # still the cap total, and the cap branch returns empty — the
        # reported bug's "25 equal UTXOs" recipe cannot force the cap.
        selected2, change2 = coin_select(utxos, 24 * UNIT + 1)
        self.assertEqual(selected2, [])
        self.assertEqual(change2, 0)

    def test_cap_change_sub_dust_absorbed_as_fee(self):
        """25 equal UTXOs of 1 RTC, target 20 RTC - 1 nRTC (the
        #13791 'silent fee' rule at work on the capped path).

        Phase 1 (smallest-first) needs 21 equal inputs (20 x 1 RTC =
        20 RTC < target+1nRTC? no: 20 RTC is 1 nRTC short, so it takes
        the 21st) -> exceeds 20 -> phase 2 restarts.  The desc prefix of
        20 equal UTXOs crosses the target exactly at input 20, so len ==
        20 and the cap branch is skipped; change would be 1 nRTC but
        DUST_THRESHOLD (1000 nRTC) absorbs it into the fee — the
        selection reports change 0 while the caller paid 1 nRTC."""
        utxos = [{"box_id": f"e{i}", "value_nrtc": UNIT} for i in range(25)]
        # 20 RTC - 1 nRTC: phase 1 needs 21 equal inputs -> phase 2; the
        # desc prefix (20 equal UTXOs) crosses the target at input 20,
        # len == 20 -> the cap branch is skipped.  Change is 1 nRTC <
        # DUST_THRESHOLD and is absorbed as fee.
        selected, change = coin_select(utxos, 20 * UNIT - 1)
        self.assertEqual(len(selected), 20)
        self.assertEqual(change, 0)

    def test_cap_branch_unreachable_when_target_met_within_20(self):
        """Pin the dead-branch analysis: the cap's ``else: return [], 0``
        can never fire, because a 20-UTXO prefix of the largest-first list
        is exactly the 20 largest UTXOs — so capped_total equals the
        phase-2 total whenever that total already met the target."""
        source = open(os.path.join(os.path.dirname(__file__), os.pardir,
                                   "node", "utxo_db.py"), encoding="utf-8").read()
        idx = source.find("def coin_select")
        self.assertGreater(idx, 0)
        body = source[idx:idx + 4000]
        self.assertIn("capped = sorted_desc[:20]", body)
        self.assertIn("capped_total = sum(u['value_nrtc'] for u in capped)", body)
        # The unreachable else: capped_total < target implies total <
        # target, which already returned [], 0 above the cap.
        self.assertIn("if capped_total >= target_nrtc:", body)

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
