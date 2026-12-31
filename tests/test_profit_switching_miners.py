# SPDX-License-Identifier: MIT
"""Unit tests for profit-switching dual-mining integration (bounty #463)."""

import json
from unittest.mock import MagicMock, patch

import pytest

from miners.clawrtc import pow_miners


def _mock_response(payload, status_code: int = 200) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload
    resp.content = json.dumps(payload).encode("utf-8")
    return resp


class TestProfitSwitchingRegistry:
    def test_all_seven_supported_switchers_registered(self):
        expected = {
            "nicehash", "moneroocean", "kryptex",
            "awesomeminer", "prohashing", "minerstat", "hiveos",
        }
        assert expected.issubset(set(pow_miners.PROFIT_SWITCHING_MINERS.keys()))
        assert expected.issubset(set(pow_miners.get_supported_chains()))
        for name in expected:
            assert pow_miners.get_chain_info(name) is not None

    def test_normalize_algo_coin_maps_dynamic_algorithms(self):
        assert pow_miners.normalize_algo_coin("DaggerHashimoto") == ("daggerhashimoto", "ethash-auto")
        assert pow_miners.normalize_algo_coin("kawpow") == ("kawpow", "rvn")
        assert pow_miners.normalize_algo_coin("rx/0") == ("randomx", "monero")
        assert pow_miners.normalize_algo_coin("astrobwt/v2") == ("astrobwt", "dero")
        assert pow_miners.normalize_algo_coin("ghostrider", "RTM") == ("ghostrider", "rtm")


class TestNiceHashAndAwesomeMinerDetection:
    def test_nicehash_excavator_api_selects_highest_speed_algo(self, monkeypatch):
        payload = {
            "algorithms": [
                {"name": "kawpow", "speed": 24_500_000.0},
                {"name": "daggerhashimoto", "speed": 61_200_000.0},
            ]
        }
        monkeypatch.setattr(pow_miners, "_get_running_processes", lambda: "excavator.exe")
        monkeypatch.setattr(pow_miners, "_check_port_open", lambda port, host="127.0.0.1": port == 18000)
        with patch("requests.get", return_value=_mock_response(payload)):
            detected = pow_miners.detect_profit_switching_miners()
            proof = pow_miners.generate_pow_proof("nicehash", "nonce-nh-1")

        nh = next(d for d in detected if d["switcher"] == "nicehash")
        assert nh["algo"] == "daggerhashimoto" and nh["active_coin"] == "ethash-auto"
        assert nh["hashrate"] == pytest.approx(61_200_000.0)
        assert proof is not None and proof["bonus_multiplier"] == 1.5
        assert proof["proof_type"] == "local_api" and len(proof["nonce_binding"]) == 64

    def test_awesomeminer_parses_speed_info_units(self, monkeypatch):
        payload = {"gpuMiners": [{"algorithm": "KawPow", "coin": "RVN", "speedInfo": "32.5 MH/s"}]}
        monkeypatch.setattr(pow_miners, "_get_running_processes", lambda: "awesomeminer.exe")
        monkeypatch.setattr(pow_miners, "_check_port_open", lambda port, host="127.0.0.1": port == 17790)
        with patch("requests.get", return_value=_mock_response(payload)):
            proof = pow_miners.generate_profit_switching_proof("awesomeminer", "nonce-am-1")

        assert proof is not None
        assert proof["algo"] == "kawpow" and proof["active_coin"] == "rvn"
        assert proof["hashrate"] == pytest.approx(32_500_000.0)
        assert proof["bonus_multiplier"] == 1.5


class TestMoneroOceanKryptexProhashingMinerstatHiveOS:
    def test_moneroocean_xmrig_cmdline_and_local_summary(self, monkeypatch):
        ps_line = "xmrig --url=gulf.moneroocean.stream:10128 --user=44AFFq5k"
        summary = {"algo": "ghostrider", "hashrate": {"total": [1840.5, 1820.0]}, "connection": {"pool": "gulf.moneroocean.stream:10128"}}
        monkeypatch.setattr(pow_miners, "_get_running_processes", lambda: ps_line)
        monkeypatch.setattr(pow_miners, "_check_port_open", lambda port, host="127.0.0.1": port == 18088)
        with patch("requests.get", return_value=_mock_response(summary)):
            detected = pow_miners.detect_profit_switching_miners()
            proof = pow_miners.generate_pow_proof("moneroocean", "nonce-mo-1")

        mo = next(d for d in detected if d["switcher"] == "moneroocean")
        assert mo["process_found"] is True and mo["matched_process"] == "moneroocean"
        assert proof is not None and proof["algo"] == "ghostrider"
        assert proof["active_coin"] == "raptoreum" and proof["bonus_multiplier"] == 1.5

    def test_moneroocean_prohashing_and_minerstat_pool_fallbacks(self, monkeypatch):
        monkeypatch.setattr(pow_miners, "_get_running_processes", lambda: "")
        monkeypatch.setattr(pow_miners, "_check_port_open", lambda port, host="127.0.0.1": False)
        now_ts = int(pow_miners.time.time())

        with patch("requests.get", return_value=_mock_response({"hash": 2400.0, "hash2": 3150.0, "lastHash": now_ts - 30})):
            mo_proof = pow_miners.generate_pow_proof("moneroocean", "n-mo", pool_address="44AFFq5k")
        assert mo_proof is not None and mo_proof["proof_type"] == "pool_account" and mo_proof["bonus_multiplier"] == 1.3

        with patch("requests.get", return_value=_mock_response({"data": {"algorithm": "kheavyhash", "coin": "KAS", "hashrate": 95_000_000.0}})):
            ph_proof = pow_miners.generate_pow_proof("prohashing", "n-ph", pool_address="ph-api-key")
        assert ph_proof is not None and ph_proof["algo"] == "kheavyhash" and ph_proof["bonus_multiplier"] == 1.3

        ms_payload = {"RIG01": {"mining": {"crypto": "ERG", "algo": "autolykos2", "hashrate": "120 MH/s"}}}
        with patch("requests.get", return_value=_mock_response(ms_payload)):
            ms_proof = pow_miners.generate_pow_proof("minerstat", "n-ms", pool_address="ms-token")
        assert ms_proof is not None and ms_proof["algo"] == "autolykos2" and ms_proof["hashrate"] == pytest.approx(120_000_000.0)

    def test_hiveos_run_dir_and_kryptex_process_fallback(self, tmp_path, monkeypatch):
        (tmp_path / "khs").write_text("48500\n", encoding="utf-8")
        (tmp_path / "miner_status.json").write_text(json.dumps({"algo": "autolykos2", "coin": "ERG"}), encoding="utf-8")
        monkeypatch.setenv("HIVEOS_RUN_DIR", str(tmp_path))
        monkeypatch.setattr(pow_miners, "_get_running_processes", lambda: "kryptex.exe")
        monkeypatch.setattr(pow_miners, "_check_port_open", lambda port, host="127.0.0.1": False)

        hive_proof = pow_miners.generate_pow_proof("hiveos", "nonce-hive-1")
        assert hive_proof is not None and hive_proof["algo"] == "autolykos2" and hive_proof["bonus_multiplier"] == 1.5

        kr_proof = pow_miners.generate_pow_proof("kryptex", "nonce-kr-1")
        assert kr_proof is not None and kr_proof["proof_type"] == "process_only" and kr_proof["bonus_multiplier"] == 1.15


class TestDynamicCoinSwitchingAcrossCycles:
    def test_tracker_handles_coin_switching_across_attestation_cycles(self, monkeypatch):
        monkeypatch.setattr(pow_miners, "_get_running_processes", lambda: "excavator.exe")
        monkeypatch.setattr(pow_miners, "_check_port_open", lambda port, host="127.0.0.1": port == 18000)
        cycle_payloads = [
            {"algorithms": [{"name": "daggerhashimoto", "speed": 60_000_000.0}]},
            {"algorithms": [{"name": "kawpow", "speed": 28_000_000.0}]},
            {"algorithms": [{"name": "kawpow", "speed": 28_500_000.0}]},
            {"algorithms": [{"name": "kheavyhash", "speed": 450_000_000.0}]},
        ]
        tracker = pow_miners.ProfitSwitchingTracker()
        with patch("requests.get", side_effect=[_mock_response(p) for p in cycle_payloads]):
            p1 = tracker.step_cycle("nonce-c1", switcher="nicehash")
            p2 = tracker.step_cycle("nonce-c2", switcher="nicehash")
            p3 = tracker.step_cycle("nonce-c3", switcher="nicehash")
            p4 = tracker.step_cycle("nonce-c4", switcher="nicehash")

        assert p1 is not None and p1["cycle_index"] == 1 and p1["switched"] is False
        assert p2 is not None and p2["algo"] == "kawpow" and p2["switched"] is True and p2["switch_count"] == 1
        assert p3 is not None and p3["switched"] is False and p3["switch_count"] == 1
        assert p4 is not None and p4["algo"] == "kheavyhash" and p4["switched"] is True and p4["switch_count"] == 2
        assert p4["bonus_multiplier"] == 1.5 and p4["nonce_binding"] != p2["nonce_binding"]
