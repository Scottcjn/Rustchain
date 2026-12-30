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


def _attestation_fp(cv, drift_ratio, l2_l1):
    """Shape a miner really submits: checks.<name>.{passed,data{...}}."""
    return {
        "all_passed": True,
        "checks": {
            "clock_drift": {"passed": True, "data": {"mean_ns": 41000 + int(cv * 1e5), "stdev_ns": 3800,
                                                     "cv": cv, "drift_stdev": 900, "samples": 1000}},
            "cache_timing": {"passed": True, "data": {"l1_ns": 1.9, "l2_ns": 4.1, "l3_ns": 11.0,
                                                      "l2_l1_ratio": l2_l1, "l3_l2_ratio": 2.7}},
            "thermal_drift": {"passed": True, "data": {"cold_avg_ns": 51000, "hot_avg_ns": 53000,
                                                       "drift_ratio": drift_ratio}},
            "simd_identity": {"passed": True, "data": {"has_sse": True, "has_avx": True}},
            "anti_emulation": {"passed": True, "data": {"vm_indicators": []}},
        },
    }


def test_real_attestation_shape_constant_sample_count_is_not_frozen(tmp_path):
    history, _db = _history(tmp_path)
    series = [(0.0921, 1.031, 2.14), (0.0887, 1.036, 2.17), (0.0954, 1.029, 2.12),
              (0.0902, 1.040, 2.16), (0.0931, 1.034, 2.15)]
    for i, (cv, dr, ratio) in enumerate(series):
        history.record(_attestation_fp(cv, dr, ratio), ts=1000 + i)
    verdict = validate_temporal_consistency(_attestation_fp(*series[-1]), history)
    assert verdict["verdict"] == "real", verdict["reasons"]


def test_real_attestation_shape_replayed_payload_is_too_stable(tmp_path):
    history, _db = _history(tmp_path)
    for i in range(5):
        history.record(_attestation_fp(0.0921, 1.031, 2.14), ts=1000 + i)
    verdict = validate_temporal_consistency(_attestation_fp(0.0921, 1.031, 2.14), history)
    assert verdict["verdict"] == "too_stable"


def test_refuses_node_database_and_leaves_its_journal_mode_alone(tmp_path):
    db = str(tmp_path / "rustchain_v2.db")
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE miner_fingerprint_history (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "miner TEXT NOT NULL, ts INTEGER NOT NULL, profile_json TEXT NOT NULL)"
    )
    conn.execute("INSERT INTO miner_fingerprint_history (miner, ts, profile_json) VALUES ('m', 1, '{}')")
    conn.commit()
    before = conn.execute("PRAGMA journal_mode").fetchone()[0]
    conn.close()
    with pytest.raises(ValueError, match="node"):
        FingerprintHistory(miner_id="m", db_path=db)
    conn = sqlite3.connect(db)
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == before
    assert conn.execute("SELECT COUNT(*) FROM miner_fingerprint_history").fetchone()[0] == 1
    conn.close()


def test_own_database_keeps_default_journal_mode(tmp_path):
    history, db = _history(tmp_path)
    history.record(_fp())
    conn = sqlite3.connect(db)
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    conn.close()
