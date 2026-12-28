# SPDX-License-Identifier: MIT
"""Nonce binding & replay prevention tests (bounty #18).

Covers the acceptance scenarios from
https://github.com/Scottcjn/rustchain-bounties/issues/18:

  * duplicate nonce from the same miner -> rejected with a distinct error
  * same nonce from a DIFFERENT miner -> allowed (per-miner keying)
  * stale nonce (time travel via monkeypatched time.time) -> stale error
  * fresh nonce after the window expired -> accepted again (prune dropped it)
  * replay of the SAME accepted payload twice -> second rejected
  * challenge echo: server-issued challenge recorded, wrong echoed nonce rejected
  * 1000 mixed inserts stay bounded after time jumps (no unbounded growth)
  * client-timestamp freshness (±window/2): too old / too new / in-window
  * prune() drops entries older than 2*window, keeps live ones
"""

import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from attestation.nonce_store import (  # noqa: E402
    CHALLENGE_INVALID,
    NONCE_FRESHNESS_SECONDS,
    NonceStore,
    nonce_check,
    nonce_check_and_record,
    nonce_check_timestamp,
    nonce_consume_challenge,
    nonce_record,
    nonce_record_challenge,
    nonce_store_prune,
    nonce_store_reset,
    nonce_store_size,
)


@pytest.fixture(autouse=True)
def _clean_default_store():
    """Reset the module-level default store around every test."""
    nonce_store_reset()
    yield
    nonce_store_reset()


def _store(clock_values=None):
    """Store with a controllable clock: list pop or callable."""
    if clock_values is None:
        clock_values = []
    it = iter(clock_values)

    def clock():
        try:
            return next(it)
        except StopIteration:
            return time.time()

    return NonceStore(clock=clock), clock


# ---------------------------------------------------------------------------
# 1. Duplicate nonce, same miner -> distinct 409 "nonce already used"
# ---------------------------------------------------------------------------

def test_duplicate_nonce_same_miner_rejected_distinct_error():
    store, _ = _store([1000.0, 1000.0])
    dec1 = store.check_and_record("minerA", "n-1", now=1000.0)
    assert dec1.ok is True
    dec2 = store.check_and_record("minerA", "n-1", now=1000.0)
    assert dec2.ok is False
    assert dec2.error == "nonce already used"
    assert dec2.code == "NONCE_ALREADY_USED"
    assert dec2.http_status == 409


# ---------------------------------------------------------------------------
# 2. Same nonce, different miner -> allowed (per-miner keying)
# ---------------------------------------------------------------------------

def test_same_nonce_different_miner_allowed():
    store, _ = _store([1000.0, 1000.0])
    dec1 = store.check_and_record("minerA", "shared-nonce", now=1000.0)
    dec2 = store.check_and_record("minerB", "shared-nonce", now=1000.0)
    assert dec1.ok is True
    assert dec2.ok is True


# ---------------------------------------------------------------------------
# 3. Stale nonce (time travel) -> "stale nonce" 400
# ---------------------------------------------------------------------------

def test_stale_nonce_after_window_rejected():
    window = NONCE_FRESHNESS_SECONDS
    store, _ = _store([1000.0, 1000.0 + window + 1])
    assert store.check_and_record("minerA", "n-stale", now=1000.0).ok is True
    dec = store.check_and_record("minerA", "n-stale", now=1000.0 + window + 1)
    assert dec.ok is False
    assert dec.error == "stale nonce"
    assert dec.code == "STALE_NONCE"
    assert dec.http_status == 400


# ---------------------------------------------------------------------------
# 4. Fresh nonce after window expiry -> accepted (prune dropped the entry)
# ---------------------------------------------------------------------------

def test_fresh_nonce_after_window_expiry_accepted():
    window = NONCE_FRESHNESS_SECONDS
    store, _ = _store([1000.0])
    assert store.check_and_record("minerA", "n-expired", now=1000.0).ok is True
    # prune age is 2*window; jump past it so the entry is physically dropped
    store.prune(now=1000.0 + window * 2 + 1)
    assert store.size == 0
    dec = store.check_and_record("minerA", "n-expired", now=1000.0 + window * 2 + 1)
    assert dec.ok is True


# ---------------------------------------------------------------------------
# 5. Replay of the SAME accepted payload twice -> second rejected
# ---------------------------------------------------------------------------

def test_replay_same_accepted_payload_twice():
    store, _ = _store([1000.0, 1000.0])
    payload_nonce = "replay-payload-1"
    assert store.check_and_record("minerA", payload_nonce, now=1000.0).ok is True
    # second submission of the identical payload
    dec = store.check_and_record("minerA", payload_nonce, now=1000.0)
    assert dec.ok is False
    assert dec.error == "nonce already used"
    assert dec.http_status == 409


# ---------------------------------------------------------------------------
# 6. Challenge echo: server-issued challenge recorded, wrong nonce rejected
# ---------------------------------------------------------------------------

def test_challenge_echo_wrong_nonce_rejected():
    store, _ = _store([1000.0])
    # /attest/challenge issued nonce "good-1" bound to minerA
    assert store.record_challenge("minerA", "good-1", now=1000.0) is True
    # minerA echoes the correct nonce -> consumed
    assert store.consume_challenge("minerA", "good-1", now=1000.0) is True
    # minerA has no live challenges left -> pass-through (None); the
    # authoritative sqlite used_nonces table blocks the actual replay.
    assert store.consume_challenge("minerA", "good-1", now=1000.0) is None
    # a nonce never issued to minerA is rejected while live challenges exist
    store.record_challenge("minerA", "good-2", now=1000.0)
    assert store.consume_challenge("minerA", "not-the-issued-one", now=1000.0) is False


def test_challenge_echo_legacy_miner_passthrough():
    """A miner with no live issued challenges is not blocked by the fast path."""
    store, _ = _store([1000.0])
    assert store.consume_challenge("miner-legacy", "self-chosen-nonce", now=1000.0) is None


def test_challenge_expires_with_window():
    window = NONCE_FRESHNESS_SECONDS
    store, _ = _store([1000.0, 1000.0 + window + 1])
    store.record_challenge("minerA", "c-1", now=1000.0)
    assert store.consume_challenge("minerA", "c-1", now=1000.0 + window + 1) is False


# ---------------------------------------------------------------------------
# 7. 1000 mixed inserts stay bounded after time jumps (no unbounded growth)
# ---------------------------------------------------------------------------

def test_1000_mixed_inserts_bounded_after_time_jumps():
    window = NONCE_FRESHNESS_SECONDS
    store, _ = _store(list(range(1000)))
    t = 1000.0
    for i in range(1000):
        dec = store.check_and_record(f"miner{i % 50}", f"nonce-{i}", now=t)
        assert dec.ok is True
        t += 0.01
    assert store.size == 1000
    # Jump far past the prune age (2*window) and run a sweep: everything
    # older than 2*window must be gone.
    store.prune(now=t + window * 2 + 100.0)
    assert store.size == 0
    # One new insert after the sweep -> exactly one live entry.
    dec = store.check_and_record("miner-new", "nonce-new", now=t + window * 2 + 100.0)
    assert dec.ok is True
    assert store.size == 1
    assert store.prune_calls >= 1


def test_prune_drops_only_expired_entries():
    window = NONCE_FRESHNESS_SECONDS
    store, _ = _store([1000.0])
    store.check_and_record("minerA", "fresh-1", now=1000.0)
    store.check_and_record("minerA", "fresh-2", now=1000.0 + window - 10)
    store.check_and_record("minerA", "old-1", now=1000.0)
    prune_at = 1000.0 + window * 2 + 1
    removed = store.prune(now=prune_at)
    cutoff = prune_at - window * 2
    assert removed == 2  # fresh-1 and old-1 (ts 1000 <= cutoff) are dropped
    assert store.size == 1  # fresh-2 (ts 1000+window-10) is younger than 2*window
    assert store._entries.get(("minerA", "fresh-2")) is not None


# ---------------------------------------------------------------------------
# 8. Client timestamp freshness (±window/2)
# ---------------------------------------------------------------------------

def test_timestamp_within_window_accepted():
    store, _ = _store([1000.0])
    dec = store.check_timestamp(1000.0 + NONCE_FRESHNESS_SECONDS // 3, now=1000.0)
    assert dec.ok is True


def test_timestamp_too_old_rejected():
    store, _ = _store([1000.0])
    dec = store.check_timestamp(1000.0 - NONCE_FRESHNESS_SECONDS, now=1000.0)
    assert dec.ok is False
    assert dec.error == "timestamp too old"
    assert dec.code == "TIMESTAMP_TOO_OLD"
    assert dec.http_status == 400


def test_timestamp_too_new_rejected():
    store, _ = _store([1000.0])
    dec = store.check_timestamp(1000.0 + NONCE_FRESHNESS_SECONDS, now=1000.0)
    assert dec.ok is False
    assert dec.error == "timestamp too new"
    assert dec.code == "TIMESTAMP_TOO_NEW"
    assert dec.http_status == 400


def test_timestamp_missing_accepted_for_legacy_miner():
    store, _ = _store([1000.0])
    assert store.check_timestamp(None, now=1000.0).ok is True
    assert store.check_timestamp("", now=1000.0).ok is True


def test_timestamp_non_numeric_rejected():
    store, _ = _store([1000.0])
    dec = store.check_timestamp("not-a-number", now=1000.0)
    assert dec.ok is False
    assert dec.http_status == 400


# ---------------------------------------------------------------------------
# 9. Missing nonce -> clear error
# ---------------------------------------------------------------------------

def test_missing_nonce_rejected():
    store, _ = _store([1000.0])
    dec = store.check("minerA", "", now=1000.0)
    assert dec.ok is False
    assert dec.error == "missing nonce"
    assert dec.code == "MISSING_NONCE"


# ---------------------------------------------------------------------------
# 10. Wiring: the node handler imports + calls the bounty #18 store
# ---------------------------------------------------------------------------

def test_node_handler_wired_for_nonce_store():
    node_path = REPO_ROOT / "node" / "rustchain_v2_integrated_v2.2.1_rip200.py"
    assert node_path.is_file(), f"expected handler {node_path}"
    text = node_path.read_text(encoding="utf-8", errors="replace")
    for marker in (
        "attestation.nonce_store",
        "nonce_check_timestamp(_attest_ts)",
        "nonce_check(miner, nonce)",
        "nonce_consume_challenge(miner, nonce)",
        "nonce_record(miner, nonce)",
        "NONCE_FRESHNESS_SECONDS",
    ):
        assert marker in text, f"handler missing bounty #18 hook: {marker}"


def test_nonce_store_module_defines_error_codes():
    mod_path = REPO_ROOT / "attestation" / "nonce_store.py"
    src = mod_path.read_text(encoding="utf-8", errors="replace")
    for const in (
        "NONCE_ALREADY_USED",
        "STALE_NONCE",
        "TIMESTAMP_TOO_OLD",
        "TIMESTAMP_TOO_NEW",
        "MISSING_NONCE",
        "CHALLENGE_INVALID",
        "NONCE_FRESHNESS_SECONDS",
    ):
        assert const in src, f"nonce_store missing error code {const}"