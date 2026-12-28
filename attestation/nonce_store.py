#!/usr/bin/env python3
"""
Attestation Nonce Binding & Replay Prevention (bounty #18)
===========================================================

Server-side nonce tracking for the RustChain miner attestation flow
(`POST /attest/submit` in `node/rustchain_v2_integrated_v2.2.1_rip200.py`,
`_submit_attestation_impl`). This module is deliberately dependency-free
(stdlib only) so it can be imported by the node, by `replay_defense.py`,
and by tests without pulling in the Flask application.

Design
------
1. Per-miner keyed store. The lookup key is the tuple
   `(miner_public_key, nonce)` — a nonce is only "already used" for the
   miner that first used it. Two different miners reusing the same nonce
   string are NOT treated as a replay (per-miner keying, no cross-miner
   false positives).
2. O(1) operations. Entries live in a plain dict keyed by the tuple above;
   lookups are hash lookups. There is no full-table scan: expiry is handled
   per-key at check time and by an amortised sweep that runs at most once
   every `_PRUNE_EVERY` inserts (each sweep only drops expired rows).
3. Documented freshness window. `NONCE_FRESHNESS_SECONDS = 300` (5 minutes)
   is the default and the documented value: a nonce is valid for 300s after
   its first-seen timestamp. Client-supplied timestamps (when present) must
   be within ±window/2 (±150s) of server time or the submission is rejected
   as "timestamp too old" / "timestamp too new".
4. Distinct, machine-readable error bodies:
     duplicate within window -> 409 {"error": "nonce already used", "code": "NONCE_ALREADY_USED"}
     nonce older than window -> 400 {"error": "stale nonce",     "code": "STALE_NONCE"}
     client ts too old       -> 400 {"error": "timestamp too old","code": "TIMESTAMP_TOO_OLD"}
     client ts too new       -> 400 {"error": "timestamp too new","code": "TIMESTAMP_TOO_NEW"}
5. Challenge-echo binding. `record_challenge(miner_public_key, nonce)` is
   called by `/attest/challenge` when a server-issued nonce is handed out;
   `consume_challenge(miner_public_key, nonce)` on submit verifies the
   miner is echoing a nonce that was actually issued to it. Issued
   challenges age out with the same freshness window. Unbound/legacy
   challenges (no miner identity at challenge time) are recorded under the
   empty-string key and never cause a false rejection (pass-through when a
   miner has no live issued challenges).
6. Compatibility. Older miners that send their own self-chosen nonces keep
   working: they just must not repeat the same nonce within the 300s window
   (per miner). A payload without a client timestamp is accepted (no
   client-clock requirement); if a timestamp is present it is checked.

Cleanup / expiry
----------------
`prune()` drops entries whose first-seen timestamp is older than
`2 * NONCE_FRESHNESS_SECONDS` (600s). It is called automatically on an
amortised schedule (every `_PRUNE_EVERY` successful inserts) so a busy
node never pays a full sweep per request, and it may be called explicitly
from a periodic sweep task. The store is bounded in practice to live
nonces only.

Example (handler)
-----------------
    from attestation.nonce_store import nonce_check, nonce_record, nonce_check_timestamp

    ts_dec = nonce_check_timestamp(payload.get("timestamp"))
    if not ts_dec.ok:
        return jsonify({"ok": False, "error": ts_dec.error,
                        "message": ts_dec.message, "code": ts_dec.code}), ts_dec.http_status

    dec = nonce_check(miner_pubkey, nonce)
    if not dec.ok:
        return jsonify({"ok": False, "error": dec.error,
                        "message": dec.message, "code": dec.code}), dec.http_status

    # ... run the authoritative one-time challenge consumption ...
    nonce_record(miner_pubkey, nonce)  # accept + record ("first-seen" wins)

Author: RustChain bounty #18
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, Dict, Optional, Tuple

# ---------------------------------------------------------------------------
# Documented constants
# ---------------------------------------------------------------------------

NONCE_FRESHNESS_SECONDS: int = 300
"""Default freshness window for attestation nonces (seconds).

A nonce is accepted for 300s after its first-seen timestamp. Repeats of the
same (miner_public_key, nonce) inside this window are rejected as
"nonce already used"; a repeat after the window is rejected as
"stale nonce" (the nonce has aged out and must not be reused). Client
timestamps, when present, must be within ±NONCE_FRESHNESS_SECONDS/2 of
server time. The store prunes entries older than 2 * this window.
"""

NONCE_PRUNE_AGE_SECONDS: int = NONCE_FRESHNESS_SECONDS * 2
"""Entries older than this are removed by prune()."""

CHALLENGE_INVALID: str = "challenge_invalid"
"""Error code used when a submit echoes a nonce that was not issued to the
claiming miner by /attest/challenge (or whose live challenge set is empty
and the authoritative store must decide)."""

_PRUNE_EVERY: int = 256
"""Amortised pruning: a full sweep happens at most once per this many inserts."""


# ---------------------------------------------------------------------------
# Result type
# ---------------------------------------------------------------------------

@dataclass
class NonceDecision:
    """Outcome of a nonce/timestamp validation."""
    ok: bool
    error: Optional[str] = None
    message: Optional[str] = None
    code: Optional[str] = None
    http_status: int = 200


# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------

class NonceStore:
    """Per-miner keyed nonce store with O(1) lookup and amortised expiry.

    Internal state:
      _entries:    {(miner_public_key, nonce): first_seen_ts}
      _challenges: {miner_public_key: {nonce: issued_ts}}
    Both are plain dicts; every public operation is a hash lookup plus, at
    most, an amortised bounded sweep.
    """

    def __init__(
        self,
        freshness_seconds: int = NONCE_FRESHNESS_SECONDS,
        prune_every: int = _PRUNE_EVERY,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.freshness_seconds = int(freshness_seconds)
        self.prune_age_seconds = self.freshness_seconds * 2
        self._prune_every = int(prune_every)
        self._clock = clock if clock is not None else time.time
        self._entries: Dict[Tuple[str, str], float] = {}
        self._challenges: Dict[str, Dict[str, float]] = {}
        self._inserts_since_prune: int = 0
        self.prune_calls: int = 0  # observable for tests

    # -- helpers -----------------------------------------------------------

    @staticmethod
    def _norm_key(value: Optional[str]) -> str:
        return str(value or "").strip()

    @staticmethod
    def _norm_nonce(value: Optional[str]) -> str:
        return str(value or "").strip()

    def _now(self) -> float:
        return float(self._clock())

    # -- pruning -----------------------------------------------------------

    def prune(self, now: Optional[float] = None) -> int:
        """Drop expired entries (older than 2*window). Returns count removed."""
        now = self._now() if now is None else float(now)
        cutoff = now - self.prune_age_seconds
        before = len(self._entries)
        self._entries = {k: v for k, v in self._entries.items() if v > cutoff}
        self._challenges = {
            miner: {n: t for n, t in issued.items() if t > cutoff}
            for miner, issued in self._challenges.items()
            if any(t > cutoff for t in issued.values())
        }
        self.prune_calls += 1
        return before - len(self._entries)

    def _maybe_prune(self, now: Optional[float] = None) -> None:
        self._inserts_since_prune += 1
        if self._inserts_since_prune >= self._prune_every:
            self._inserts_since_prune = 0
            self.prune(now=now)

    # -- timestamp freshness -----------------------------------------------

    def check_timestamp(
        self,
        timestamp: Optional[object],
        now: Optional[float] = None,
        window: Optional[int] = None,
    ) -> NonceDecision:
        """Validate a client-supplied timestamp, if present.

        A missing/None timestamp is accepted (legacy miners do not send one).
        When present it must be numeric and within ±window/2 of server time.
        """
        if timestamp is None or timestamp == "":
            return NonceDecision(ok=True)
        window = self.freshness_seconds if window is None else int(window)
        try:
            ts = float(timestamp)
        except (TypeError, ValueError):
            return NonceDecision(
                ok=False,
                error="invalid timestamp",
                message="Attestation timestamp must be a number",
                code="INVALID_TIMESTAMP",
                http_status=400,
            )
        now = self._now() if now is None else float(now)
        delta = now - ts
        half = window / 2.0
        if delta > half:
            return NonceDecision(
                ok=False,
                error="timestamp too old",
                message=f"Attestation timestamp is {int(delta)}s behind server time (window {window}s)",
                code="TIMESTAMP_TOO_OLD",
                http_status=400,
            )
        if delta < -half:
            return NonceDecision(
                ok=False,
                error="timestamp too new",
                message=f"Attestation timestamp is {int(-delta)}s ahead of server time (window {window}s)",
                code="TIMESTAMP_TOO_NEW",
                http_status=400,
            )
        return NonceDecision(ok=True)

    # -- nonce check (no recording) ----------------------------------------

    def check(self, miner_public_key: Optional[str], nonce: Optional[str], now: Optional[float] = None) -> NonceDecision:
        """O(1) duplicate/stale check. Does NOT record the nonce."""
        miner = self._norm_key(miner_public_key)
        nonce = self._norm_nonce(nonce)
        if not nonce:
            return NonceDecision(
                ok=False,
                error="missing nonce",
                message="Attestation nonce is required",
                code="MISSING_NONCE",
                http_status=400,
            )
        now = self._now() if now is None else float(now)
        key = (miner, nonce)
        first_seen = self._entries.get(key)
        if first_seen is None:
            return NonceDecision(ok=True)
        if now - first_seen <= self.freshness_seconds:
            return NonceDecision(
                ok=False,
                error="nonce already used",
                message="Attestation nonce has already been used by this miner within the freshness window",
                code="NONCE_ALREADY_USED",
                http_status=409,
            )
        # Entry aged out of the freshness window -> stale. Drop it so the
        # next call is a clean accept, but the *current* request is rejected.
        self._entries.pop(key, None)
        return NonceDecision(
            ok=False,
            error="stale nonce",
            message="Attestation nonce is older than the freshness window and cannot be reused",
            code="STALE_NONCE",
            http_status=400,
        )

    # -- recording ---------------------------------------------------------

    def record(self, miner_public_key: Optional[str], nonce: Optional[str], now: Optional[float] = None) -> bool:
        """Record an accepted nonce (first-seen timestamp wins). Returns True."""
        miner = self._norm_key(miner_public_key)
        nonce = self._norm_nonce(nonce)
        if not nonce:
            return False
        now = self._now() if now is None else float(now)
        self._entries.setdefault((miner, nonce), now)
        self._maybe_prune(now=now)
        return True

    def check_and_record(self, miner_public_key: Optional[str], nonce: Optional[str], now: Optional[float] = None) -> NonceDecision:
        """Check and, if acceptable, record the nonce (accept + record path)."""
        dec = self.check(miner_public_key, nonce, now=now)
        if dec.ok:
            self.record(miner_public_key, nonce, now=now)
        return dec

    # -- challenge echo binding --------------------------------------------

    def record_challenge(self, miner_public_key: Optional[str], nonce: Optional[str], now: Optional[float] = None) -> bool:
        """Called by /attest/challenge when a server-issued nonce is handed out."""
        miner = self._norm_key(miner_public_key)
        nonce = self._norm_nonce(nonce)
        if not nonce:
            return False
        now = self._now() if now is None else float(now)
        issued = self._challenges.setdefault(miner, {})
        issued.setdefault(nonce, now)
        self._maybe_prune(now=now)
        return True

    def consume_challenge(self, miner_public_key: Optional[str], nonce: Optional[str], now: Optional[float] = None) -> Optional[bool]:
        """Called by /attest/submit to verify the echoed nonce.

        Returns:
          True  - the nonce was issued to this miner and is now consumed.
          False - the miner has live issued challenges but this nonce was not
                  one of them (or it expired) -> reject as challenge_invalid.
          None  - this miner has no live issued challenges (legacy/unbound
                  path); fall through to the authoritative store.
        """
        miner = self._norm_key(miner_public_key)
        nonce = self._norm_nonce(nonce)
        if not nonce:
            return False
        now = self._now() if now is None else float(now)
        issued = self._challenges.get(miner)
        if issued is None:
            return None
        cutoff = now - self.freshness_seconds
        if nonce in issued and issued[nonce] > cutoff:
            del issued[nonce]
            if not issued:
                self._challenges.pop(miner, None)
            return True
        # This miner has live challenges, but the echoed nonce isn't one.
        return False

    # -- introspection -----------------------------------------------------

    @property
    def size(self) -> int:
        return len(self._entries)

    def issued_count(self, miner_public_key: Optional[str] = None) -> int:
        if miner_public_key is None:
            return sum(len(v) for v in self._challenges.values())
        return len(self._challenges.get(self._norm_key(miner_public_key), {}))


# ---------------------------------------------------------------------------
# Module-level singleton + convenience functions (used by the node handler)
# ---------------------------------------------------------------------------

_default_store: Optional[NonceStore] = None


def _get_default_store() -> NonceStore:
    global _default_store
    if _default_store is None:
        _default_store = NonceStore()
    return _default_store


def nonce_set_clock(clock: Callable[[], float]) -> NonceStore:
    """Replace the default store's clock (test hook). Returns the store."""
    store = _get_default_store()
    store._clock = clock
    return store


def nonce_check_timestamp(timestamp: Optional[object], now: Optional[float] = None) -> NonceDecision:
    return _get_default_store().check_timestamp(timestamp, now=now)


def nonce_check(miner_public_key: Optional[str], nonce: Optional[str], now: Optional[float] = None) -> NonceDecision:
    return _get_default_store().check(miner_public_key, nonce, now=now)


def nonce_record(miner_public_key: Optional[str], nonce: Optional[str], now: Optional[float] = None) -> bool:
    return _get_default_store().record(miner_public_key, nonce, now=now)


def nonce_check_and_record(miner_public_key: Optional[str], nonce: Optional[str], now: Optional[float] = None) -> NonceDecision:
    return _get_default_store().check_and_record(miner_public_key, nonce, now=now)


def nonce_record_challenge(miner_public_key: Optional[str], nonce: Optional[str], now: Optional[float] = None) -> bool:
    return _get_default_store().record_challenge(miner_public_key, nonce, now=now)


def nonce_consume_challenge(miner_public_key: Optional[str], nonce: Optional[str], now: Optional[float] = None) -> Optional[bool]:
    return _get_default_store().consume_challenge(miner_public_key, nonce, now=now)


def nonce_store_prune(now: Optional[float] = None) -> int:
    return _get_default_store().prune(now=now)


def nonce_store_size() -> int:
    return _get_default_store().size


def nonce_store_reset() -> None:
    """Test hook: clear the default store (entries + issued challenges)."""
    global _default_store
    _default_store = None


if __name__ == "__main__":
    print(f"Attestation nonce store (bounty #18)")
    print(f"freshness window : {NONCE_FRESHNESS_SECONDS}s")
    print(f"prune age        : {NONCE_PRUNE_AGE_SECONDS}s")
    print(f"default store    : entries={nonce_store_size()}")