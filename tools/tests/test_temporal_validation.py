import json
import os
import sqlite3
import statistics
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from temporal_validation import (  # noqa: E402
    FingerprintHistory,
    flatten_metrics,
    validate_temporal_consistency,
    main as temporal_main,
)


def _fp(**kwargs):
    base = {"clock_drift_cv": 0.05, "thermal_entropy": 0.3, "cache_timing_entropy": 0.7, "simd_identity_constant": 1}
    base.update(kwargs)
    return base


def _history(tmp_path, miner_id="miner-1"):
    db = str(tmp_path / "fph.db")
    return FingerprintHistory(miner_id=miner_id, db_path=db), db


def test_flatten_metrics_nested_and_flat():
    nested = {"checks": {"clock_drift": {"data": {"cv": 0.05}}, "thermal_drift": {"data": {"entropy": 0.3}}}}
    flat = flatten_metrics(nested)
    assert flat["clock_drift_cv"] == 0.05
    assert flat["thermal_entropy"] == 0.3


def test_four_identical_fingerprints_too_stable(tmp_path):
    history, _db = _history(tmp_path)
    for i in range(4):
        history.record(_fp(), ts=1000 + i)
    result = validate_temporal_consistency(_fp(), history)
    assert result["verdict"] == "too_stable"
    joined = " ".join(result["reasons"])
    assert "clock_drift_cv" in joined
    assert "entropy" in joined
    assert "std==0" in joined


def test_alternating_high_low_thermal_too_variable(tmp_path):
    history, _db = _history(tmp_path)
    vals = [0.9, 0.1, 0.9, 0.1]
    for i, v in enumerate(vals):
        # clock/cache drift slightly so only thermal_entropy is the anomaly
        history.record(_fp(thermal_entropy=v, clock_drift_cv=0.05 + i * 0.0001, cache_timing_entropy=0.7 + i * 0.0001), ts=1000 + i)
    result = validate_temporal_consistency(_fp(thermal_entropy=0.1, clock_drift_cv=0.053, cache_timing_entropy=0.703), history)
    assert result["verdict"] == "too_variable"
    joined = " ".join(result["reasons"])
    assert "thermal_entropy" in joined or "swing" in joined.lower() or "wildly" in joined.lower()


def test_monotonic_slow_drift_is_real_and_stats_mean(tmp_path):
    history, _db = _history(tmp_path)
    for i, cv in enumerate([0.10, 0.11, 0.12, 0.13]):
        history.record(_fp(clock_drift_cv=cv, thermal_entropy=0.3 + i * 0.001, cache_timing_entropy=0.7 + i * 0.001), ts=1000 + i)
    result = validate_temporal_consistency(_fp(clock_drift_cv=0.13, thermal_entropy=0.33, cache_timing_entropy=0.73), history)
    assert result["verdict"] == "real"
    stats = history.stats("miner-1")
    assert abs(stats["clock_drift_cv"]["mean"] - 0.115) < 1e-9
    assert abs(stats["clock_drift_cv"]["variance"] - 0.00016666666666666666) < 1e-9


def test_three_snapshots_insufficient_data_exit_zero(tmp_path):
    history, db = _history(tmp_path)
    for i in range(3):
        history.record(_fp(), ts=1000 + i)
    result = validate_temporal_consistency(_fp(), history)
    assert result["verdict"] == "insufficient_data"
    # CLI exit code must be 0 (not 2) for insufficient_data.
    code = temporal_main(["--miner", "m", "--fingerprint", json.dumps(_fp()), "--db", db])
    assert code == 0


def test_history_keeps_at_most_10_rows(tmp_path):
    history, _db = _history(tmp_path)
    for i in range(15):
        history.record(_fp(clock_drift_cv=float(i)), ts=1000 + i)
    assert history.count("miner-1") == 10
    snaps = history.snapshots("miner-1")
    assert len(snaps) == 10
    assert all("clock_drift_cv" not in s or s.get("clock_drift_cv", -1) >= 5 for s in snaps)


def test_double_record_does_not_crash(tmp_path):
    history, _db = _history(tmp_path)
    history.record(_fp(), ts=1000)
    history.record(_fp(), ts=1000)  # same ts, same miner: INSERT OR IGNORE
    assert history.count("miner-1") == 1
    # recording many times is safe
    history.record(_fp(clock_drift_cv=0.02), ts=1001)
    assert history.count("miner-1") == 2


def test_cli_json_output_and_exit_codes(tmp_path):
    db = str(tmp_path / "cli.db")

    # real drift -> exit 0, json parses
    h = FingerprintHistory(miner_id="cli-real", db_path=db)
    for i, cv in enumerate([0.10, 0.11, 0.12, 0.13]):
        h.record({"clock_drift_cv": cv}, ts=1000 + i)
    from io import StringIO
    old_stdout = sys.stdout
    try:
        sys.stdout = StringIO()
        code_real = temporal_main(["--miner", "cli-real", "--fingerprint", json.dumps({"clock_drift_cv": 0.13}), "--db", db, "--json"])
        out_real = sys.stdout.getvalue().strip()
    finally:
        sys.stdout = old_stdout
    parsed = json.loads(out_real)
    assert parsed["verdict"] == "real"
    assert code_real == 0

    # too_stable -> exit 2
    db2 = str(tmp_path / "cli2.db")
    h2 = FingerprintHistory(miner_id="cli-stable", db_path=db2)
    for i in range(4):
        h2.record(_fp(), ts=1000 + i)
    try:
        sys.stdout = StringIO()
        code_stable = temporal_main(["--miner", "cli-stable", "--fingerprint", json.dumps(_fp()), "--db", db2, "--json"])
        out_stable = sys.stdout.getvalue().strip()
    finally:
        sys.stdout = old_stdout
    assert code_stable == 2
    assert json.loads(out_stable)["verdict"] == "too_stable"


def test_cli_help_works(tmp_path):
    db = str(tmp_path / "help.db")
    try:
        temporal_main(["--help"])
    except SystemExit as e:
        assert e.code == 0