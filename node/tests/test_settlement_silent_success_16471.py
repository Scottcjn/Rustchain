#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Regression tests for #16471 silent-success / wrong-effect defects in node settlement & payout ledger."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
NODE_DIR = ROOT / "node"
for p in (str(ROOT), str(NODE_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import anti_double_mining as adm
import payout_ledger
import rewards_implementation_rip200 as rew
import sybil_guard


def test_adm_no_eligible_miners_rolls_back_sybil_escrow_rows(tmp_path: Path):
    """Defect 4: when settle_epoch_with_anti_double_mining returns ok=False (no_eligible_miners)
    on a shared connection, settle_epoch_rip200 must roll back instead of committing
    orphan sybil_review_escrow rows for an unsettled epoch."""
    db_path = str(tmp_path / "test_adm_rollback.db")
    adm.setup_test_scenario(db_path)
    with sqlite3.connect(db_path) as conn:
        sybil_guard.init_schema(conn)
        for m in ("miner-a1", "miner-a2", "miner-a3", "miner-b1", "miner-c1", "miner-c2"):
            conn.execute(
                "UPDATE miner_attest_recent SET fingerprint_passed = 0 WHERE miner = ?",
                (m,),
            )
            conn.execute("INSERT INTO epoch_enroll (epoch, miner_pk) VALUES (0, ?)", (m,))
        conn.execute("ALTER TABLE epoch_enroll ADD COLUMN weight REAL DEFAULT 2.5")
        conn.execute("UPDATE epoch_enroll SET weight = 2.5")
        conn.execute(
            "INSERT INTO miner_probation (miner, state, first_seen, last_seen, needs_review, review_reason, updated_at) "
            "VALUES (?, ?, 1700000000, 1700000000, 1, ?, 1700000000)",
            ("miner-b1", "grandfathered", "manual_review"),
        )
        conn.commit()

    res = rew.settle_epoch_rip200(db_path, epoch=0, enable_anti_double_mining=True)
    assert res["ok"] is False
    assert res["error"] == "no_eligible_miners"

    with sqlite3.connect(db_path) as conn:
        escrow_rows = conn.execute(
            "SELECT epoch, miner, would_be_weight_units FROM sybil_review_escrow"
        ).fetchall()
    assert escrow_rows == []


def test_payout_ledger_preserves_tx_hash_against_empty_string_and_updates_blank_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Defect 5c: payout_ledger must not erase a recorded tx_hash when tx_hash='' is passed
    on status advance, and must allow attaching tx_hash to an already-confirmed record whose
    tx_hash was blank."""
    db_path = str(tmp_path / "ledger.db")
    monkeypatch.setattr(payout_ledger, "DB_PATH", db_path)
    payout_ledger.init_payout_ledger_tables()

    rec_id = payout_ledger.ledger_create("16471", "cyzcz", "35", wallet_address="RTC" + "a" * 40)
    assert payout_ledger.ledger_update_status(rec_id, "pending", tx_hash="0xabc123", notes="queued")

    # Advancing to confirmed without resending tx_hash/notes must NOT erase "0xabc123"
    assert payout_ledger.ledger_update_status(rec_id, "confirmed")
    rec = payout_ledger.ledger_get(rec_id)
    assert rec["status"] == "confirmed"
    assert rec["tx_hash"] == "0xabc123"
    assert rec["notes"] == "queued"

    # If a record reached confirmed with blank tx_hash, re-updating confirmed with a real tx_hash attaches it
    rec_id2 = payout_ledger.ledger_create("16472", "cyzcz", "20", wallet_address="RTC" + "b" * 40)
    assert payout_ledger.ledger_update_status(rec_id2, "confirmed")
    assert payout_ledger.ledger_get(rec_id2)["tx_hash"] == ""
    assert payout_ledger.ledger_update_status(rec_id2, "confirmed", tx_hash="0xdef456", notes="late hash")
    rec2 = payout_ledger.ledger_get(rec_id2)
    assert rec2["tx_hash"] == "0xdef456"
    assert rec2["notes"] == "late hash"


@pytest.mark.parametrize("terminal_status", ["confirmed", "voided"])
def test_terminal_payout_ref_cannot_be_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, terminal_status: str
):
    monkeypatch.setattr(payout_ledger, "DB_PATH", str(tmp_path / "terminal.db"))
    payout_ledger.init_payout_ledger_tables()
    record_id = payout_ledger.ledger_create("16471", "test-contributor", "35")
    assert payout_ledger.ledger_update_status(record_id, terminal_status, tx_hash="0xoriginal", notes="audit")

    for reference in (None, "", "0xoriginal"):
        assert payout_ledger.ledger_update_status(record_id, terminal_status, tx_hash=reference)
        assert payout_ledger.ledger_get(record_id)["tx_hash"] == "0xoriginal"

    before = payout_ledger.ledger_get(record_id)
    with pytest.raises(payout_ledger.LedgerStateError, match="transaction reference"):
        payout_ledger.ledger_update_status(record_id, terminal_status, tx_hash="0xconflict", notes="must not persist")
    assert payout_ledger.ledger_get(record_id) == before


@pytest.mark.parametrize("empty_hash", [None, ""])
def test_terminal_payout_allows_first_reference(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, empty_hash):
    db_path = str(tmp_path / "first-reference.db")
    monkeypatch.setattr(payout_ledger, "DB_PATH", db_path)
    payout_ledger.init_payout_ledger_tables()
    record_id = payout_ledger.ledger_create("16471", "test-contributor", "35")
    assert payout_ledger.ledger_update_status(record_id, "confirmed")
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE payout_ledger SET tx_hash=? WHERE id=?", (empty_hash, record_id))
    assert payout_ledger.ledger_update_status(record_id, "confirmed", tx_hash="0xfirst")
    assert payout_ledger.ledger_get(record_id)["tx_hash"] == "0xfirst"


@pytest.mark.parametrize("terminal_status", ["confirmed", "voided"])
def test_terminal_payout_preserves_existing_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, terminal_status: str
):
    monkeypatch.setattr(payout_ledger, "DB_PATH", str(tmp_path / "terminal-notes.db"))
    payout_ledger.init_payout_ledger_tables()
    record_id = payout_ledger.ledger_create("16471", "test-contributor", "35")
    assert payout_ledger.ledger_update_status(record_id, terminal_status, notes="original audit")

    # Filling a missing reference must not overwrite an existing audit note.
    assert payout_ledger.ledger_update_status(
        record_id, terminal_status, tx_hash="0xfirst", notes="replacement"
    )
    for notes in (None, "", "original audit", "different audit"):
        assert payout_ledger.ledger_update_status(record_id, terminal_status, notes=notes)
        record = payout_ledger.ledger_get(record_id)
        assert record["status"] == terminal_status
        assert record["notes"] == "original audit"
        assert record["tx_hash"] == "0xfirst"


@pytest.mark.parametrize("terminal_status", ["confirmed", "voided"])
@pytest.mark.parametrize("empty_notes", [None, ""])
def test_terminal_payout_allows_first_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, terminal_status: str, empty_notes
):
    db_path = str(tmp_path / "first-notes.db")
    monkeypatch.setattr(payout_ledger, "DB_PATH", db_path)
    payout_ledger.init_payout_ledger_tables()
    record_id = payout_ledger.ledger_create("16471", "test-contributor", "35")
    assert payout_ledger.ledger_update_status(record_id, terminal_status, tx_hash="0xoriginal")
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE payout_ledger SET notes=? WHERE id=?", (empty_notes, record_id))

    for notes in (None, ""):
        assert payout_ledger.ledger_update_status(record_id, terminal_status, notes=notes)
        with sqlite3.connect(db_path) as conn:
            stored_notes = conn.execute(
                "SELECT notes FROM payout_ledger WHERE id=?", (record_id,)
            ).fetchone()[0]
            assert stored_notes == empty_notes

    assert payout_ledger.ledger_update_status(record_id, terminal_status, notes="first audit")
    assert payout_ledger.ledger_update_status(record_id, terminal_status, notes="replacement")
    record = payout_ledger.ledger_get(record_id)
    assert record["notes"] == "first audit"
    assert record["tx_hash"] == "0xoriginal"
