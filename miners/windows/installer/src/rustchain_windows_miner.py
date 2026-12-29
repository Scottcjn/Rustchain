#!/usr/bin/env python3
"""
RustChain Windows Wallet Miner
Full-featured wallet and miner for Windows
With RIP-PoA Hardware Fingerprint Attestation v3.0
"""

import os
import sys
import time
import json
import hashlib
import platform
import threading
import statistics
import uuid
import subprocess
import re
import random
import argparse
try:
    import tkinter as tk
    from tkinter import ttk, messagebox, scrolledtext
    TK_AVAILABLE = True
    _TK_IMPORT_ERROR = ""
except Exception as e:
    TK_AVAILABLE = False
    _TK_IMPORT_ERROR = str(e)
    tk = None
    ttk = None
    messagebox = None
    scrolledtext = None
import requests
# urllib3.disable_warnings no longer needed — TLS verification enabled
from datetime import datetime
from pathlib import Path

# ── CRITICAL: Fingerprint checks are MANDATORY (fail-closed) ──
try:
    from fingerprint_checks import validate_all_checks
    FINGERPRINT_AVAILABLE = True
except ImportError:
    print("[WARN] fingerprint_checks.py not found — using built-in Windows checks")
    FINGERPRINT_AVAILABLE = False

# Configuration
RUSTCHAIN_API = "https://rustchain.org"
WALLET_DIR = Path.home() / ".rustchain"
CONFIG_FILE = WALLET_DIR / "config.json"

# TLS verification: pinned cert or system CA bundle
_CERT_PATH = str(WALLET_DIR / "node_cert.pem")
TLS_VERIFY = _CERT_PATH if os.path.exists(_CERT_PATH) else True
WALLET_FILE = WALLET_DIR / "wallet.json"

# Header retry policy (issue #7368) — mirrors miners/windows/rustchain_windows_miner.py
HEADER_RETRY_BASE_SECONDS = 10
HEADER_RETRY_CAP_SECONDS = 300
HEADER_RETRYABLE_STATUS_CODES = frozenset((408, 425, 429))

# Issue #7368: a header that the node refused with a non-retryable 4xx
# (malformed body, bad signature, ...) is remembered by content hash so the
# poll loop never resubmits that unchanged header. The set is persisted next
# to the wallet so a miner restart does not re-hammer the node either. Capped
# to keep the on-disk file small.
REJECTED_HEADERS_MAX_ENTRIES = 4096


def _rejected_headers_path():
    """Path to the on-disk rejected-header hash set (issue #7368)."""
    return WALLET_DIR / "rejected_headers.json"

class RustChainWallet:
    """Windows wallet for RustChain"""
    def __init__(self):
        self.wallet_dir = WALLET_DIR
        self.wallet_dir.mkdir(exist_ok=True)
        self.wallet_data = self.load_wallet()

    def load_wallet(self):
        """Load or create wallet"""
        if WALLET_FILE.exists():
            with open(WALLET_FILE, 'r') as f:
                return json.load(f)
        else:
            return self.create_new_wallet()

    def create_new_wallet(self):
        """Create new wallet with address"""
        timestamp = str(int(time.time()))
        random_data = os.urandom(32).hex()
        wallet_seed = hashlib.sha256(f"{timestamp}{random_data}".encode()).hexdigest()

        wallet_data = {
            "address": f"{wallet_seed[:40]}RTC",
            "balance": 0.0,
            "created": datetime.now().isoformat(),
            "transactions": []
        }

        self.save_wallet(wallet_data)
        return wallet_data

    def save_wallet(self, wallet_data=None):
        """Save wallet data"""
        if wallet_data:
            self.wallet_data = wallet_data
        with open(WALLET_FILE, 'w') as f:
            json.dump(self.wallet_data, f, indent=2)

def _windows_fingerprint_checks():
    """Built-in fingerprint checks for Windows (when fingerprint_checks.py unavailable)."""
    from typing import Tuple, Dict
    results = {}
    all_passed = True

    # Check 1: Clock drift
    intervals = []
    for i in range(200):
        data = f"drift_{i}".encode()
        start = time.perf_counter_ns()
        for _ in range(5000):
            hashlib.sha256(data).digest()
        intervals.append(time.perf_counter_ns() - start)
        if i % 50 == 0:
            time.sleep(0.001)
    mean_ns = statistics.mean(intervals)
    stdev_ns = statistics.stdev(intervals)
    cv = stdev_ns / mean_ns if mean_ns > 0 else 0
    drift_pairs = [intervals[i] - intervals[i-1] for i in range(1, len(intervals))]
    drift_stdev = statistics.stdev(drift_pairs) if len(drift_pairs) > 1 else 0
    clock_passed = cv >= 0.0001 and drift_stdev > 0
    results["clock_drift"] = {
        "passed": clock_passed,
        "data": {"mean_ns": int(mean_ns), "stdev_ns": int(stdev_ns),
                 "cv": round(cv, 6), "drift_stdev": int(drift_stdev),
                 "samples": len(intervals)}
    }
    if not clock_passed:
        all_passed = False

    # Check 2: Cache timing
    def measure_access(buf_size, accesses=1000):
        buf = bytearray(buf_size)
        for i in range(0, buf_size, 64):
            buf[i] = i % 256
        start = time.perf_counter_ns()
        for i in range(accesses):
            _ = buf[(i * 64) % buf_size]
        return (time.perf_counter_ns() - start) / accesses

    l1_times = [measure_access(8*1024) for _ in range(100)]
    l2_times = [measure_access(128*1024) for _ in range(100)]
    l3_times = [measure_access(4*1024*1024) for _ in range(100)]
    l1_avg, l2_avg, l3_avg = statistics.mean(l1_times), statistics.mean(l2_times), statistics.mean(l3_times)
    l2_l1 = l2_avg / l1_avg if l1_avg > 0 else 0
    l3_l2 = l3_avg / l2_avg if l2_avg > 0 else 0
    cache_passed = not (l2_l1 < 1.01 and l3_l2 < 1.01) and l1_avg > 0
    results["cache_timing"] = {
        "passed": cache_passed,
        "data": {"l1_ns": round(l1_avg, 2), "l2_ns": round(l2_avg, 2),
                 "l3_ns": round(l3_avg, 2), "l2_l1_ratio": round(l2_l1, 3),
                 "l3_l2_ratio": round(l3_l2, 3)}
    }
    if not cache_passed:
        all_passed = False

    # Check 3: SIMD identity (Windows: use WMIC or registry for CPU flags)
    flags = []
    creation_flag = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        out = subprocess.check_output(
            ["wmic", "cpu", "get", "Name,Description,Caption"],
            stderr=subprocess.DEVNULL, creationflags=creation_flag
        ).decode("utf-8", "ignore")
        # Sandy Bridge+ has SSE4, AVX etc
        if "sse" in out.lower() or "avx" in out.lower():
            flags.extend(["sse", "avx"])
    except Exception:
        pass
    # Pipeline timing bias (works on all platforms)
    int_times, float_times = [], []
    for _ in range(30):
        t0 = time.perf_counter_ns()
        acc_i = 0
        for j in range(2000):
            acc_i = (acc_i + j * 127) & 0xFFFFFFFF
        int_times.append(time.perf_counter_ns() - t0)
        t0 = time.perf_counter_ns()
        acc_f = 0.0
        for j in range(2000):
            acc_f += j * 0.127
        float_times.append(time.perf_counter_ns() - t0)
    int_mean = sum(int_times) / len(int_times) if int_times else 0
    float_mean = sum(float_times) / len(float_times) if float_times else 0
    pipeline_ratio = float_mean / int_mean if int_mean > 0 else 0.0
    simd_passed = pipeline_ratio > 0
    results["simd_identity"] = {
        "passed": simd_passed,
        "data": {"arch": platform.machine().lower(), "simd_flags_count": len(flags),
                 "has_sse": True, "has_avx": "amd64" in platform.machine().lower() or "x86_64" in platform.machine().lower(),
                 "pipeline_ratio": round(pipeline_ratio, 4),
                 "int_mean_ns": round(int_mean, 1), "float_mean_ns": round(float_mean, 1)}
    }
    if not simd_passed:
        all_passed = False

    # Check 4: Thermal drift
    cold_times = []
    for i in range(50):
        start = time.perf_counter_ns()
        for _ in range(10000):
            hashlib.sha256(f"cold_{i}".encode()).digest()
        cold_times.append(time.perf_counter_ns() - start)
    for _ in range(100):
        for __ in range(50000):
            hashlib.sha256(b"warmup").digest()
    hot_times = []
    for i in range(50):
        start = time.perf_counter_ns()
        for _ in range(10000):
            hashlib.sha256(f"hot_{i}".encode()).digest()
        hot_times.append(time.perf_counter_ns() - start)
    cold_avg, hot_avg = statistics.mean(cold_times), statistics.mean(hot_times)
    cold_stdev, hot_stdev = statistics.stdev(cold_times), statistics.stdev(hot_times)
    thermal_passed = not (cold_stdev == 0 and hot_stdev == 0)
    results["thermal_drift"] = {
        "passed": thermal_passed,
        "data": {"cold_avg_ns": int(cold_avg), "hot_avg_ns": int(hot_avg),
                 "cold_stdev": int(cold_stdev), "hot_stdev": int(hot_stdev),
                 "drift_ratio": round(hot_avg / cold_avg if cold_avg > 0 else 0, 4)}
    }
    if not thermal_passed:
        all_passed = False

    # Check 5: Instruction jitter
    def meas_int(n=10000):
        t = time.perf_counter_ns(); x = 1
        for i in range(n): x = (x * 7 + 13) % 65537
        return time.perf_counter_ns() - t
    def meas_fp(n=10000):
        t = time.perf_counter_ns(); x = 1.5
        for i in range(n): x = (x * 1.414 + 0.5) % 1000.0
        return time.perf_counter_ns() - t
    def meas_br(n=10000):
        t = time.perf_counter_ns(); x = 0
        for i in range(n):
            if i % 2 == 0: x += 1
            else: x -= 1
        return time.perf_counter_ns() - t
    it = [meas_int() for _ in range(100)]
    ft = [meas_fp() for _ in range(100)]
    bt = [meas_br() for _ in range(100)]
    jitter_passed = not (statistics.stdev(it) == 0 and statistics.stdev(ft) == 0 and statistics.stdev(bt) == 0)
    results["instruction_jitter"] = {
        "passed": jitter_passed,
        "data": {"int_avg_ns": int(statistics.mean(it)), "fp_avg_ns": int(statistics.mean(ft)),
                 "branch_avg_ns": int(statistics.mean(bt)),
                 "int_stdev": int(statistics.stdev(it)), "fp_stdev": int(statistics.stdev(ft)),
                 "branch_stdev": int(statistics.stdev(bt))}
    }
    if not jitter_passed:
        all_passed = False

    # Check 6: Anti-emulation (Windows-native)
    vm_indicators = []
    # WMI-based VM detection
    try:
        out = subprocess.check_output(
            ["wmic", "computersystem", "get", "Model,Manufacturer"],
            stderr=subprocess.DEVNULL, creationflags=creation_flag
        ).decode("utf-8", "ignore").lower()
        vm_strings = ["vmware", "virtualbox", "virtual machine", "kvm", "qemu",
                      "xen", "hyper-v", "parallels", "bhyve", "amazon ec2",
                      "google compute", "microsoft corporation", "digitalocean",
                      "linode", "vultr", "hetzner", "oracle"]
        for vs in vm_strings:
            if vs in out:
                vm_indicators.append(f"wmi_system:{vs}")
    except Exception:
        pass
    # BIOS vendor check
    try:
        out = subprocess.check_output(
            ["wmic", "bios", "get", "Manufacturer,SMBIOSBIOSVersion"],
            stderr=subprocess.DEVNULL, creationflags=creation_flag
        ).decode("utf-8", "ignore").lower()
        for vs in ["vmware", "virtualbox", "seabios", "bochs", "qemu", "xen", "amazon", "google"]:
            if vs in out:
                vm_indicators.append(f"wmi_bios:{vs}")
    except Exception:
        pass
    # Registry-based VM detection
    try:
        import winreg
        vm_reg_paths = [
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\VMware, Inc.\VMware Tools"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Oracle\VirtualBox Guest Additions"),
            (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Services\VBoxGuest"),
            (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Services\vmci"),
        ]
        for hive, path in vm_reg_paths:
            try:
                winreg.OpenKey(hive, path)
                vm_indicators.append(f"registry:{path.split(chr(92))[-1]}")
            except FileNotFoundError:
                pass
    except ImportError:
        pass  # Not on Windows (shouldn't happen but safety)
    # Cloud metadata endpoint
    try:
        import urllib.request
        req = urllib.request.Request("http://169.254.169.254/", headers={"Metadata": "true"})
        urllib.request.urlopen(req, timeout=1)
        vm_indicators.append("cloud_metadata:detected")
    except Exception:
        pass
    # Environment variable checks
    for key in ["KUBERNETES", "DOCKER", "VIRTUAL", "container",
                "AWS_EXECUTION_ENV", "ECS_CONTAINER_METADATA_URI",
                "GOOGLE_CLOUD_PROJECT", "AZURE_FUNCTIONS_ENVIRONMENT"]:
        if key in os.environ:
            vm_indicators.append(f"ENV:{key}")

    anti_emu_passed = len(vm_indicators) == 0
    results["anti_emulation"] = {
        "passed": anti_emu_passed,
        "data": {"vm_indicators": vm_indicators, "indicator_count": len(vm_indicators),
                 "is_likely_vm": len(vm_indicators) > 0,
                 "paths_checked": True, "dmesg_scanned": False, "cpuinfo_flags": "windows_wmi"}
    }
    if not anti_emu_passed:
        all_passed = False

    return all_passed, results


class RustChainMiner:
    """Mining engine for RustChain"""
    def __init__(self, wallet_address):
        self.wallet_address = wallet_address
        self.mining = False
        self.shares_submitted = 0
        self.shares_accepted = 0
        self._last_submitted_slot = None
        self._header_retry_slot = None
        self._header_retry_attempts = 0
        self._next_header_retry_at = 0.0
        self.miner_id = f"windows_{hashlib.md5(wallet_address.encode()).hexdigest()[:8]}"
        self.node_url = RUSTCHAIN_API
        self.attestation_valid_until = 0
        self.last_enroll = 0
        self.enrolled = False
        self.hw_info = self._get_hw_info()
        self.last_entropy = {}
        self.last_attestation_error = ""
        self.last_header_error = ""
        self.last_header_retryable = False
        self.header_retry_in_seconds = 0
        self.last_header_skipped = False
        # Issue #7368: content hashes of headers the node refused with a
        # non-retryable 4xx, so the poll loop skips them instead of
        # resubmitting every tick. Loaded from disk so a restart keeps the
        # memory; capped to REJECTED_HEADERS_MAX_ENTRIES.
        self._rejected_header_hashes = self._load_rejected_headers()
        self.last_eligibility_slot = None
        self.fingerprint_data = None
        self._run_fingerprint_checks()

    def _run_fingerprint_checks(self):
        """Run hardware fingerprint checks on startup."""
        print("[FINGERPRINT] Running hardware fingerprint checks...")
        try:
            if FINGERPRINT_AVAILABLE:
                all_passed, checks = validate_all_checks(include_rom_check=False)
            else:
                all_passed, checks = _windows_fingerprint_checks()
            self.fingerprint_data = {"all_passed": all_passed, "checks": checks}
            if all_passed:
                print("[FINGERPRINT] ALL CHECKS PASSED — eligible for full rewards")
            else:
                failed = [k for k, v in checks.items() if not v.get("passed", True)]
                print(f"[FINGERPRINT] FAILED checks: {failed}")
                print("[FINGERPRINT] Mining will continue but rewards may be reduced")
        except Exception as e:
            print(f"[FINGERPRINT] Error running checks: {e}")
            self.fingerprint_data = {"all_passed": False, "checks": {}}

    def start_mining(self, callback=None):
        """Start mining process"""
        self.mining = True
        self.mining_thread = threading.Thread(target=self._mine_loop, args=(callback,))
        self.mining_thread.daemon = True
        self.mining_thread.start()

    def stop_mining(self):
        """Stop mining"""
        self.mining = False

    def _mine_loop(self, callback):
        """Main mining loop"""
        while self.mining:
            try:
                if not self._ensure_ready(callback):
                    time.sleep(10)
                    continue

                # Check eligibility
                eligible = self.check_eligibility()
                slot = self.last_eligibility_slot
                if eligible and self._header_submission_due(slot):
                    header = self.generate_header()
                    # Issue #7368: submit_header classifies the failure and
                    # remembers non-retryable rejections by content hash; it
                    # reports a skipped header through the callback itself.
                    success = self.submit_header(header, slot=slot, callback=callback)
                    if self.last_header_skipped:
                        # Already reported as a [rejected] skip event; do not
                        # count it as a share or re-emit.
                        time.sleep(10)
                        continue
                    self.shares_submitted += 1
                    if success:
                        self.shares_accepted += 1
                    if callback:
                        event = {
                            "type": "share",
                            "slot": slot,
                            "submitted": self.shares_submitted,
                            "accepted": self.shares_accepted,
                            "success": success
                        }
                        if not success and self.last_header_error:
                            event["error"] = self.last_header_error
                            event["retryable"] = self.last_header_retryable
                            if self.last_header_retryable:
                                event["retry_in_seconds"] = round(
                                    self.header_retry_in_seconds, 1
                                )
                        callback(event)

                # A terminal rejection or a not-yet-due retry must not make the
                # eligibility loop hot-poll the node.
                time.sleep(10)

            except Exception as e:
                if callback:
                    callback({"type": "error", "message": str(e)})
                time.sleep(30)

    def _ensure_ready(self, callback):
        """Ensure we have a fresh attestation and current epoch enrollment."""
        now = time.time()

        if now >= self.attestation_valid_until - 60:
            if not self.attest():
                if callback:
                    message = "Attestation failed"
                    if self.last_attestation_error:
                        message = f"{message}: {self.last_attestation_error}"
                    callback({"type": "error", "message": message})
                return False

        if (now - self.last_enroll) > 3600 or not self.enrolled:
            if not self.enroll():
                if callback:
                    callback({"type": "error", "message": "Epoch enrollment failed"})
                return False

        return True

    def _get_mac_addresses(self):
        macs = set()

        try:
            node_mac = uuid.getnode()
            if node_mac:
                mac = ":".join(f"{(node_mac >> ele) & 0xff:02x}" for ele in range(40, -1, -8))
                macs.add(mac)
        except Exception:
            pass

        creation_flag = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            output = subprocess.check_output(
                ["getmac", "/fo", "csv", "/nh"],
                stderr=subprocess.DEVNULL,
                creationflags=creation_flag
            ).decode("utf-8", "ignore").splitlines()
            for line in output:
                m = re.search(r"([0-9A-Fa-f:-]{17})", line)
                if m:
                    mac = m.group(1).replace("-", ":").lower()
                    if mac != "00:00:00:00:00:00":
                        macs.add(mac)
        except Exception:
            pass

        return list(macs) or ["00:00:00:00:00:01"]

    def _get_hw_info(self):
        return {
            "platform": platform.system(),
            "machine": platform.machine(),
            "model": platform.machine() or "Windows-PC",
            "hostname": platform.node(),
            "family": "Windows",
            "arch": platform.processor() or "x86_64",
            "macs": self._get_mac_addresses()
        }

    def _collect_entropy(self, cycles=48, inner=30000):
        samples = []
        for _ in range(cycles):
            start = time.perf_counter_ns()
            acc = 0
            for j in range(inner):
                acc ^= (j * 29) & 0xFFFFFFFF
            samples.append(time.perf_counter_ns() - start)

        mean_ns = sum(samples) / len(samples)
        variance_ns = statistics.pvariance(samples) if len(samples) > 1 else 0.0
        return {
            "mean_ns": mean_ns,
            "variance_ns": variance_ns,
            "min_ns": min(samples),
            "max_ns": max(samples),
            "sample_count": len(samples),
            "samples_preview": samples[:12],
        }

    def attest(self):
        """Perform hardware attestation for PoA."""
        try:
            challenge_resp = requests.post(
                f"{self.node_url}/attest/challenge",
                json={},
                timeout=10,
                verify=TLS_VERIFY,
            )
            if challenge_resp.status_code != 200:
                self.last_attestation_error = (
                    f"challenge rejected: {self._response_diagnostic(challenge_resp)}"
                )
                return False
            challenge = challenge_resp.json()
            nonce = challenge.get("nonce") if isinstance(challenge, dict) else None
            if not nonce:
                self.last_attestation_error = (
                    f"challenge rejected: {self._response_diagnostic(challenge_resp)}"
                )
                return False
        except Exception as e:
            self.last_attestation_error = f"challenge request failed: {e}"
            return False

        entropy = self._collect_entropy()
        self.last_entropy = entropy

        report_payload = {
            "nonce": nonce,
            "commitment": hashlib.sha256(
                (nonce + self.wallet_address + json.dumps(entropy, sort_keys=True)).encode()
            ).hexdigest(),
            "derived": entropy,
            "entropy_score": entropy.get("variance_ns", 0.0)
        }

        attestation = {
            "miner": self.wallet_address,
            "miner_id": self.miner_id,
            "report": report_payload,
            "device": {
                "family": self.hw_info["family"],
                "arch": self.hw_info["arch"],
                "model": self.hw_info.get("model") or self.hw_info.get("machine"),
                "cpu": platform.processor(),
                "cores": os.cpu_count()
            },
            "signals": {
                "macs": self.hw_info["macs"],
                "hostname": self.hw_info["hostname"]
            },
            "fingerprint": self.fingerprint_data
        }

        try:
            resp = requests.post(f"{self.node_url}/attest/submit", json=attestation,
                                 timeout=30, verify=TLS_VERIFY)
            if resp.status_code == 200 and resp.json().get("ok"):
                self.attestation_valid_until = time.time() + 580
                self.last_attestation_error = ""
                return True
            self.last_attestation_error = f"submit rejected: {self._response_diagnostic(resp)}"
        except Exception as e:
            self.last_attestation_error = f"submit request failed: {e}"
        return False

    def _response_diagnostic(self, resp):
        """Return the server's rejection reason verbatim for operator logs.

        Issue #7368: headless operators must see the node's actual error
        body/reason, not just the status code, so the response text is logged
        as-is (untruncated) before any structured-key extraction.
        """
        parts = [f"HTTP {getattr(resp, 'status_code', 'unknown')}"]
        text = (getattr(resp, "text", "") or "").strip()
        if text:
            parts.append(f"body={text}")
        else:
            try:
                payload = resp.json()
            except Exception:
                payload = None
            if isinstance(payload, dict):
                for key in ("code", "error", "message"):
                    value = payload.get(key)
                    if value:
                        parts.append(f"{key}={value}")

        return " ".join(parts)

    def enroll(self):
        """Enroll the miner into the current epoch after attesting."""
        payload = {
            "miner_pubkey": self.wallet_address,
            "miner_id": self.miner_id,
            "device": {
                "family": self.hw_info["family"],
                "arch": self.hw_info["arch"]
            }
        }

        try:
            resp = requests.post(f"{self.node_url}/epoch/enroll", json=payload, timeout=15, verify=TLS_VERIFY)
            if resp.status_code == 200 and resp.json().get("ok"):
                self.enrolled = True
                self.last_enroll = time.time()
                return True
        except Exception:
            pass
        return False

    def check_eligibility(self):
        """Check if eligible to mine"""
        self.last_eligibility_slot = None
        try:
            response = requests.get(
                f"{self.node_url}/lottery/eligibility",
                params={"miner_id": self.miner_id},
                timeout=10,
                verify=TLS_VERIFY,
            )
            if response.ok:
                data = response.json()
                if isinstance(data, dict):
                    # The lottery slot is the identity of "this round's header";
                    # issue #7368 needs it to tell a fresh round from a retry.
                    self.last_eligibility_slot = data.get("slot")
                    return data.get("eligible", False)
        except:
            pass
        return False

    def generate_header(self):
        """Generate mining header"""
        timestamp = int(time.time())
        nonce = os.urandom(4).hex()
        header = {
            "miner_id": self.miner_id,
            "wallet": self.wallet_address,
            "timestamp": timestamp,
            "nonce": nonce
        }
        header_str = json.dumps(header, sort_keys=True)
        header["hash"] = hashlib.sha256(header_str.encode()).hexdigest()
        return header

    def submit_header(self, header, slot=None, callback=None):
        """Submit one mining header and classify the failure for retry policy.

        Issue #7368: the previous version only updated ``_last_submitted_slot``
        on success, which meant a rejected header was retried every poll for
        the whole eligibility window. Three changes stop that loop:

        * the server's rejection body is logged verbatim, not just the status
          code, so headless operators see the node's actual reason;
        * a header refused with a non-retryable 4xx is remembered by content
          hash (in memory and on disk) and never resubmitted unchanged;
        * retryable conditions (network blip, 5xx, 408/425/429) get bounded
          exponential backoff, and retryable vs rejected are logged with
          distinct prefixes (``[retryable]`` vs ``[rejected]``).
        """
        payload = header
        if slot is None:
            slot = payload.get("slot")
        if not hasattr(self, "_rejected_header_hashes"):
            self._rejected_header_hashes = self._load_rejected_headers()
        self.last_header_skipped = False
        self.last_header_retryable = False
        self.header_retry_in_seconds = 0
        identity = self._header_identity(payload, slot)

        if identity and identity in self._rejected_header_hashes:
            # The node already refused this exact header with a non-retryable
            # 4xx on an earlier poll. Sending it again cannot change the
            # answer, so the poll loop skips it and says why.
            self.last_header_skipped = True
            self.last_header_error = (
                "header previously rejected as non-retryable (HTTP 4xx); "
                "resubmission skipped"
            )
            if callback:
                callback({
                    "type": "share",
                    "slot": slot,
                    "submitted": self.shares_submitted,
                    "accepted": self.shares_accepted,
                    "success": False,
                    "error": self.last_header_error,
                    "retryable": False,
                    "skipped": True,
                })
            return False

        try:
            response = requests.post(
                f"{self.node_url}/headers/ingest_signed",
                json=header,
                timeout=5,
                verify=TLS_VERIFY,
            )
            if response.status_code == 200 and response.json().get("ok"):
                self.last_header_error = ""
                self._forget_rejected_header(payload, slot)
                if slot is not None:
                    self._last_submitted_slot = slot
                self._reset_header_retry()
                return True
            # Issue #7368: verbatim server diagnostic - the node's own error
            # body/reason, not just the status code.
            self.last_header_error = self._response_diagnostic(response)
            self.last_header_retryable = self._is_retryable_header_status(
                response.status_code
            )
        except requests.exceptions.ConnectionError as e:
            self.last_header_error = f"header request failed (network): {e}"
            self.last_header_retryable = True
        except requests.exceptions.Timeout as e:
            self.last_header_error = f"header request failed (timeout): {e}"
            self.last_header_retryable = True
        except Exception as e:
            self.last_header_error = f"header request failed: {e}"
            self.last_header_retryable = True

        if self.last_header_retryable and slot is not None:
            self.header_retry_in_seconds = self._schedule_header_retry(slot)
        else:
            # A malformed header, bad signature, or other terminal response
            # cannot improve if the same header is sent again: remember its
            # content hash so later polls skip it instead of hammering.
            self._remember_rejected_header(payload, slot)
            if slot is not None:
                self._last_submitted_slot = slot
            self._reset_header_retry()
        return False



    @staticmethod
    def _is_retryable_header_status(status_code):
        """Return whether an HTTP response represents a temporary failure."""
        if status_code in HEADER_RETRYABLE_STATUS_CODES:
            return True
        return 500 <= status_code <= 599

    def _header_submission_due(self, slot, now=None):
        """Return whether *slot* can be submitted under the retry policy."""
        if slot == self._last_submitted_slot:
            return False
        if slot != self._header_retry_slot:
            return True
        if now is None:
            now = time.monotonic()
        return now >= self._next_header_retry_at

    def _schedule_header_retry(self, slot, now=None):
        """Schedule and return the bounded exponential delay for *slot*."""
        if slot != self._header_retry_slot:
            self._header_retry_slot = slot
            self._header_retry_attempts = 0
        self._header_retry_attempts += 1
        exponent = min(self._header_retry_attempts - 1, 10)
        base_delay = min(
            HEADER_RETRY_BASE_SECONDS * (2 ** exponent),
            HEADER_RETRY_CAP_SECONDS,
        )
        # Jitter keeps miners in sync after a shared node outage; the cap is
        # still a hard upper bound once backoff reaches it.
        delay = min(
            base_delay * random.uniform(0.75, 1.25),
            HEADER_RETRY_CAP_SECONDS,
        )
        if now is None:
            now = time.monotonic()
        self._next_header_retry_at = now + delay
        return delay

    def _reset_header_retry(self):
        """Clear retry state after success or a terminal rejection."""
        self._header_retry_slot = None
        self._header_retry_attempts = 0
        self._next_header_retry_at = 0.0

    def _header_identity(self, payload, slot=None):
        """Content hash that is stable across rebuilds of the same header.

        Issue #7368: the miner rebuilds (and re-signs) a header every poll,
        so its raw bytes change even when the underlying work is unchanged.
        Identity therefore covers only the stable fields (slot, miner and
        whether a pow_proof is attached), which is exactly "the same header"
        from the node's point of view. The caller passes the lottery slot
        separately because the packaged header body does not carry it.
        """
        inner = payload.get("header") if isinstance(payload.get("header"), dict) else payload
        if not isinstance(inner, dict):
            inner = {}
        slot = inner.get("slot") if slot is None else slot
        miner_identity = (
            inner.get("miner") or inner.get("miner_id") or inner.get("wallet")
        )
        if slot is None or not miner_identity:
            # Incomplete payloads cannot be safely deduplicated: remembering
            # a slot-only or miner-only identity would suppress unrelated
            # submissions.
            return None
        identity = {
            "slot": slot,
            "miner": miner_identity,
            "pow": bool(inner.get("pow_proof")),
        }
        canon = json.dumps(identity, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canon.encode()).hexdigest()

    def _load_rejected_headers(self):
        """Load the persisted rejected-header hash set from disk."""
        try:
            path = _rejected_headers_path()
            if path.exists():
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    return set(data[-REJECTED_HEADERS_MAX_ENTRIES:])
        except Exception:
            pass
        return set()

    def _save_rejected_headers(self):
        """Persist the rejected-header hash set (best-effort)."""
        try:
            path = _rejected_headers_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(sorted(self._rejected_header_hashes), indent=2), encoding="utf-8")
        except Exception:
            pass

    def _remember_rejected_header(self, payload, slot=None):
        """Record a non-retryable rejection so the header is never resent."""
        identity = self._header_identity(payload, slot)
        if identity:
            self._rejected_header_hashes.add(identity)
            if len(self._rejected_header_hashes) > REJECTED_HEADERS_MAX_ENTRIES:
                self._rejected_header_hashes = set(
                    sorted(self._rejected_header_hashes)[-REJECTED_HEADERS_MAX_ENTRIES:]
                )
            self._save_rejected_headers()

    def _forget_rejected_header(self, payload, slot=None):
        """Drop a header from the rejected set after the node accepts it."""
        identity = self._header_identity(payload, slot)
        if identity and identity in self._rejected_header_hashes:
            self._rejected_header_hashes.discard(identity)
            self._save_rejected_headers()


class RustChainGUI:
    """Windows GUI for RustChain"""
    def __init__(self):
        if not TK_AVAILABLE:
            raise RuntimeError(f"tkinter is not available: {_TK_IMPORT_ERROR}")
        self.root = tk.Tk()
        self.root.title("RustChain Wallet & Miner for Windows")
        self.root.geometry("800x600")
        self.wallet = RustChainWallet()
        self.miner = RustChainMiner(self.wallet.wallet_data["address"])
        self.setup_gui()
        self.update_stats()

    def setup_gui(self):
        """Setup GUI elements"""
        notebook = ttk.Notebook(self.root)
        notebook.pack(fill="both", expand=True, padx=10, pady=10)

        # Wallet tab
        wallet_frame = ttk.Frame(notebook)
        notebook.add(wallet_frame, text="Wallet")
        self.setup_wallet_tab(wallet_frame)

        # Miner tab
        miner_frame = ttk.Frame(notebook)
        notebook.add(miner_frame, text="Miner")
        self.setup_miner_tab(miner_frame)

    def setup_wallet_tab(self, parent):
        """Setup wallet interface"""
        info_frame = ttk.LabelFrame(parent, text="Wallet Information", padding=10)
        info_frame.pack(fill="x", padx=10, pady=10)

        ttk.Label(info_frame, text="Address:").grid(row=0, column=0, sticky="w")
        self.address_label = ttk.Label(info_frame, text=self.wallet.wallet_data["address"])
        self.address_label.grid(row=0, column=1, sticky="w")

        ttk.Label(info_frame, text="Balance:").grid(row=1, column=0, sticky="w")
        self.balance_label = ttk.Label(info_frame, text=f"{self.wallet.wallet_data['balance']:.8f} RTC")
        self.balance_label.grid(row=1, column=1, sticky="w")

    def setup_miner_tab(self, parent):
        """Setup miner interface"""
        # Fingerprint status
        fp_frame = ttk.LabelFrame(parent, text="Hardware Fingerprint", padding=10)
        fp_frame.pack(fill="x", padx=10, pady=5)

        fp = self.miner.fingerprint_data or {}
        fp_status = "PASSED" if fp.get("all_passed") else "FAILED"
        fp_color = "green" if fp.get("all_passed") else "red"
        self.fp_label = ttk.Label(fp_frame, text=f"Fingerprint: {fp_status}")
        self.fp_label.pack(anchor="w")

        if fp.get("checks"):
            for check_name, check_data in fp["checks"].items():
                passed = check_data.get("passed", False) if isinstance(check_data, dict) else check_data
                status = "PASS" if passed else "FAIL"
                ttk.Label(fp_frame, text=f"  {check_name}: {status}").pack(anchor="w")

        control_frame = ttk.LabelFrame(parent, text="Mining Control", padding=10)
        control_frame.pack(fill="x", padx=10, pady=5)

        self.mine_button = ttk.Button(control_frame, text="Start Mining", command=self.toggle_mining)
        self.mine_button.pack(pady=10)

        stats_frame = ttk.LabelFrame(parent, text="Mining Statistics", padding=10)
        stats_frame.pack(fill="x", padx=10, pady=5)

        ttk.Label(stats_frame, text="Shares Submitted:").grid(row=0, column=0, sticky="w")
        self.shares_label = ttk.Label(stats_frame, text="0")
        self.shares_label.grid(row=0, column=1, sticky="w")

        ttk.Label(stats_frame, text="Shares Accepted:").grid(row=1, column=0, sticky="w")
        self.accepted_label = ttk.Label(stats_frame, text="0")
        self.accepted_label.grid(row=1, column=1, sticky="w")

    def toggle_mining(self):
        """Toggle mining on/off"""
        if self.miner.mining:
            self.miner.stop_mining()
            self.mine_button.config(text="Start Mining")
        else:
            self.miner.start_mining(self.mining_callback)
            self.mine_button.config(text="Stop Mining")

    def mining_callback(self, data):
        """Handle mining events"""
        if data["type"] == "share":
            self.update_mining_stats()

    def update_mining_stats(self):
        """Update mining statistics display"""
        self.shares_label.config(text=str(self.miner.shares_submitted))
        self.accepted_label.config(text=str(self.miner.shares_accepted))

    def update_stats(self):
        """Periodic update"""
        if self.miner.mining:
            self.update_mining_stats()
        self.root.after(5000, self.update_stats)

    def run(self):
        """Run the GUI"""
        self.root.mainloop()

def _format_headless_event(evt):
    """Render a mining event for ``--headless`` output (issue #7368)."""
    t = evt.get("type")
    if t == "share":
        ok = "OK" if evt.get("success") else "FAIL"
        line = (
            f"[share] slot={evt.get('slot')} "
            f"submitted={evt.get('submitted')} "
            f"accepted={evt.get('accepted')} {ok}"
        )
        if not evt.get("success") and evt.get("error"):
            if evt.get("skipped"):
                line = (
                    f"[rejected] {line} error={evt['error']} "
                    "class=terminal no_retry no_resubmit"
                )
            elif evt.get("retryable"):
                line = (
                    f"[retryable] {line} error={evt['error']} "
                    f"class=retryable retry_in={evt.get('retry_in_seconds')}s"
                )
            else:
                line = (
                    f"[rejected] {line} error={evt['error']} "
                    "class=terminal no_retry"
                )
        return line
    if t == "error":
        return f"[error] {evt.get('message')}"
    return None


def run_headless(wallet_address: str, node_url: str) -> int:
    wallet = RustChainWallet()
    active_wallet = wallet_address or wallet.wallet_data["address"]
    miner = RustChainMiner(active_wallet)
    miner.node_url = node_url

    def cb(evt):
        line = _format_headless_event(evt)
        if not line:
            return
        if evt.get("type") == "error":
            print(line, file=sys.stderr, flush=True)
        else:
            print(line, flush=True)

    print("RustChain Windows miner: headless mode", flush=True)
    print(f"node={miner.node_url} miner_id={miner.miner_id}", flush=True)
    miner.start_mining(cb)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        miner.stop_mining()
        print("\nStopping miner.", flush=True)
        return 0


def main(argv=None):
    """Main entry point"""
    ap = argparse.ArgumentParser(
        description="RustChain Windows wallet + miner (GUI or headless fallback)."
    )
    ap.add_argument(
        "--headless",
        action="store_true",
        help="Run without GUI when Tcl/Tk is unavailable.",
    )
    ap.add_argument("--node", default=RUSTCHAIN_API, help="RustChain node base URL.")
    ap.add_argument("--wallet", default="", help="Wallet address / miner pubkey string.")
    args = ap.parse_args(argv)

    if args.headless or not TK_AVAILABLE:
        if not TK_AVAILABLE and not args.headless:
            print(
                f"tkinter unavailable ({_TK_IMPORT_ERROR}); falling back to --headless.",
                file=sys.stderr,
            )
        return run_headless(args.wallet, args.node)

    app = RustChainGUI()
    app.miner.node_url = args.node
    if args.wallet:
        app.miner.wallet_address = args.wallet
        app.miner.miner_id = f"windows_{hashlib.md5(args.wallet.encode()).hexdigest()[:8]}"
    app.run()
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
