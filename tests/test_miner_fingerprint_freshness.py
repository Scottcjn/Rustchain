# SPDX-License-Identifier: MIT
"""Fingerprint checks are re-measured for every attestation.

The node's temporal-consistency gate flags repeated identical profiles as
frozen_profile and cuts the antiquity bonus. The miners measured once and
reused the startup result behind `not self.fingerprint_data`; these tests pin
the per-attestation refresh and its transient-failure retry.
"""

import ast
import importlib.util
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]

MINERS = [
    pytest.param("miners/linux/rustchain_linux_miner.py", "LocalMiner", id="linux"),
    pytest.param("miners/power8/rustchain_power8_miner.py", "LocalMiner", id="power8"),
    pytest.param("miners/macos/rustchain_mac_miner_v2.5.py", "MacMiner", id="macos-v2.5"),
    pytest.param(
        "miners/macos/intel/rustchain_mac_miner_v2.4.py", "MacMiner", id="macos-v2.4-intel"
    ),
    pytest.param("miners/macos/rustchain_mac_miner_v2.4.py", "MacMiner", id="macos-v2.4"),
    pytest.param(
        "miners/windows/installer/src/rustchain_windows_miner.py",
        "RustChainMiner",
        id="windows-installer",
    ),
]


def _load(rel):
    path = PROJECT_ROOT / rel
    name = "fp_freshness_" + rel.replace("/", "_").replace(".", "_")
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _fresh_miner(rel, cls_name):
    mod = _load(rel)
    cls = getattr(mod, cls_name)
    miner = cls.__new__(cls)
    # Stale cached data present: this is what the old guard skipped on.
    miner.fingerprint_passed = True
    miner.fingerprint_data = {
        "all_passed": True,
        "checks": {"clock_drift": {"passed": True, "data": {"cv": 0.5}}},
    }
    return miner


@pytest.mark.parametrize("rel,cls_name", MINERS)
def test_refresh_measures_fresh_even_when_data_exists(rel, cls_name):
    miner = _fresh_miner(rel, cls_name)
    runs = []

    def fake_run():
        runs.append(1)
        miner.fingerprint_passed = True
        miner.fingerprint_data = {
            "all_passed": True,
            "checks": {"clock_drift": {"passed": True, "data": {"cv": 0.01 * len(runs)}}},
        }

    miner._run_fingerprint_checks = fake_run

    miner._refresh_fingerprint_checks()
    first = miner.fingerprint_data
    miner._refresh_fingerprint_checks()
    second = miner.fingerprint_data

    assert len(runs) == 2
    assert first != second


@pytest.mark.parametrize("rel,cls_name", MINERS)
def test_transient_timing_failure_is_retried(rel, cls_name):
    miner = _fresh_miner(rel, cls_name)
    runs = []

    def fake_run():
        runs.append(1)
        if len(runs) == 1:
            miner.fingerprint_passed = False
            miner.fingerprint_data = {
                "all_passed": False,
                "checks": {
                    "cache_timing": {"passed": False},
                    "clock_drift": {"passed": True},
                },
            }
        else:
            miner.fingerprint_passed = True
            miner.fingerprint_data = {
                "all_passed": True,
                "checks": {
                    "cache_timing": {"passed": True},
                    "clock_drift": {"passed": True},
                },
            }

    miner._run_fingerprint_checks = fake_run

    miner._refresh_fingerprint_checks()

    assert len(runs) == 2
    assert miner.fingerprint_data["all_passed"] is True


@pytest.mark.parametrize("rel,cls_name", MINERS)
def test_deterministic_failure_is_not_retried(rel, cls_name):
    miner = _fresh_miner(rel, cls_name)
    runs = []

    def fake_run():
        runs.append(1)
        miner.fingerprint_passed = False
        miner.fingerprint_data = {
            "all_passed": False,
            "checks": {
                "anti_emulation": {"passed": False},
                "cache_timing": {"passed": True},
            },
        }

    miner._run_fingerprint_checks = fake_run

    miner._refresh_fingerprint_checks()

    assert len(runs) == 1


@pytest.mark.parametrize("rel,cls_name", MINERS)
def test_persistent_transient_failure_is_bounded(rel, cls_name):
    miner = _fresh_miner(rel, cls_name)
    runs = []

    def fake_run():
        runs.append(1)
        miner.fingerprint_passed = False
        miner.fingerprint_data = {
            "all_passed": False,
            "checks": {"thermal_drift": {"passed": False}},
        }

    miner._run_fingerprint_checks = fake_run

    miner._refresh_fingerprint_checks()

    assert len(runs) == 3


@pytest.mark.parametrize("rel,cls_name", MINERS)
def test_attest_refreshes_fingerprint_checks(rel, cls_name):
    source = (PROJECT_ROOT / rel).read_text(encoding="utf-8")
    tree = ast.parse(source)
    cls = next(
        node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == cls_name
    )
    attest = next(
        node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name == "attest"
    )
    segment = ast.get_source_segment(source, attest)

    assert "self._refresh_fingerprint_checks()" in segment
    assert "not self.fingerprint_data" not in segment
    assert "if self.fingerprint_data is None" not in segment


def test_linux_attest_submits_fresh_fingerprints_on_every_call(monkeypatch):
    mod = _load("miners/linux/rustchain_linux_miner.py")
    monkeypatch.setattr(mod, "CRYPTO_AVAILABLE", False)
    monkeypatch.setattr(mod, "FINGERPRINT_AVAILABLE", False)
    monkeypatch.setattr(mod, "get_hardware_serial", lambda: "test-serial")

    miner = mod.LocalMiner(wallet="RTC-test-wallet", persist_key=False)
    miner.warthog = None
    hw = {
        "family": "x86",
        "arch": "ivy_bridge",
        "cpu": "Test CPU",
        "cores": 4,
        "memory_gb": 16,
        "serial": "test-serial",
        "hostname": "test-host",
        "macs": ["00:11:22:33:44:55"],
        "mac": "00:11:22:33:44:55",
        "machine": "x86_64",
    }
    def fake_get_hw_info():
        miner.hw_info = hw
        return hw

    monkeypatch.setattr(miner, "_get_hw_info", fake_get_hw_info)
    monkeypatch.setattr(miner, "_collect_entropy", lambda: {"variance_ns": 1.0})
    monkeypatch.setattr(miner, "_miner_id", lambda: "x86-test-host")

    monkeypatch.setattr(mod, "FINGERPRINT_AVAILABLE", True)
    calls = []

    def fake_validate():
        calls.append(1)
        return True, {
            "clock_drift": {"passed": True, "data": {"cv": round(0.01 * len(calls), 4)}}
        }

    monkeypatch.setattr(mod, "validate_all_checks", fake_validate)

    class FakeResponse:
        status_code = 200
        text = ""

        def __init__(self, body):
            self._body = body

        def json(self):
            return self._body

    submissions = []

    def fake_post(path, action, json=None, **kwargs):
        if path == "/attest/challenge":
            return FakeResponse({"nonce": "ab" * 32})
        if path == "/attest/submit":
            submissions.append(json)
            return FakeResponse({"ok": True})
        raise AssertionError(f"unexpected POST {path}")

    monkeypatch.setattr(miner, "_post", fake_post)

    assert miner.attest() is True
    assert miner.attest() is True

    assert len(calls) == 2
    cvs = [
        payload["fingerprint"]["checks"]["clock_drift"]["data"]["cv"]
        for payload in submissions
    ]
    assert cvs == [0.01, 0.02]
