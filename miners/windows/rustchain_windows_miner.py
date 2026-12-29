#!/usr/bin/env python3
"""
RustChain Windows Wallet Miner
Full-featured wallet and miner for Windows

Includes Zephyr (RandomX) dual-mining integration.
See: https://github.com/Scottcjn/rustchain-bounties/issues/461
"""

from __future__ import annotations

import os
import sys
import time
import json
import hashlib
import logging
import platform
import threading
import statistics
import uuid
import subprocess
import re
import random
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
except Exception as e:
    FINGERPRINT_AVAILABLE = False
    _FP_IMPORT_ERROR = str(e)
    validate_all_checks = None

# ── Ed25519 signing (GPT-5.4 audit finding #2) ──
# Optional: if miner_crypto.py + PyNaCl are available, sign attestations
# with Ed25519 over the canonical JSON of the full payload. When either is
# missing the attestation is sent UNSIGNED (no signature / public_key /
# signature_type fields at all): the node rejects a signature without its
# public_key with 400 INCOMPLETE_SIGNATURE, so there is no "legacy"
# pseudo-signature fallback. Without signing, attestations are vulnerable
# to wallet-hijack via MITM — fingerprint validation still passes but the
# server has no crypto binding between wallet field and sender.
_CRYPTO_IMPORT_ERROR = ""
try:
    from miner_crypto import (  # noqa: F401
        address_from_pubkey,
        canonical_json,
        get_or_create_keypair,
        sign_payload,
    )
    from miner_crypto import NACL_AVAILABLE
    # miner_crypto imports fine without PyNaCl; only claim crypto when it loaded.
    CRYPTO_AVAILABLE = bool(NACL_AVAILABLE)
    if not CRYPTO_AVAILABLE:
        _CRYPTO_IMPORT_ERROR = "PyNaCl is not installed"
except ImportError as e:
    CRYPTO_AVAILABLE = False
    _CRYPTO_IMPORT_ERROR = f"miner_crypto.py could not be imported ({e})"
    address_from_pubkey = canonical_json = get_or_create_keypair = sign_payload = None

# Configuration
LEGACY_DEAD_API = "http://50.28.86.131:8088"
RUSTCHAIN_API = "https://rustchain.org"
WALLET_DIR = Path.home() / ".rustchain"
CONFIG_FILE = WALLET_DIR / "config.json"
WALLET_FILE = WALLET_DIR / "wallet.json"
_CERT_PATH = str(WALLET_DIR / "node_cert.pem")


def _normalize_node_url(url: str | None) -> str:
    """Upgrade the legacy dead :8088 URL to HTTPS while preserving custom URLs."""
    cleaned = (url or "").strip().rstrip("/")
    if not cleaned or cleaned == LEGACY_DEAD_API:
        return RUSTCHAIN_API
    return cleaned


def _tls_verify() -> str | bool:
    """Return CA bundle or pinned node_cert.pem path, or True for system CAs.

    TLS verification always stays enabled (never returns False).
    """
    ca_bundle = os.environ.get("RUSTCHAIN_CA_BUNDLE", "").strip()
    if ca_bundle:
        return ca_bundle
    if os.path.exists(_CERT_PATH):
        return _CERT_PATH
    return True


def _request_kwargs(timeout: int) -> dict:
    kwargs: dict = {"timeout": timeout}
    verify = _tls_verify()
    if verify is not True:
        kwargs["verify"] = verify
    return kwargs


TLS_VERIFY = _tls_verify()

# Header submissions that fail because the node is temporarily unavailable
# are retried with bounded exponential backoff.  Client-side validation and
# authentication failures are terminal for the signed header that produced
# them and must not be resubmitted unchanged.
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

# A 4xx reply to an attestation means the node refused this client's request
# (bad payload shape, signature policy, rate limit...). Re-sending every loop
# tick cannot fix that and only hammers the node, so 4xx attest rejections
# back off exponentially (10 s, 20 s, 40 s ... capped at 10 min) until one
# succeeds. A 429 Retry-After header is honoured when it asks for longer.
ATTEST_RETRY_BASE_SECONDS = 10
ATTEST_RETRY_CAP_SECONDS = 600
ATTEST_RETRY_AFTER_MAX_SECONDS = 3600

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
        """Create a wallet identity controlled by the persisted signing key."""
        if CRYPTO_AVAILABLE:
            keypair = get_or_create_keypair()
            address = address_from_pubkey(keypair["public_key"])
        else:
            # Preserve unsigned legacy operation on minimal installations.
            # Such an address cannot qualify signed measurements for vintage
            # reward weight until the operator installs PyNaCl and explicitly
            # migrates to a key-controlled RTC address.
            timestamp = str(int(time.time()))
            random_data = os.urandom(32).hex()
            wallet_seed = hashlib.sha256(f"{timestamp}{random_data}".encode()).hexdigest()
            address = f"{wallet_seed[:40]}RTC"

        wallet_data = {
            "address": address,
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

    def __init__(self, wallet_address, node_url: str | None = None):
        self.wallet_address = wallet_address
        self.mining = False
        self.shares_submitted = 0
        self.shares_accepted = 0
        self._last_submitted_slot = None
        self._header_retry_slot = None
        self._header_retry_attempts = 0
        self._next_header_retry_at = 0.0
        self.miner_id = f"windows_{hashlib.md5(wallet_address.encode()).hexdigest()[:8]}"
        self.node_url = _normalize_node_url(node_url)
        self.attestation_valid_until = 0
        self.last_enroll = 0
        self.enrolled = False
        self.hw_info = self._get_hw_info()
        self.last_entropy = {}
        self.last_attestation_error = ""
        # 4xx attest-rejection backoff state (see ATTEST_RETRY_* above).
        self._attest_reject_attempts = 0
        self._next_attest_at = 0.0
        self.attest_retry_in_seconds = 0
        # Non-empty when attestations go out unsigned because Ed25519 signing
        # is unavailable. Logged once per run, not every cycle.
        self.last_signing_warning = ""
        self._unsigned_warning_emitted = False
        self.last_header_error = ""
        self.last_header_retryable = False
        self.header_retry_in_seconds = 0
        self.last_header_skipped = False
        # Issue #7368: content hashes of headers the node refused with a
        # non-retryable 4xx, so the poll loop skips them instead of
        # resubmitting every tick. Loaded from disk so a restart keeps the
        # memory; capped to REJECTED_HEADERS_MAX_ENTRIES.
        self._rejected_header_hashes = self._load_rejected_headers()
        # Surfaced fingerprint status — non-empty string means the miner is
        # submitting NO fingerprint and will be enrolled at VM-tier weight
        # (1e-9), i.e. earning ~zero. Shown loudly every attest cycle.
        self.last_fingerprint_warning = ""

        # Zephyr dual-mining state — detected once per attest() cycle
        self._pow_proof = None

        # Ed25519 keypair — generated/loaded once per install. Used to sign
        # every attestation payload below. Stored in the OS keystore via
        # miner_crypto.get_or_create_keypair() so reinstall preserves identity.
        self.keypair = {}
        self.public_key = ""
        if CRYPTO_AVAILABLE:
            self.keypair = get_or_create_keypair()
            self.public_key = self.keypair.get("public_key", "")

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
                    time.sleep(10)
                    continue

                self._emit_ready_status(callback)
                eligibility = self.check_eligibility()
                slot = eligibility.get("slot")
                if (
                    eligibility.get("eligible")
                    and slot is not None
                    and self._header_submission_due(slot)
                ):
                    header = self.generate_header(slot)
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
                        # Issue #7368: when a submission is rejected, surface
                        # the safe response diagnostic in headless output so
                        # the operator can fix registration or node
                        # configuration without digging through the source.
                        # ``last_header_error`` is also persisted by
                        # ``submit_header`` for both HTTP rejections and
                        # connection failures.
                        share_event = {
                            "type":      "share",
                            "slot":      slot,
                            "submitted": self.shares_submitted,
                            "accepted":  self.shares_accepted,
                            "success":   success,
                        }
                        if not success and self.last_header_error:
                            share_event["error"] = self.last_header_error
                            share_event["retryable"] = self.last_header_retryable
                            if self.last_header_retryable:
                                share_event["retry_in_seconds"] = (
                                    self.header_retry_in_seconds
                                )
                        callback(share_event)
                time.sleep(10)

            except Exception as e:
                if callback:
                    callback({"type": "error", "message": str(e)})
                time.sleep(30)

    def _ensure_ready(self, callback):
        """Ensure we have a fresh attestation and current epoch enrollment."""
        now = time.time()

        if now >= self.attestation_valid_until - 60:
            if self._attest_backoff_remaining() > 0:
                # Still backing off from a 4xx rejection: do not contact the
                # node (the rejection was already reported once).
                return False
            if not self.attest():
                if callback:
                    message = "Attestation failed"
                    if self.last_attestation_error:
                        message = f"{message}: {self.last_attestation_error}"
                    if self.attest_retry_in_seconds:
                        message = (
                            f"{message} (next attempt in "
                            f"{int(round(self.attest_retry_in_seconds))}s)"
                        )
                    callback({"type": "error", "message": message})
                return False
            if callback:
                callback({
                    "type": "attest",
                    "message": "Attestation submitted",
                    "miner_id": self.miner_id,
                    "attestation_ttl_seconds": max(0, int(self.attestation_valid_until - time.time())),
                })

        if (now - self.last_enroll) > 3600 or not self.enrolled:
            if not self.enroll():
                if callback:
                    callback({"type": "error", "message": "Epoch enrollment failed"})
                return False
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

    def check_node_health(self) -> dict:
        """Probe GET /health over verified HTTPS and return node status (#179)."""
        try:
            resp = requests.get(
                f"{self.node_url}/health", **_request_kwargs(10)
            )
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict):
                    return {
                        "ok": bool(data.get("ok", True)),
                        "status_code": 200,
                        "data": data,
                    }
            return {
                "ok": False,
                "status_code": getattr(resp, "status_code", 0),
                "error": self._response_diagnostic(resp),
            }
        except Exception as e:
            return {"ok": False, "status_code": 0, "error": str(e)}

    def attest(self):
        """
        Perform hardware attestation for PoA.

        Extended for Zephyr dual-mining: if xmrig or zephyrd is detected,
        a pow_proof block is built and included in the attestation payload.
        This allows the /attest/submit endpoint's validate_pow_proof() to
        apply the PoW bonus multiplier to this miner's RTC rewards.
        """
        self.attest_retry_in_seconds = 0
        try:
            challenge_resp = requests.post(
                f"{self.node_url}/attest/challenge", json={}, **_request_kwargs(10)
            )
            if challenge_resp.status_code != 200:
                self.last_attestation_error = (
                    f"challenge rejected: {self._response_diagnostic(challenge_resp)}"
                )
                self._note_attest_rejection(challenge_resp)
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
                # Stash so enroll() can resubmit it for the per-epoch
                # rotating-check (see enroll payload below).
                self.fingerprint_data = attestation["fingerprint"]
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
        # Sign the exact canonical JSON payload before adding signature fields.
        # The full-payload binding is required before hardware measurements can
        # affect vintage reward weight.
        # The node requires signature and public_key TOGETHER or not at all; a
        # lone signature is rejected with 400 INCOMPLETE_SIGNATURE. So the
        # three signature fields are only ever attached as a complete set.
        if CRYPTO_AVAILABLE and self.keypair and self.public_key:
            try:
                signature = sign_payload(
                    canonical_json(attestation), self.keypair["private_key"]
                )
                attestation["signature"] = signature
                attestation["public_key"] = self.public_key
                attestation["signature_type"] = "canonical_json"
            except Exception as exc:
                logging.warning(
                    "attestation signing failed; falling through unsigned: %s", exc
                )
        else:
            # Signing unavailable: submit UNSIGNED (no signature fields).
            self._warn_unsigned_once()

        try:
            resp = requests.post(
                f"{self.node_url}/attest/submit", json=attestation, **_request_kwargs(30)
            )
            if resp.status_code == 200 and resp.json().get("ok"):
                self.attestation_valid_until = time.time() + 580
                self.last_attestation_error = ""
                self._reset_attest_backoff()
                return True
            self.last_attestation_error = f"submit rejected: {self._response_diagnostic(resp)}"
            self._note_attest_rejection(resp)
        except Exception as e:
            self.last_attestation_error = f"submit request failed: {e}"
        return False

    def _warn_unsigned_once(self):
        """Tell the operator, once per run, that attestations are unsigned."""
        message = (
            "Ed25519 signing unavailable ("
            + (_CRYPTO_IMPORT_ERROR or "no signing keypair")
            + "); attestations are sent UNSIGNED. To sign them, install PyNaCl "
            "(python -m pip install pynacl) and keep miner_crypto.py in the "
            "SAME folder as this miner, then restart it."
        )
        self.last_signing_warning = message
        if self._unsigned_warning_emitted:
            return
        self._unsigned_warning_emitted = True
        try:
            print(f"[SIGNING][WARN] {message}", file=sys.stderr, flush=True)
        except Exception:
            pass

    @staticmethod
    def _retry_after_seconds(resp):
        """Parse a Retry-After header (delta-seconds or HTTP-date); 0 if none."""
        headers = getattr(resp, "headers", None) or {}
        try:
            raw = headers.get("Retry-After")
        except Exception:
            raw = None
        if raw is None:
            return 0.0
        raw = str(raw).strip()
        try:
            seconds = float(raw)
        except ValueError:
            try:
                from email.utils import parsedate_to_datetime
                seconds = parsedate_to_datetime(raw).timestamp() - time.time()
            except Exception:
                return 0.0
        if seconds != seconds or seconds <= 0:  # NaN or already elapsed
            return 0.0
        return min(seconds, ATTEST_RETRY_AFTER_MAX_SECONDS)

    def _note_attest_rejection(self, resp, now=None):
        """Schedule the next attest attempt after a 4xx rejection.

        5xx replies and network errors keep the normal loop cadence (the node
        may simply be restarting); only client-side rejections back off.
        Returns the delay in seconds (0 when no backoff applies).
        """
        status = getattr(resp, "status_code", None)
        if not isinstance(status, int) or not 400 <= status <= 499:
            self.attest_retry_in_seconds = 0
            return 0
        self._attest_reject_attempts += 1
        exponent = min(self._attest_reject_attempts - 1, 10)
        base_delay = min(
            ATTEST_RETRY_BASE_SECONDS * (2 ** exponent), ATTEST_RETRY_CAP_SECONDS
        )
        delay = min(base_delay * random.uniform(0.75, 1.25), ATTEST_RETRY_CAP_SECONDS)
        if status == 429:
            delay = max(delay, self._retry_after_seconds(resp))
        if now is None:
            now = time.monotonic()
        self._next_attest_at = now + delay
        self.attest_retry_in_seconds = delay
        return delay

    def _attest_backoff_remaining(self, now=None):
        """Seconds left before another attest attempt is allowed (0 = go)."""
        if now is None:
            now = time.monotonic()
        return max(0.0, self._next_attest_at - now)

    def _reset_attest_backoff(self):
        """Clear the 4xx backoff after an accepted attestation."""
        self._attest_reject_attempts = 0
        self._next_attest_at = 0.0
        self.attest_retry_in_seconds = 0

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
        # Fetch current epoch from server to construct signed enrollment.
        # The server computes epoch from its own slot clock; we re-query to
        # match. There's a small race if epoch rolls between our query and
        # POST — server returns invalid_enrollment_signature in that case and
        # the miner retries on next cycle (fine, enrollment runs ~per epoch).
        current_epoch = None
        try:
            ep_resp = requests.get(f"{self.node_url}/epoch", **_request_kwargs(10))
            if ep_resp.ok:
                current_epoch = ep_resp.json().get("epoch")
        except Exception:
            pass

        payload = {
            "miner_pubkey": self.wallet_address,
            "miner_id":     self.miner_id,
            "device": {
                "family": self.hw_info["family"],
                "arch":   self.hw_info["arch"]
            },
            # Resubmit the hardware fingerprint: the node's per-epoch rotating
            # check reads it from the ENROLL body, and without it active_ratio
            # is 0 -> enrolled weight collapses to 0 even for real hardware that
            # already passed attestation.
            "fingerprint": getattr(self, "fingerprint_data", {})
        }

        # Sign (miner_pubkey|miner_id|epoch) — server expects this exact
        # 3-field MAC format at line 4155 of rustchain_v2_integrated_v2.2.1.
        # Uses the SAME Ed25519 key stored during attestation, so server
        # cross-checks the pubkey matches its miner_attest_recent record.
        if CRYPTO_AVAILABLE and self.keypair and current_epoch is not None:
            enroll_message = f"{self.wallet_address}|{self.miner_id}|{current_epoch}"
            try:
                payload["signature"] = sign_payload(
                    enroll_message.encode(), self.keypair["private_key"]
                )
                payload["public_key"] = self.public_key
            except Exception:
                pass  # Best-effort; server still accepts unsigned with warning

        try:
            resp = requests.post(
                f"{self.node_url}/epoch/enroll", json=payload, **_request_kwargs(15)
            )
            if resp.status_code == 200 and resp.json().get("ok"):
                self.enrolled = True
                self.last_enroll = time.time()
                return True
        except Exception:
            pass
        return False

    def check_eligibility(self):
        """Return lottery eligibility for the attested wallet identity."""
        try:
            response = requests.get(
                f"{self.node_url}/lottery/eligibility",
                params={"miner_id": self.wallet_address},
                **_request_kwargs(10),
            )
            if response.ok:
                result = response.json()
                if isinstance(result, dict):
                    return result
            return {
                "eligible": False,
                "reason": f"HTTP {getattr(response, 'status_code', 'unknown')}",
            }
        except Exception as e:
            return {"eligible": False, "reason": str(e)}

    def generate_header(self, slot):
        """Build the signed-header envelope accepted by the production node."""
        if not CRYPTO_AVAILABLE or not self.keypair or not self.public_key:
            raise RuntimeError("Ed25519 keypair required for header submission")

        slot = int(slot)
        timestamp = int(time.time())
        chain_identity = self.wallet_address
        message = (
            f"slot:{slot}:miner:{chain_identity}:ts:{timestamp}".encode("utf-8")
        )
        header = {
            "slot": slot,
            "miner": chain_identity,
            "timestamp": timestamp,
        }

        if self._pow_proof:
            header["pow_proof"] = self._pow_proof

        return {
            "miner_id": chain_identity,
            "header": header,
            "message": message.hex(),
            "signature": sign_payload(message, self.keypair["private_key"]),
            "pubkey": self.public_key,
        }

    def submit_header(self, payload, slot=None, callback=None):
        """Submit one signed header and classify failures for retry policy.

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
        if slot is None:
            slot = payload.get("header", {}).get("slot")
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
                json=payload,
                **_request_kwargs(15),
            )
            try:
                result = response.json()
            except Exception:
                result = None

            success = (
                response.status_code == 200
                and isinstance(result, dict)
                and bool(result.get("ok"))
            )
            if success:
                self.last_header_error = ""
                self._forget_rejected_header(payload, slot)
                if slot is not None:
                    self._last_submitted_slot = slot
                self._reset_header_retry()
                return True
            else:
                # Issue #7368: verbatim server diagnostic - the node's own
                # error body/reason, not just the status code.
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
        # Spread miners across the retry window after a shared node outage.
        # Preserve the hard upper bound even once exponential backoff reaches
        # the cap.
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
        separately when the header body does not carry it.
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
        line = (
            f"[share] slot={evt.get('slot')} "
            f"submitted={evt.get('submitted')} "
            f"accepted={evt.get('accepted')} {ok}"
        )
        # Issue #7368: include the safe response diagnostic when a
        # submission was rejected, so headless operators see the
        # underlying HTTP error (e.g. "no pubkey registered for miner")
        # without attaching a debugger.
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
    miner = RustChainMiner(active_wallet, node_url=node_url)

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
    app.miner.node_url = _normalize_node_url(args.node)
    if args.wallet:
        app.miner.wallet_address = args.wallet
        app.miner.miner_id = f"windows_{hashlib.md5(args.wallet.encode()).hexdigest()[:8]}"
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
