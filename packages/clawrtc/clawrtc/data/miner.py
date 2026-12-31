#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""
RustChain Windows Wallet Miner
Full-featured wallet and miner for Windows

Includes Zephyr (RandomX) dual-mining integration.
See: https://github.com/Scottcjn/rustchain-bounties/issues/461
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
try:
    import tkinter as tk
    from tkinter import ttk, messagebox, scrolledtext
    TK_AVAILABLE = True
    _TK_IMPORT_ERROR = ""
except ImportError as e:
    TK_AVAILABLE = False
    _TK_IMPORT_ERROR = str(e)
    tk = None
    ttk = None
    messagebox = None
    scrolledtext = None
import requests
from datetime import datetime
from pathlib import Path
import argparse

# ── RIP-PoA hardware fingerprint module ──
# Optional import — if absent the miner still runs, but the server enrolls
# it at VM-tier weight (1e-9) for not submitting fingerprint data. This was
# previously dropped in a refactor and produced silent earning regressions
# for every v3.1.0/v3.1.1-bundled install. Restored 2026-05-28 for v3.1.2.
try:
    from fingerprint_checks import validate_all_checks
    FINGERPRINT_AVAILABLE = True
    _FP_IMPORT_ERROR = ""
except ImportError as e:
    FINGERPRINT_AVAILABLE = False
    _FP_IMPORT_ERROR = str(e)
    validate_all_checks = None

# ── Ed25519 signing ──
# Required: the node refuses half-signed attestations and unsigned enrolments,
# so without miner_crypto.py and PyNaCl the miner stops (see _load_keypair).
try:
    from miner_crypto import (
        NACL_AVAILABLE as CRYPTO_AVAILABLE, canonical_json, get_or_create_keypair, sign_payload,
    )
except ImportError:
    CRYPTO_AVAILABLE = False

# Configuration
RUSTCHAIN_API = "https://rustchain.org"
WALLET_DIR = Path.home() / ".rustchain"
CONFIG_FILE = WALLET_DIR / "config.json"
WALLET_FILE = WALLET_DIR / "wallet.json"
RTC_WALLET_FILE = Path.home() / ".clawrtc" / "wallets" / "default.json"  # from `clawrtc wallet create`

# Wait after a refusal or a failed connection: doubled each time, up to the maximum.
RETRY_FIRST_SECONDS = 10
RETRY_MAX_SECONDS = 600

# Refusals the node only gives as a code, or words for developers.
PLAIN_REASONS = {
    "SIGNING_KEY_MISMATCH": "this wallet name already belongs to another key. Choose another name, "
                            "or restore the key file it was first used with",
    "vm_oui_denied": "the network card belongs to a virtual machine",
    "mac_churn": "this wallet name was used with too many network cards in 24 hours",
}
PLAIN_REASONS["PUBKEY_MISMATCH"] = PLAIN_REASONS["SIGNING_KEY_MISMATCH"]

# ---------------------------------------------------------------------------
# Zephyr dual-mining configuration
# Zephyr is a privacy coin using the RandomX algorithm (same as Monero).
# Its daemon is 'zephyrd' and the standard JSON-RPC port is 17767.
# XMRig is the most common miner used for RandomX coins including Zephyr.
# ---------------------------------------------------------------------------
ZEPHYR_PROCESS_NAMES = ["xmrig", "zephyrd"]
ZEPHYR_RPC_URL       = "http://localhost:17767/json_rpc"
ZEPHYR_RPC_TIMEOUT   = 5   # seconds — fast timeout so miner loop doesn't stall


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


class RustChainMiner:
    """
    Mining engine for RustChain.

    Supports optional Zephyr (RandomX) dual-mining: when xmrig or zephyrd is
    detected running alongside the RustChain miner, a pow_proof block is
    included in the attestation and header submissions. This qualifies the
    miner for the PoW bonus multiplier on RTC rewards at zero additional
    compute cost — the Zephyr miner retains 100% of its CPU for hashing.
    """

    def __init__(self, wallet_address):
        self.wallet_address = wallet_address
        self.mining = False
        self.shares_submitted = 0
        self.shares_accepted = 0
        self.miner_id = f"windows_{hashlib.md5(wallet_address.encode()).hexdigest()[:8]}"
        self.node_url = RUSTCHAIN_API
        self.attestation_valid_until = 0
        self.last_enroll = 0
        self.enrolled = False
        self.hw_info = self._get_hw_info()
        self.last_entropy = {}
        self.last_attestation_error = ""
        # Surfaced fingerprint status — non-empty string means the miner is
        # submitting NO fingerprint and will be enrolled at VM-tier weight
        # (1e-9), i.e. earning ~zero. Shown loudly every attest cycle.
        self.last_fingerprint_warning = ""

        # Zephyr dual-mining state — detected once per attest() cycle
        self._pow_proof = None

        # Failures in a row, and the last reason shown to the user
        self.failures = 0
        self.last_reason = ""
        self.last_enroll_error = ""

        self.keypair = self._load_keypair()

    def _load_keypair(self):
        """Return the key the node expects for this wallet name.

        A plain name belongs to the first key that signs for it. An RTC address
        is only accepted with the wallet key it was made from.
        """
        if not CRYPTO_AVAILABLE:
            raise SystemExit("The miner cannot sign without miner_crypto.py and PyNaCl. Run: clawrtc install")
        if not re.fullmatch(r"RTC[0-9a-f]{40}", self.wallet_address):
            return get_or_create_keypair()
        try:
            wallet = json.loads(RTC_WALLET_FILE.read_text())
            address = "RTC" + hashlib.sha256(bytes.fromhex(wallet["public_key"])).hexdigest()[:40]
            if address == self.wallet_address:
                return {"private_key": wallet["private_key"], "public_key": wallet["public_key"]}
        except (OSError, ValueError, KeyError, TypeError):
            pass
        raise SystemExit(
            f"{self.wallet_address} can only mine with its own wallet key, and {RTC_WALLET_FILE} "
            f"does not hold it. Copy that wallet file here, or choose a plain wallet name."
        )

    # -----------------------------------------------------------------------
    # ZEPHYR DUAL-MINING METHODS
    # -----------------------------------------------------------------------

    def _detect_zephyr_processes(self) -> dict:
        """
        Checks whether xmrig or zephyrd are currently running using psutil
        if available, falling back to a platform-appropriate process list
        command if psutil is not installed.

        Returns a dict mapping each process name to True/False.
        e.g. {"xmrig": True, "zephyrd": False}
        """
        found = {name: False for name in ZEPHYR_PROCESS_NAMES}

        try:
            import psutil
            for proc in psutil.process_iter(["name"]):
                try:
                    proc_name = proc.info["name"].lower()
                    for target in ZEPHYR_PROCESS_NAMES:
                        if target in proc_name:
                            found[target] = True
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
            return found

        except ImportError:
            # psutil not available — fall back to tasklist on Windows
            try:
                creation_flag = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                output = subprocess.check_output(
                    ["tasklist", "/fo", "csv", "/nh"],
                    stderr=subprocess.DEVNULL,
                    creationflags=creation_flag,
                    timeout=5
                ).decode("utf-8", "ignore").lower()
                for target in ZEPHYR_PROCESS_NAMES:
                    if target in output:
                        found[target] = True
            except Exception:
                pass
            return found

    def _query_zephyr_rpc(self) -> dict | None:
        """
        Queries the local Zephyr node's JSON-RPC endpoint for 'get_info'.

        Returns the result dict on success, None on any failure.
        A short timeout is used deliberately — if the node isn't running or
        reachable, we degrade gracefully rather than stalling the mine loop.
        """
        payload = {
            "jsonrpc": "2.0",
            "id":      1,
            "method":  "get_info",
            "params":  {}
        }
        try:
            resp = requests.post(
                ZEPHYR_RPC_URL,
                headers={"Content-Type": "application/json"},
                data=json.dumps(payload),
                timeout=ZEPHYR_RPC_TIMEOUT
            )
            resp.raise_for_status()
            rpc_resp = resp.json()
            if "result" in rpc_resp and "error" not in rpc_resp:
                return rpc_resp["result"]
        except Exception:
            pass
        return None

    def _build_pow_proof(self) -> dict | None:
        """
        Constructs a PoW proof block if Zephyr activity is detected.

        Returns a dict suitable for inclusion in attestation and header
        payloads, or None if no Zephyr activity is found. This is the value
        submitted to the server's validate_pow_proof() endpoint to claim the
        PoW bonus multiplier.

        Schema:
          {
            "chain":        "zephyr",
            "algorithm":    "randomx",
            "processes":    {"xmrig": bool, "zephyrd": bool},
            "node_height":  int | null,   # from local daemon RPC, if reachable
            "node_version": str | null,
            "timestamp":    int,          # Unix epoch at proof construction
            "nonce":        str           # 8-char hex — binds proof to this cycle
          }

        If neither process is running, returns None immediately — no RPC
        call is attempted and no proof is attached to the submission.
        """
        processes = self._detect_zephyr_processes()

        if not any(processes.values()):
            return None  # Zephyr not running — no proof, no bonus, no overhead

        node_info = self._query_zephyr_rpc()   # None if daemon unreachable

        return {
            "chain":        "zephyr",
            "algorithm":    "randomx",
            "processes":    processes,
            "node_height":  node_info.get("height")  if node_info else None,
            "node_version": node_info.get("version") if node_info else None,
            "timestamp":    int(time.time()),
            "nonce":        os.urandom(4).hex()   # replay-attack mitigation
        }

    # -----------------------------------------------------------------------
    # CORE MINING METHODS (original, with PoW proof integration)
    # -----------------------------------------------------------------------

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
                    time.sleep(self._retry_wait())
                    continue
                self.failures = 0
                self.last_reason = ""

                self._emit_ready_status(callback)
                eligible = self.check_eligibility()
                if eligible:
                    header = self.generate_header()
                    success = self.submit_header(header)
                    self.shares_submitted += 1
                    if success:
                        self.shares_accepted += 1
                    if callback:
                        callback({
                            "type":      "share",
                            "submitted": self.shares_submitted,
                            "accepted":  self.shares_accepted,
                            "success":   success
                        })
                time.sleep(10)
            except Exception as e:
                self._failed(callback, str(e))
                time.sleep(self._retry_wait())

    def _retry_wait(self):
        """Seconds to wait after the current number of failures in a row."""
        return min(RETRY_FIRST_SECONDS * 2 ** (self.failures - 1), RETRY_MAX_SECONDS)

    def _failed(self, callback, reason):
        """Count a failure and show its reason once, not at every retry."""
        self.failures += 1
        if callback and reason != self.last_reason:
            callback({
                "type": "error",
                "message": f"{reason}. Next try in {self._retry_wait()} seconds, then after longer "
                           f"waits, up to {RETRY_MAX_SECONDS // 60} minutes."
            })
        self.last_reason = reason
        return False

    def _ensure_ready(self, callback):
        """Ensure we have a fresh attestation and current epoch enrollment."""
        now = time.time()

        if now >= self.attestation_valid_until - 60:
            # The node binds a machine to the first name it attests under, even if the name
            # belongs to another key. An enrolment finds that out without binding anything.
            if not self.enrolled and not self.enroll() and PLAIN_REASONS["PUBKEY_MISMATCH"] in self.last_enroll_error:
                return self._failed(callback, self.last_enroll_error)
            if not self.attest():
                return self._failed(callback, self.last_attestation_error)
            if callback:
                callback({
                    "type": "attest",
                    "message": "Attestation submitted",
                    "miner_id": self.miner_id,
                    "attestation_ttl_seconds": max(0, int(self.attestation_valid_until - time.time())),
                })

        if (now - self.last_enroll) > 3600 or not self.enrolled:
            if not self.enroll():
                return self._failed(callback, self.last_enroll_error)
            if callback:
                callback({
                    "type": "enroll",
                    "message": "Epoch enrollment succeeded",
                    "miner_id": self.miner_id,
                    "last_enroll": int(self.last_enroll),
                })

        return True

    def _emit_ready_status(self, callback):
        if not callback:
            return
        callback({
            "type": "status",
            "message": "Miner ready",
            "miner_id": self.miner_id,
            "enrolled": self.enrolled,
            "attestation_ttl_seconds": max(0, int(self.attestation_valid_until - time.time())),
        })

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
            "machine":  platform.machine(),
            "model":    platform.machine() or "Windows-PC",
            "hostname": platform.node(),
            "family":   "Windows",
            "arch":     platform.processor() or "x86_64",
            "macs":     self._get_mac_addresses()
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
            "mean_ns":       mean_ns,
            "variance_ns":   variance_ns,
            "min_ns":        min(samples),
            "max_ns":        max(samples),
            "sample_count":  len(samples),
            "samples_preview": samples[:12],
        }

    def _warn_fingerprint(self, message: str):
        """Surface a fingerprint-degradation warning loudly.

        Stores it for the GUI and prints it to stderr every attest cycle.
        A miner submitting no fingerprint earns ~zero (server weight 1e-9),
        so this fault is repeated each cycle on purpose rather than logged
        once and forgotten — silent degradation is what cost miners days of
        rewards under the v3.1.x regression.
        """
        self.last_fingerprint_warning = message
        try:
            print(f"[FINGERPRINT][WARN] {message}", file=sys.stderr, flush=True)
        except Exception:
            pass

    def attest(self):
        """
        Perform hardware attestation for PoA.

        Extended for Zephyr dual-mining: if xmrig or zephyrd is detected,
        a pow_proof block is built and included in the attestation payload.
        This allows the /attest/submit endpoint's validate_pow_proof() to
        apply the PoW bonus multiplier to this miner's RTC rewards.
        """
        try:
            challenge_resp = requests.post(
                f"{self.node_url}/attest/challenge", json={}, timeout=10
            )
            if challenge_resp.status_code != 200:
                self.last_attestation_error = f"The node refused to start an attestation: {self._plain_reason(challenge_resp)}"
                return False
            challenge = challenge_resp.json()
            nonce = challenge.get("nonce") if isinstance(challenge, dict) else None
            if not nonce:
                self.last_attestation_error = f"The node refused to start an attestation: {self._plain_reason(challenge_resp)}"
                return False
        except Exception as e:
            self.last_attestation_error = self._no_answer(e)
            return False

        entropy = self._collect_entropy()
        self.last_entropy = entropy

        # Build PoW proof — None if Zephyr not running (no overhead in that case)
        self._pow_proof = self._build_pow_proof()

        report_payload = {
            "nonce": nonce,
            "commitment": hashlib.sha256(
                (nonce + self.wallet_address + json.dumps(entropy, sort_keys=True)).encode()
            ).hexdigest(),
            "derived":       entropy,
            "entropy_score": entropy.get("variance_ns", 0.0)
        }

        attestation = {
            "miner":    self.wallet_address,
            "miner_id": self.miner_id,
            "report":   report_payload,
            "device": {
                "family": self.hw_info["family"],
                "arch":   self.hw_info["arch"],
                "model":  self.hw_info.get("model") or self.hw_info.get("machine"),
                "cpu":    platform.processor(),
                "cores":  os.cpu_count()
            },
            "signals": {
                "macs":     self.hw_info["macs"],
                "hostname": self.hw_info["hostname"]
            }
        }

        # ── RIP-PoA hardware fingerprint attestation ──
        # Server gates reward weight on this block: miners that omit it are
        # enrolled at VM-tier weight (1e-9). Real hardware passes all six
        # checks. ROM check disabled — this is modern x86, not retro.
        # MUST populate fingerprint BEFORE signing so the Ed25519 signature
        # below covers the canonical JSON including this block.
        if FINGERPRINT_AVAILABLE:
            try:
                fp_passed, fp_checks = validate_all_checks(include_rom_check=False)
                attestation["fingerprint"] = {
                    "all_passed": fp_passed,
                    "checks":     fp_checks,
                }
                self.last_fingerprint_warning = ""
            except Exception as e:
                # Do NOT swallow: a runtime failure here means the miner
                # submits no fingerprint and the server enrolls it at VM-tier
                # weight (1e-9). Surface it instead of mining at ~zero blindly.
                self._warn_fingerprint(
                    f"fingerprint checks raised at runtime ({e}); submitting "
                    f"NO fingerprint -> server weight 1e-9 (earning ~zero)"
                )
        else:
            # No fingerprint module at all. This is the #1 silent earning
            # regression: the miner runs, attests, and enrolls fine, but at
            # VM-tier weight. Make it impossible to miss.
            self._warn_fingerprint(
                "fingerprint_checks NOT available -> submitting NO fingerprint "
                "-> server weight 1e-9 (earning ~zero). Put fingerprint_checks.py "
                "in the SAME folder as this miner. Import error: "
                + (_FP_IMPORT_ERROR or "unknown")
            )

        # Attach PoW proof if present — server ignores this field if absent,
        # so existing attestation behaviour is fully preserved for non-Zephyr miners.
        if self._pow_proof:
            attestation["pow_proof"] = self._pow_proof

        # ── Ed25519 signature ──
        # Over the canonical JSON of everything above, as the node rebuilds it.
        # The node refuses a signature without its public key, so the three
        # fields are only ever added together.
        signature = sign_payload(canonical_json(attestation), self.keypair["private_key"])
        attestation.update(
            signature=signature,
            public_key=self.keypair["public_key"],
            signature_type="canonical_json",
        )

        try:
            resp = requests.post(
                f"{self.node_url}/attest/submit", json=attestation, timeout=30
            )
            if resp.status_code == 200 and resp.json().get("ok"):
                self.attestation_valid_until = time.time() + 580
                self.last_attestation_error = ""
                return True
            self.last_attestation_error = f"The node refused the attestation: {self._plain_reason(resp)}"
        except Exception as e:
            self.last_attestation_error = self._no_answer(e)
        return False

    def _plain_reason(self, resp):
        """The node's reason for a refusal, as a sentence for the user."""
        try:
            answer = resp.json()
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            return f"HTTP {resp.status_code}"
        reason = (PLAIN_REASONS.get(answer.get("code")) or PLAIN_REASONS.get(answer.get("error"))
                  or answer.get("message") or answer.get("hint") or answer.get("error"))
        return str(reason or f"HTTP {resp.status_code}").rstrip(". ")

    def _no_answer(self, error):
        return f"No usable answer from {self.node_url} ({type(error).__name__})"

    def enroll(self):
        """Enroll the miner into the current epoch after attesting."""
        # The node verifies a signature over wallet|miner_id|epoch, made with the
        # key it stored at attestation, and refuses unsigned enrolments. If the
        # epoch rolls over between the two requests, the next try succeeds.
        try:
            epoch = requests.get(f"{self.node_url}/epoch", timeout=10).json()["epoch"]
            enroll_message = f"{self.wallet_address}|{self.miner_id}|{epoch}"
            payload = {
                "miner_pubkey": self.wallet_address,
                "miner_id":     self.miner_id,
                "device": {
                    "family": self.hw_info["family"],
                    "arch":   self.hw_info["arch"]
                },
                "signature":  sign_payload(enroll_message.encode(), self.keypair["private_key"]),
                "public_key": self.keypair["public_key"],
            }
            resp = requests.post(
                f"{self.node_url}/epoch/enroll", json=payload, timeout=15
            )
            if resp.status_code == 200 and resp.json().get("ok"):
                self.enrolled = True
                self.last_enroll = time.time()
                return True
            self.last_enroll_error = f"The node refused the enrolment: {self._plain_reason(resp)}"
        except Exception as e:
            self.last_enroll_error = self._no_answer(e)
        return False

    def check_eligibility(self):
        """Check if eligible to mine"""
        try:
            response = requests.get(
                f"{RUSTCHAIN_API}/lottery/eligibility?miner_id={self.miner_id}", timeout=10
            )
            if response.ok:
                return response.json().get("eligible", False)
        except Exception:
            pass
        return False

    def generate_header(self):
        """
        Generate mining header.

        Extended for Zephyr dual-mining: the most recently built pow_proof
        (from the last attest() cycle) is included when present. This binds
        the PoW evidence to the specific header submission so the node can
        correlate the attestation proof with the reward claim.
        """
        timestamp = int(time.time())
        nonce     = os.urandom(4).hex()
        header    = {
            "miner_id":  self.miner_id,
            "wallet":    self.wallet_address,
            "timestamp": timestamp,
            "nonce":     nonce
        }
        header_str    = json.dumps(header, sort_keys=True)
        header["hash"] = hashlib.sha256(header_str.encode()).hexdigest()

        # Attach the cached PoW proof from the last attestation cycle.
        # Using the cached value (rather than re-detecting on every header)
        # avoids repeated process scans and RPC calls in the 10-second loop.
        if self._pow_proof:
            header["pow_proof"] = self._pow_proof

        return header

    def submit_header(self, header):
        """Submit mining header"""
        try:
            response = requests.post(
                f"{RUSTCHAIN_API}/headers/ingest_signed", json=header, timeout=5
            )
            return response.status_code == 200
        except Exception:
            return False


# ---------------------------------------------------------------------------
# GUI, headless runner, and entry point — unchanged from original
# ---------------------------------------------------------------------------

class RustChainGUI:
    """Windows GUI for RustChain"""
    def __init__(self):
        if not TK_AVAILABLE:
            raise RuntimeError(f"tkinter is not available: {_TK_IMPORT_ERROR}")
        self.root = tk.Tk()
        self.root.title("RustChain Wallet & Miner for Windows")
        self.root.geometry("800x600")
        self.wallet = RustChainWallet()
        self.miner  = RustChainMiner(self.wallet.wallet_data["address"])
        self.setup_gui()
        self.update_stats()

    def setup_gui(self):
        notebook = ttk.Notebook(self.root)
        notebook.pack(fill="both", expand=True, padx=10, pady=10)

        wallet_frame = ttk.Frame(notebook)
        notebook.add(wallet_frame, text="Wallet")
        self.setup_wallet_tab(wallet_frame)

        miner_frame = ttk.Frame(notebook)
        notebook.add(miner_frame, text="Miner")
        self.setup_miner_tab(miner_frame)

    def setup_wallet_tab(self, parent):
        info_frame = ttk.LabelFrame(parent, text="Wallet Information", padding=10)
        info_frame.pack(fill="x", padx=10, pady=10)

        ttk.Label(info_frame, text="Address:").grid(row=0, column=0, sticky="w")
        self.address_label = ttk.Label(info_frame, text=self.wallet.wallet_data["address"])
        self.address_label.grid(row=0, column=1, sticky="w")

        ttk.Label(info_frame, text="Balance:").grid(row=1, column=0, sticky="w")
        self.balance_label = ttk.Label(
            info_frame, text=f"{self.wallet.wallet_data['balance']:.8f} RTC"
        )
        self.balance_label.grid(row=1, column=1, sticky="w")

    def setup_miner_tab(self, parent):
        control_frame = ttk.LabelFrame(parent, text="Mining Control", padding=10)
        control_frame.pack(fill="x", padx=10, pady=10)

        self.mine_button = ttk.Button(
            control_frame, text="Start Mining", command=self.toggle_mining
        )
        self.mine_button.pack(pady=10)

        stats_frame = ttk.LabelFrame(parent, text="Mining Statistics", padding=10)
        stats_frame.pack(fill="x", padx=10, pady=10)

        ttk.Label(stats_frame, text="Shares Submitted:").grid(row=0, column=0, sticky="w")
        self.shares_label = ttk.Label(stats_frame, text="0")
        self.shares_label.grid(row=0, column=1, sticky="w")

        ttk.Label(stats_frame, text="Shares Accepted:").grid(row=1, column=0, sticky="w")
        self.accepted_label = ttk.Label(stats_frame, text="0")
        self.accepted_label.grid(row=1, column=1, sticky="w")

    def toggle_mining(self):
        if self.miner.mining:
            self.miner.stop_mining()
            self.mine_button.config(text="Start Mining")
        else:
            self.miner.start_mining(self.mining_callback)
            self.mine_button.config(text="Stop Mining")

    def mining_callback(self, data):
        if data["type"] == "share":
            self.update_mining_stats()

    def update_mining_stats(self):
        self.shares_label.config(text=str(self.miner.shares_submitted))
        self.accepted_label.config(text=str(self.miner.shares_accepted))

    def update_stats(self):
        if self.miner.mining:
            self.update_mining_stats()
        self.root.after(5000, self.update_stats)

    def run(self):
        self.root.mainloop()


def _format_headless_event(evt):
    t = evt.get("type")
    if t == "share":
        ok = "OK" if evt.get("success") else "FAIL"
        return (
            f"[share] submitted={evt.get('submitted')} "
            f"accepted={evt.get('accepted')} {ok}"
        )
    if t == "attest":
        return (
            f"[attest] {evt.get('message')} "
            f"miner_id={evt.get('miner_id')} "
            f"ttl={evt.get('attestation_ttl_seconds')}s"
        )
    if t == "enroll":
        return f"[enroll] {evt.get('message')} miner_id={evt.get('miner_id')}"
    if t == "status":
        enrolled = "yes" if evt.get("enrolled") else "no"
        return (
            f"[status] {evt.get('message')} "
            f"miner_id={evt.get('miner_id')} "
            f"enrolled={enrolled} "
            f"attest_ttl={evt.get('attestation_ttl_seconds')}s"
        )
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

    print("RustChain miner: headless mode", flush=True)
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
    ap = argparse.ArgumentParser(
        description="RustChain Windows wallet + miner (GUI or headless fallback)."
    )
    ap.add_argument("--headless", action="store_true",
                    help="Run without GUI (recommended for embeddable Python).")
    ap.add_argument("--node",   default=RUSTCHAIN_API,
                    help="RustChain node base URL.")
    ap.add_argument("--wallet", default="",
                    help="Wallet address / miner pubkey string.")
    args = ap.parse_args(argv)

    if args.headless or not TK_AVAILABLE:
        if not TK_AVAILABLE and not args.headless:
            print(
                f"tkinter unavailable ({_TK_IMPORT_ERROR}); falling back to --headless.",
                file=sys.stderr
            )
        return run_headless(args.wallet, args.node)

    app = RustChainGUI()
    app.miner.node_url = args.node
    if args.wallet:
        app.miner.wallet_address = args.wallet
        app.miner.miner_id = f"windows_{hashlib.md5(args.wallet.encode()).hexdigest()[:8]}"
        app.miner.keypair = app.miner._load_keypair()
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
