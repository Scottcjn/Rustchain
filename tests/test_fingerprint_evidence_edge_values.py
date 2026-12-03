"""Zero / NaN / negative / non-numeric fingerprint evidence must not pass.

Siblings of the clock_drift cv fix: the console ctrl_port_timing check, the
flat micro evidence count, the PowerPC cache-ratio parser and the temporal
profile each let a falsy or non-finite value slip past a range check. Every
class below pins the bad values as rejected and a realistic honest payload as
still accepted.
"""

import sys

import pytest

integrated_node = sys.modules["integrated_node"]
validate = integrated_node.validate_fingerprint_data

NAN = float("nan")
INF = float("inf")


# ── Console / Pico bridge ctrl_port_timing ──────────────────────────────

CONSOLE_DEVICE = {"device_arch": "nes_6502", "bridge_type": "pico_serial"}


def _console_fp(ctrl=None, include_ctrl=True):
    """Shape emitted by miners/pico_bridge/pico_bridge_miner.py."""
    checks = {
        "rom_execution_timing": {"passed": True, "data": {"hash_time_us": 847000}},
        "bus_jitter": {"passed": True, "data": {"jitter_stdev_ns": 1250}},
        "anti_emulation": {"passed": True, "data": {"emulator_indicators": []}},
    }
    if include_ctrl:
        checks["ctrl_port_timing"] = (
            ctrl if ctrl is not None
            else {"passed": True, "data": {"cv": 0.0035, "samples": 503}}
        )
    return {"bridge_type": "pico_serial", "checks": checks}


class TestConsoleCtrlPortTiming:
    def test_realistic_pico_payload_passes(self):
        ok, reason = validate(_console_fp(), CONSOLE_DEVICE)
        assert ok is True, reason

    def test_ctrl_port_timing_without_samples_passes(self):
        ctrl = {"passed": True, "data": {"cv": 0.0035}}
        ok, reason = validate(_console_fp(ctrl), CONSOLE_DEVICE)
        assert ok is True, reason

    @pytest.mark.parametrize("cv", [0, 0.0, -1, -0.004, 1e-7, NAN, INF, None, "", "abc", True])
    def test_bad_cv_rejected(self, cv):
        ctrl = {"passed": True, "data": {"cv": cv, "samples": 500}}
        ok, reason = validate(_console_fp(ctrl), CONSOLE_DEVICE)
        assert ok is False
        assert reason == "ctrl_port_timing_too_uniform"

    def test_missing_cv_rejected(self):
        ctrl = {"passed": True, "data": {"samples": 500}}
        ok, reason = validate(_console_fp(ctrl), CONSOLE_DEVICE)
        assert ok is False
        assert reason == "ctrl_port_timing_too_uniform"

    @pytest.mark.parametrize("samples", [0, 5, -1, 50.5, NAN, None, "x"])
    def test_bad_samples_rejected(self, samples):
        ctrl = {"passed": True, "data": {"cv": 0.0035, "samples": samples}}
        ok, reason = validate(_console_fp(ctrl), CONSOLE_DEVICE)
        assert ok is False
        assert reason == "ctrl_port_timing_insufficient_samples"

    def test_cv_zero_samples_zero_rejected(self):
        """The exact payload that used to return (True, 'valid')."""
        fp = {"bridge_type": "pico_serial", "checks": {
            "ctrl_port_timing": {"passed": True, "data": {"cv": 0, "samples": 0}}}}
        ok, _ = validate(fp, CONSOLE_DEVICE)
        assert ok is False

    @pytest.mark.parametrize("ctrl", [True, False, {"passed": True}, {"passed": True, "data": "x"}])
    def test_unmeasured_ctrl_port_timing_rejected(self, ctrl):
        ok, _ = validate(_console_fp(ctrl), CONSOLE_DEVICE)
        assert ok is False

    def test_client_reported_failure_rejected(self):
        ctrl = {"passed": False, "data": {"cv": 0.0035, "samples": 500}}
        ok, reason = validate(_console_fp(ctrl), CONSOLE_DEVICE)
        assert ok is False
        assert reason == "ctrl_port_timing_failed"


# ── Flat micro miners (miners/apple2, miners/i386) ──────────────────────

class TestMicroNativeEvidence:
    def test_honest_apple2_passes(self):
        ok, reason = validate({"cycle_count": 1023, "ram_kb": 64, "aux_ram": False}, {"arch": "6502"})
        assert ok is True, reason
        assert reason == "micro_native_evidence:2"

    def test_honest_386_without_cpuid_passes(self):
        """A real 386 has no CPUID, so its flag fields are honestly 0."""
        fp = {"has_cpuid": 0, "cpuid_max_leaf": 0, "cpu_flags": 0, "ram_kb": 4096,
              "clock_ticks": 51234, "hw_fingerprint": "9f86d081884c7d65"}
        ok, reason = validate(fp, {"arch": "386"})
        assert ok is True, reason
        assert reason == "micro_native_evidence:3"

    @pytest.mark.parametrize("bad", [0, 0.0, -1, -64, NAN, INF, False, True, "", "abc", [], {}])
    def test_non_measurements_do_not_count(self, bad):
        ok, reason = validate({"cycle_count": bad, "ram_kb": bad}, {"arch": "6502"})
        assert ok is False
        assert reason == "micro_insufficient_native_evidence"

    def test_one_real_plus_one_zero_is_not_enough(self):
        ok, reason = validate({"cycle_count": 1023, "ram_kb": 0}, {"arch": "6502"})
        assert ok is False
        assert reason == "micro_insufficient_native_evidence"

    @pytest.mark.parametrize("fpr", ["", "   ", 0, 12345, None])
    def test_hw_fingerprint_must_be_nonempty_string(self, fpr):
        fp = {"ram_kb": 4096, "hw_fingerprint": fpr}
        ok, _ = validate(fp, {"arch": "386"})
        assert ok is False


# ── PowerPC cache-ratio parsing ─────────────────────────────────────────

_cache_profile = integrated_node._has_powerpc_cache_profile


def _cache_fp(**data):
    return {"checks": {"cache_timing": {"passed": True, "data": data}}}


class TestPowerPCCacheProfile:
    @pytest.mark.parametrize("data", [
        {"l2_l1_ratio": 1.8, "l3_l2_ratio": 2.1},
        {"hierarchy_ratio": 3.4},
        {"l2_l1_ratio": 1.3},                     # G5: no L3 at all
        {"l2_l1_ratio": 1.3, "l3_l2_ratio": 0},   # G5 reporting L3 as 0
        {"l2_l1_ratio": "1.8", "l3_l2_ratio": "2.1"},
    ])
    def test_realistic_hierarchies_pass(self, data):
        assert _cache_profile(_cache_fp(**data)) is True

    @pytest.mark.parametrize("data", [
        {"l2_l1_ratio": INF},
        {"hierarchy_ratio": INF},
        {"l2_l1_ratio": NAN, "hierarchy_ratio": NAN},
        {"l2_l1_ratio": -2.0},
        {"hierarchy_ratio": -5.0},
        {"l2_l1_ratio": "abc"},
        {"hierarchy_ratio": [1, 2]},
        {"hierarchy_ratio": True},
        {"l2_l1_ratio": 1.3, "l3_l2_ratio": -1.0},
        {"l2_l1_ratio": 1.3, "l3_l2_ratio": NAN},
        {"l2_l1_ratio": 1.3, "l3_l2_ratio": INF},
        {"l2_l1_ratio": 1.3, "l3_l2_ratio": "x"},
        {"l2_l1_ratio": 0, "l3_l2_ratio": 0},
    ])
    def test_bad_ratios_fail_closed_without_exception(self, data):
        assert _cache_profile(_cache_fp(**data)) is False


# ── Temporal consistency ────────────────────────────────────────────────

extract = integrated_node.extract_temporal_profile
temporal = integrated_node.validate_temporal_consistency


def _producer_fp(cv=0.05, drift_ratio=1.18, int_avg_ns=800, int_stdev=40, l2_l1_ratio=3.2):
    return {"checks": {
        "clock_drift": {"data": {"cv": cv}},
        "thermal_drift": {"data": {"drift_ratio": drift_ratio}},
        "instruction_jitter": {"data": {"int_avg_ns": int_avg_ns, "int_stdev": int_stdev}},
        "cache_timing": {"data": {"l2_l1_ratio": l2_l1_ratio}},
    }}


def _seq(profiles):
    return [{"ts": i + 1, "profile": p} for i, p in enumerate(profiles)]


class TestTemporalInvalidMetrics:
    def test_honest_profile_has_no_invalid_marker(self):
        assert "invalid_metrics" not in extract(_producer_fp())

    def test_unsent_metrics_are_not_invalid(self):
        """Vintage/micro miners that cannot produce a metric are not punished."""
        prof = extract({"checks": {"clock_drift": {"data": {"cv": 0.05}}}})
        assert "invalid_metrics" not in prof
        assert prof["thermal_variance"] == 0.0

    @pytest.mark.parametrize("kw,metric", [
        ({"cv": NAN}, "clock_drift_cv"),
        ({"cv": -0.05}, "clock_drift_cv"),
        ({"drift_ratio": -1.2}, "thermal_variance"),
        ({"drift_ratio": "hot"}, "thermal_variance"),
        ({"drift_ratio": INF}, "thermal_variance"),
        ({"l2_l1_ratio": INF}, "cache_hierarchy_ratio"),
        ({"l2_l1_ratio": -3}, "cache_hierarchy_ratio"),
        ({"int_avg_ns": -800}, "jitter_cv"),
        ({"int_stdev": -40}, "jitter_cv"),
        ({"int_stdev": NAN}, "jitter_cv"),
    ])
    def test_sent_bad_metric_is_marked_invalid(self, kw, metric):
        prof = extract(_producer_fp(**kw))
        assert metric in prof.get("invalid_metrics", [])
        assert metric not in prof.get("zero_metrics", [])

    @pytest.mark.parametrize("kw,metric", [
        ({"cv": 0}, "clock_drift_cv"),
        ({"drift_ratio": 0}, "thermal_variance"),
        ({"l2_l1_ratio": 0.0}, "cache_hierarchy_ratio"),
        ({"int_stdev": 0}, "jitter_cv"),
        ({"int_avg_ns": 0}, "jitter_cv"),
    ])
    def test_explicit_zero_is_marked_zero_not_invalid(self, kw, metric):
        """Producers use 0 as their own 'could not compute' value."""
        prof = extract(_producer_fp(**kw))
        assert prof.get("zero_metrics") == [metric]
        assert "invalid_metrics" not in prof

    def test_explicit_jitter_cv_nan_is_marked(self):
        fp = {"checks": {"instruction_jitter": {"data": {"cv": NAN}}}}
        assert extract(fp).get("invalid_metrics") == ["jitter_cv"]

    def test_zero_metric_is_flagged_but_not_penalised(self):
        """Lab G4/G5 legacy clients send thermal/jitter as 0.0 today."""
        rows = [(0.0123, 2.0), (0.0151, 2.2), (0.0109, 1.9)]
        profiles = [extract(_producer_fp(cv=c, drift_ratio=0, int_stdev=0, l2_l1_ratio=r))
                    for c, r in rows]
        review = temporal(_seq(profiles))
        assert review["reason"] == "temporal_consistent", review
        assert review["score"] == 1.0
        assert "zero_metric:thermal_variance" in review["flags"]
        assert "zero_metric:jitter_cv" in review["flags"]
        assert review["review_flag"] is False

    def test_one_invalid_sample_zeroes_score_and_flags_review(self):
        profiles = [extract(_producer_fp(cv=c, drift_ratio=d))
                    for c, d in ((0.05, 1.18), (0.07, 1.31), (0.04, 1.09))]
        profiles.append(extract(_producer_fp(cv=0.06, drift_ratio=NAN)))
        review = temporal(_seq(profiles))
        assert review["score"] == 0.0
        assert review["review_flag"] is True
        assert review["reason"] == "temporal_review_required"
        assert "invalid_metric:thermal_variance" in review["flags"]

    def test_invalid_metric_flagged_even_with_short_history(self):
        review = temporal(_seq([extract(_producer_fp(l2_l1_ratio=-3))]))
        assert review["reason"] == "temporal_review_required"
        assert review["score"] == 0.0

    def test_varied_honest_history_still_consistent(self):
        rows = [(0.05, 1.18, 40, 3.2), (0.07, 1.31, 46, 3.0), (0.04, 1.09, 37, 3.4),
                (0.06, 1.22, 43, 3.1)]
        profiles = [extract(_producer_fp(cv=c, drift_ratio=d, int_stdev=s, l2_l1_ratio=r))
                    for c, d, s, r in rows]
        review = temporal(_seq(profiles))
        assert review["reason"] == "temporal_consistent", review
        assert review["score"] == 1.0

    def test_legacy_rows_without_marker_behave_as_before(self):
        """Rows stored before this change carry 0.0 and no marker: excluded."""
        legacy = [{"clock_drift_cv": c, "thermal_variance": 0.0, "jitter_cv": 0.0,
                   "cache_hierarchy_ratio": 0.0} for c in (0.05, 0.07, 0.04)]
        review = temporal(_seq(legacy))
        assert review["reason"] == "temporal_consistent"
        assert set(review["check_scores"]) == {"clock_drift_cv"}
