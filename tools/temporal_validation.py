#!/usr/bin/env python3
"""
tools/temporal_validation.py — Entropy Profile Temporal Validation (bounty #19)

Self-contained module (stdlib only) that stores per-miner attestation fingerprint
history in SQLite and scores how a miner's entropy profile evolves over time.

Real hardware: consistent-but-drifting (clock drift CV in a narrow band that
shifts slowly with temperature/aging; cache timing stable with seasonal thermal
variation; thermal entropy varies with ambient conditions but predictably).

Fake/emulated behaviour this module flags:
  * too_stable    - a drift metric BIT-IDENTICAL across >=4 snapshots (std
                    exactly 0). This only catches a replayed or hard-coded
                    fingerprint; an emulator that adds any noise passes it.
  * too_variable  - variance far beyond expected drift (randomizer spoofing):
                    relative std > 2x the running mean, or thermal entropy
                    flipping sign on nearly every sample.

Verdicts: "real" | "too_stable" | "too_variable" | "insufficient_data"
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import statistics
import sys
import time
from typing import Any, Dict, List, Optional

# ---------------------------------------------------------------------------
# Module constants — every threshold is documented with its one-line rationale.
# ---------------------------------------------------------------------------

#: Keep only the last N attestation fingerprints per miner. Bounded window keeps
#: the hot path cheap (a per-miner 10-row scan) and focuses on recent behaviour.
HISTORY_PER_MINER: int = 10

#: Minimum snapshots required before a verdict is meaningful. Below this we log
#: "insufficient_data" only (exit 0) — too few points cannot prove drift or noise.
MIN_SNAPSHOTS_FOR_VERDICT: int = 4

#: A drift metric whose sample standard deviation is exactly this value across
#: >= MIN_SNAPSHOTS_FOR_VERDICT snapshots is "frozen": a deterministic emulator
#: reproduces identical readings, real vintage silicon never does.
TOO_STABLE_MAX_STD: float = 0.0

#: A drift metric is "too_variable" when its relative spread (std / |mean|)
#: exceeds this factor. Real hardware drifts in a narrow band; a naive
#: randomizer swings far wider than its own mean.
VARIABLE_CV_MAX: float = 0.8

#: A drift metric is also "too_variable" when a single consecutive swing exceeds
#: this factor times the running mean (entropy swing > 2x the running mean).
VARIABLE_SWING_FACTOR: float = 2.0

#: Thermal entropy that changes sign on at least this fraction of consecutive
#: samples is "too_variable": real thermal entropy is signed-stable (it follows
#: ambient temperature), a randomizer flips sign erratically.
THERMAL_SIGN_FLIP_RATIO: float = 0.75

#: Metric-name substrings that mark a metric as a *drift* metric — real hardware
#: must show non-zero variance on these (clock drift, entropy, cache timing,
#: jitter). Constant values here are an emulator tell.
DRIFT_METRIC_MARKERS: tuple = ("drift", "entropy", "cv", "thermal", "cache", "timing", "jitter")

#: Metric-name substrings that mark a metric as *constant-by-design* (SIMD
#: identity, arch, cpu model). Hardware does not change these between
#: attestations, so a zero variance here is NOT a too_stable signal.
CONSTANT_METRIC_MARKERS: tuple = (
    "simd", "identity", "arch", "cpu_model", "model", "flags", "stepping",
    # Run parameters, not measurements: a real miner reports the same sample
    # count every time ("checks.clock_drift.data.samples"), and without these
    # every honest miner would read as a frozen emulator.
    "samples", "iterations", "count",
)


def _is_drift_metric(name: str) -> bool:
    lower = name.lower()
    if any(m in lower for m in CONSTANT_METRIC_MARKERS):
        return False
    return any(m in lower for m in DRIFT_METRIC_MARKERS)


def _is_constant_metric(name: str) -> bool:
    lower = name.lower()
    return any(m in lower for m in CONSTANT_METRIC_MARKERS)


def flatten_metrics(fingerprint: Any) -> Dict[str, float]:
    """Walk a fingerprint dict (any nesting) and collect every numeric leaf.

    Keys are joined with '.' so nested ``checks.clock_drift.data.cv`` becomes the
    metric name ``checks.clock_drift.data.cv``; well-known leaves are also mapped
    to short canonical names (``clock_drift_cv``, ``thermal_entropy``) so that
    stats and thresholds read cleanly regardless of the payload shape.
    """
    out: Dict[str, float] = {}

    def add(name: str, value: Any) -> None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return
        out[name] = float(value)

    def walk(node: Any, prefix: str = "") -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                p = f"{prefix}{key}" if not prefix else f"{prefix}.{key}"
                if isinstance(value, (dict, list)):
                    walk(value, p)
                else:
                    add(p, value)
        elif isinstance(node, list):
            for i, value in enumerate(node):
                walk(value, f"{prefix}{i}")

    walk(fingerprint)

    # Canonical aliases for the well-known fingerprint shapes used across the
    # repo (nested ``checks.<name>.data.<field>`` and flat top-level keys).
    canonical: Dict[str, str] = {}
    for name in list(out.keys()):
        low = name.lower()
        if "clock_drift" in low and ("cv" in low or "mean_ns" in low or "stdev_ns" in low):
            canonical.setdefault("clock_drift_cv", out.get(name))
        if "thermal" in low and ("entropy" in low or "drift_ratio" in low or "drift_magnitude" in low):
            canonical.setdefault("thermal_entropy", out.get(name))
        if "cache" in low and ("entropy" in low or "l2_l1_ratio" in low or "l1_ns" in low):
            canonical.setdefault("cache_timing_entropy", out.get(name))
        if "simd" in low and ("has_sse" in low or "has_altivec" in low or "has_avx" in low):
            canonical.setdefault("simd_identity_constant", 1.0 if out.get(name) else 0.0)
    for canon, value in canonical.items():
        if value is not None:
            out.setdefault(canon, float(value))

    return out


class FingerprintHistory:
    """SQLite-backed store of the last N attestation fingerprints per miner."""

    def __init__(self, miner_id: str, db_path: Optional[str] = None) -> None:
        self.miner_id = miner_id
        if db_path is None:
            db_path = os.path.join(
                os.path.dirname(os.path.abspath(__file__)),
                "miner_fingerprint_history.db",
            )
        self.db_path = db_path
        self._ensure_table()

    def _connect(self) -> sqlite3.Connection:
        # No journal_mode / synchronous pragmas: journal_mode is a persistent,
        # database-wide setting, and this offline tool must never change how
        # somebody else's database file is journalled.
        return sqlite3.connect(self.db_path, timeout=5.0)

    def _ensure_table(self) -> None:
        with self._connect() as conn:
            existing = [row[1] for row in conn.execute("PRAGMA table_info(miner_fingerprint_history)")]
            if existing and "miner_id" not in existing:
                # The node keeps its own, differently shaped
                # miner_fingerprint_history table (miner, ts, profile_json) in
                # rustchain_v2.db. CREATE TABLE IF NOT EXISTS would silently
                # keep that one and every insert here would then fail.
                raise ValueError(
                    f"{self.db_path} already has a miner_fingerprint_history table with a different "
                    "layout (the node's own temporal history). This offline tool needs its own "
                    "database file; do not point --db at the node database."
                )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS miner_fingerprint_history (
                    miner_id         TEXT NOT NULL,
                    ts               INTEGER NOT NULL,
                    fingerprint_json TEXT NOT NULL,
                    PRIMARY KEY (miner_id, ts)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_fph_miner_ts ON miner_fingerprint_history (miner_id, ts DESC)"
            )

    def record(self, fingerprint: Any, miner_id: Optional[str] = None, ts: Optional[int] = None) -> int:
        """Store one fingerprint snapshot (bounded to the last N per miner)."""
        miner = miner_id if miner_id is not None else self.miner_id
        ts = ts if ts is not None else int(time.time() * 1000)
        payload = json.dumps(fingerprint, sort_keys=True, default=str)
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO miner_fingerprint_history (miner_id, ts, fingerprint_json) VALUES (?, ?, ?)",
                (miner, ts, payload),
            )
            conn.execute(
                """
                DELETE FROM miner_fingerprint_history
                WHERE miner_id = ?
                  AND ts NOT IN (
                    SELECT ts FROM miner_fingerprint_history
                    WHERE miner_id = ? ORDER BY ts DESC LIMIT ?
                  )
                """,
                (miner, miner, HISTORY_PER_MINER),
            )
        return ts

    def count(self, miner_id: Optional[str] = None) -> int:
        miner = miner_id if miner_id is not None else self.miner_id
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM miner_fingerprint_history WHERE miner_id = ?", (miner,)
            ).fetchone()
        return int(row[0]) if row else 0

    def snapshots(self, miner_id: Optional[str] = None, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        miner = miner_id if miner_id is not None else self.miner_id
        limit = limit if limit is not None else HISTORY_PER_MINER
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT ts, fingerprint_json FROM miner_fingerprint_history WHERE miner_id = ? ORDER BY ts DESC LIMIT ?",
                (miner, limit),
            ).fetchall()
        out: List[Dict[str, Any]] = []
        for ts, payload in reversed(rows):
            try:
                out.append(json.loads(payload))
            except Exception:
                out.append({})
        return out

    def stats(self, miner_id: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
        """Running mean / (sample) variance / std per numeric metric key."""
        snaps = self.snapshots(miner_id)
        buckets: Dict[str, List[float]] = {}
        for fp in snaps:
            for name, value in flatten_metrics(fp).items():
                buckets.setdefault(name, []).append(value)

        result: Dict[str, Dict[str, Any]] = {}
        for name, values in buckets.items():
            n = len(values)
            mean = statistics.mean(values) if n >= 1 else 0.0
            if n >= 2:
                try:
                    variance = statistics.variance(values)  # sample variance (n-1)
                    std = math.sqrt(variance)
                except statistics.StatisticsError:
                    variance = 0.0
                    std = 0.0
            else:
                variance = 0.0
                std = 0.0
            result[name] = {
                "mean": float(mean),
                "variance": float(variance),
                "std": float(std),
                "count": n,
                "values": values,
            }
        return result


def _thermal_sign_flip_ratio(stats_map: Dict[str, Dict[str, Any]]) -> float:
    values: List[float] = []
    for name, s in stats_map.items():
        low = name.lower()
        if "thermal" in low and ("entropy" in low or "drift" in low):
            values = s.get("values", [])
            break
    if len(values) < 2:
        return 0.0
    flips = 0
    for a, b in zip(values, values[1:]):
        if (a < 0) != (b < 0) and (a != 0 and b != 0):
            flips += 1
    return flips / (len(values) - 1)


def validate_temporal_consistency(fingerprint: Any, history: FingerprintHistory) -> Dict[str, Any]:
    """Score a miner's fingerprint against its stored history.

    Returns {miner_id, verdict, score, reasons, metrics}. Verdict is one of
    "real" | "too_stable" | "too_variable" | "insufficient_data".
    """
    miner_id = history.miner_id
    stats_map = history.stats(miner_id)
    count = history.count(miner_id)
    reasons: List[str] = []
    too_stable = False
    too_variable = False

    if count < MIN_SNAPSHOTS_FOR_VERDICT:
        reasons.append(
            f"only {count} attestation snapshot(s) for miner {miner_id}; "
            f"need {MIN_SNAPSHOTS_FOR_VERDICT} to score temporal consistency (log only, not flagged)"
        )
        return {
            "miner_id": miner_id,
            "verdict": "insufficient_data",
            "score": 0.3,
            "reasons": reasons,
            "metrics": _summarize(stats_map),
        }

    # Frozen means the WHOLE profile repeats, not one field. Several real
    # fields are integers or rounded (stdev_ns, l1_ns to 2 places) and can
    # legitimately read the same four times running, so a single unchanged
    # metric proves nothing; every drift metric unchanged is a replayed or
    # hard-coded fingerprint.
    judged = [
        (name, s) for name, s in stats_map.items()
        if _is_drift_metric(name) and s["count"] >= MIN_SNAPSHOTS_FOR_VERDICT
    ]
    if judged and all(s["std"] == TOO_STABLE_MAX_STD for _name, s in judged):
        too_stable = True
        reasons.append(
            f"all {len(judged)} drift metric(s) bit-identical (std==0) across "
            f"{judged[0][1]['count']} snapshots: replayed or hard-coded fingerprint "
            f"({', '.join(sorted(name for name, _s in judged))})"
        )

    for name, s in stats_map.items():
        if not _is_drift_metric(name):
            continue
        mean = s["mean"]
        std = s["std"]
        if mean != 0.0 and std / abs(mean) > VARIABLE_CV_MAX:
            too_variable = True
            reasons.append(
                f"'{name}' swings wildly (rel std {std / abs(mean):.3f} > {VARIABLE_CV_MAX}x mean): "
                f"possible randomizer spoofing"
            )
        if s["count"] >= 2 and mean != 0.0:
            swings = [abs(b - a) for a, b in zip(s["values"], s["values"][1:])]
            if any(sw > VARIABLE_SWING_FACTOR * abs(mean) for sw in swings):
                too_variable = True
                reasons.append(
                    f"'{name}' consecutive swing exceeds {VARIABLE_SWING_FACTOR}x running mean: "
                    f"entropy swing too large for real hardware"
                )

    if _thermal_sign_flip_ratio(stats_map) >= THERMAL_SIGN_FLIP_RATIO:
        too_variable = True
        reasons.append(
            f"thermal entropy changes sign on >= {THERMAL_SIGN_FLIP_RATIO:.0%} of consecutive samples: "
            f"randomizer, real thermal entropy is signed-stable"
        )

    if too_stable:
        verdict = "too_stable"
        score = 0.0
    elif too_variable:
        verdict = "too_variable"
        score = 0.15
    else:
        verdict = "real"
        score = 1.0

    if not reasons:
        reasons.append(f"miner {miner_id} entropy profile drifts within expected bands")

    return {
        "miner_id": miner_id,
        "verdict": verdict,
        "score": score,
        "reasons": reasons,
        "metrics": _summarize(stats_map),
    }


def _summarize(stats_map: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {
        name: {"mean": s["mean"], "variance": s["variance"], "std": s["std"], "count": s["count"]}
        for name, s in stats_map.items()
    }


def _default_db_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "miner_fingerprint_history.db")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Temporal validation of miner entropy profiles (bounty #19)",
    )
    parser.add_argument("--miner", required=True, help="miner id to score")
    parser.add_argument(
        "--fingerprint",
        required=True,
        help="fingerprint JSON string or path to a JSON file",
    )
    parser.add_argument("--db", default=None, help="sqlite db path (default: tools/miner_fingerprint_history.db)")
    parser.add_argument("--json", action="store_true", help="print machine-readable JSON verdict")
    args = parser.parse_args(argv)

    if os.path.isfile(args.fingerprint):
        with open(args.fingerprint, "r", encoding="utf-8") as fh:
            fingerprint = json.load(fh)
    else:
        fingerprint = json.loads(args.fingerprint)

    history = FingerprintHistory(miner_id=args.miner, db_path=args.db)
    history.record(fingerprint)
    result = validate_temporal_consistency(fingerprint, history)

    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        print(
            f"[temporal] miner {result['miner_id']}: {result['verdict']} "
            f"score={result['score']:.2f} reasons={'; '.join(result['reasons'])}"
        )

    if result["verdict"] in ("real", "insufficient_data"):
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())