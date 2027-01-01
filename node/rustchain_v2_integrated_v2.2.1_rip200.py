#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""
RustChain v2 - Integrated Server
Includes RIP-0005 (Epoch Rewards), RIP-0008 (Withdrawals), RIP-0009 (Finality)
"""
import os, time, json, secrets, hashlib, hmac, sqlite3, base64, struct, uuid, glob, logging, sys, binascii, math, re, statistics
import ipaddress
from contextlib import closing
from threading import Lock
from urllib.parse import urlparse
from flask import Flask, request, jsonify, g, send_from_directory, send_file, abort, render_template_string, redirect, Response
import json
from decimal import Decimal, ROUND_HALF_UP
import social_mining
from beacon_anchor import init_beacon_table, store_envelope, compute_beacon_digest, get_recent_envelopes, normalize_beacon_pagination, VALID_KINDS
try:
    # Deployment compatibility: production may run this file as a single script.
    from payout_preflight import validate_wallet_transfer_admin, validate_wallet_transfer_signed
except ImportError:
    from node.payout_preflight import validate_wallet_transfer_admin, validate_wallet_transfer_signed
try:
    # Deployment compatibility: production may run this file as a single script.
    from db_helpers import fetch_page
except ImportError:
    from node.db_helpers import fetch_page
# SYBIL-GUARD (2026-09-24 incident): new-miner probation. Hard import on
# purpose, like payout_preflight above: if the module is missing the node must
# fail loudly at startup rather than silently re-open the welcome-bonus /
# vintage-weight path the Sybil wave used.
try:
    import sybil_guard
except ImportError:
    from node import sybil_guard
# Frozen baseline of historical balance-vs-ledger differences, so
# /pending/integrity reports only NEW drift. Hard import, like sybil_guard.
try:
    import integrity_baseline
except ImportError:
    from node import integrity_baseline

# Hardware Binding v2.0 - Anti-Spoof with Entropy Validation
try:
    from hardware_binding_v2 import bind_hardware_v2, extract_entropy_profile
    HW_BINDING_V2 = True
except ImportError:
    HW_BINDING_V2 = False
    print('[WARN] hardware_binding_v2.py not found - using legacy binding')


def enforce_hardware_binding_runtime_guard():
    """Refuse to run a production node on legacy hardware binding.

    hardware_binding_v2 is the identity layer that stops one physical machine
    from being re-bound to a second wallet. Falling back to the legacy binder
    when the module is missing is fine for a dev checkout, but a production
    node that silently degrades keeps paying rewards under a weaker identity
    model. Fail closed unless the operator explicitly accepts the legacy path
    (RC_ALLOW_LEGACY_HW_BINDING=1) or the runtime is a test/dev environment.
    Mirrors enforce_mock_signature_runtime_guard(); wsgi.py calls both before
    init_db(). (Suggested by @antoleod, Quest #398 Step 1, 2026-09-05.)
    """
    runtime_env = (os.environ.get("RC_RUNTIME_ENV") or os.environ.get("RUSTCHAIN_ENV") or "production").strip().lower()
    if HW_BINDING_V2:
        return
    if runtime_env in _MOCK_SIG_ALLOWED_ENVS:
        return
    if os.environ.get("RC_ALLOW_LEGACY_HW_BINDING", "0") == "1":
        print('[WARN] hardware_binding_v2 unavailable; RC_ALLOW_LEGACY_HW_BINDING=1 set, continuing on legacy binding')
        return
    raise RuntimeError(
        "hardware_binding_v2 is unavailable and this is a production runtime; "
        "refusing to start on legacy hardware binding (set RC_ALLOW_LEGACY_HW_BINDING=1 to override)"
    )

# App versioning and uptime tracking
APP_VERSION = "2.2.1-rip200"
APP_START_TS = time.time()

# Rewards system
def _native_total_balances(db):
    """Sum of all account balances in uRTC (native copy of rewards.total_balances).

    finalize_epoch() uses total_balances() for the RIP-0004 supply-cap headroom.
    That is the block-ingest settlement path, so it must not depend on the
    optional rewards import below: before #8249 the import named a function the
    module does not define, HAVE_REWARDS was False on every worker start, and
    any code reaching a bare total_balances() would have raised NameError.
    Same SQL and same fail-open-to-0 semantics as the module's version.
    """
    try:
        row = db.execute("SELECT COALESCE(SUM(amount_i64),0) FROM balances").fetchone()
        return int(row[0])
    except Exception:
        return 0


# Every name imported here must exist in node/rewards_implementation_rip200.py;
# tests/test_rewards_module_import.py enforces that, so a stale name can never
# again silently flip HAVE_REWARDS to False.
try:
    from rewards_implementation_rip200 import (
        settle_epoch_rip200 as settle_epoch, total_balances, UNIT, PER_EPOCH_URTC
    )
    HAVE_REWARDS = True
except Exception as e:
    print(f"WARN: Rewards module not loaded: {e}")
    HAVE_REWARDS = False
    total_balances = _native_total_balances
    settle_epoch = None  # /rewards/settle answers 503 instead of NameError

# UTXO Layer (Phase 1 — dual-write alongside account model)
UTXO_DUAL_WRITE = os.environ.get("UTXO_DUAL_WRITE", "0") == "1"
try:
    from utxo_db import (
        DUST_THRESHOLD as UTXO_DUST_THRESHOLD,
        MAX_OUTPUTS as UTXO_MAX_OUTPUTS,
        UtxoDB,
        address_to_proposition as utxo_address_to_proposition,
        compute_box_id as utxo_compute_box_id,
    )
    HAVE_UTXO = True
except ImportError:
    UTXO_DUST_THRESHOLD = 1_000
    UTXO_MAX_OUTPUTS = 100
    HAVE_UTXO = False
    utxo_address_to_proposition = None
    utxo_compute_box_id = None
    if UTXO_DUAL_WRITE:
        print("[WARN] utxo_db.py not found but UTXO_DUAL_WRITE=1 — disabling")
        UTXO_DUAL_WRITE = False
from datetime import datetime
from typing import Dict, Optional, Tuple
from hashlib import blake2b

# RIP-201: Fleet Detection Immune System
try:
    from fleet_immune_system import (
        record_fleet_signals, calculate_immune_weights,
        register_fleet_endpoints, ensure_schema as ensure_fleet_schema,
        get_fleet_report
    )
    HAVE_FLEET_IMMUNE = True
    print("[RIP-201] Fleet immune system loaded")
except Exception as _e:
    print(f"[RIP-201] Fleet immune system not available: {_e}")
    HAVE_FLEET_IMMUNE = False

# Ed25519 signature verification
TESTNET_ALLOW_INLINE_PUBKEY = False  # PRODUCTION: Disabled
TESTNET_ALLOW_MOCK_SIG = False  # PRODUCTION: Disabled
_MOCK_SIG_ALLOWED_ENVS = {"test", "testing", "dev", "development", "local", "testnet"}


def enforce_mock_signature_runtime_guard():
    runtime_env = (os.environ.get("RC_RUNTIME_ENV") or os.environ.get("RUSTCHAIN_ENV") or "production").strip().lower()
    if TESTNET_ALLOW_MOCK_SIG and runtime_env not in _MOCK_SIG_ALLOWED_ENVS:
        raise RuntimeError(
            "TESTNET_ALLOW_MOCK_SIG must not be enabled outside test/dev runtimes"
        )

try:
    from nacl.signing import VerifyKey
    from nacl.exceptions import BadSignatureError
    HAVE_NACL = True
except Exception:
    HAVE_NACL = False
try:
    from prometheus_client import Counter, Gauge, Histogram, generate_latest, CONTENT_TYPE_LATEST
    PROMETHEUS_AVAILABLE = True
except ImportError:
    PROMETHEUS_AVAILABLE = False
    # Mock classes if prometheus not available
    class Counter:
        def __init__(self, *args, **kwargs): pass
        def inc(self, *args, **kwargs): pass
        def labels(self, *args, **kwargs): return self
    class Gauge:
        def __init__(self, *args, **kwargs): pass
        def set(self, *args, **kwargs): pass
        def inc(self, *args, **kwargs): pass
        def dec(self, *args, **kwargs): pass
        def labels(self, *args, **kwargs): return self
    class Histogram:
        def __init__(self, *args, **kwargs): pass
        def observe(self, *args, **kwargs): pass
        def labels(self, *args, **kwargs): return self
    def generate_latest(): return b"# Prometheus not available"
    CONTENT_TYPE_LATEST = "text/plain"

# Phase 1: Hardware Proof Validation (Logging Only)
try:
    from rip_proof_of_antiquity_hardware import server_side_validation, calculate_entropy_score
    HW_PROOF_AVAILABLE = True
    print("[INIT] [OK] Hardware proof validation module loaded")
except ImportError as e:
    HW_PROOF_AVAILABLE = False
    print(f"[INIT] Hardware proof module not found: {e}")

# Warthog dual-mining verification
try:
    from warthog_verification import (
        verify_warthog_proof, record_warthog_proof,
        get_warthog_bonus, init_warthog_tables, effective_warthog_bonus
    )
    HAVE_WARTHOG = True
    print("[INIT] [OK] Warthog dual-mining verification loaded")
except ImportError as _e:
    HAVE_WARTHOG = False
    print(f"[INIT] Warthog verification not available: {_e}")

# RIP-305: Cross-Chain Airdrop (standalone module)
try:
    from airdrop_v2 import AirdropV2, init_airdrop_routes
    HAVE_AIRDROP = True
    print("[RIP-305] Airdrop V2 module loaded")
except ImportError as _e:
    HAVE_AIRDROP = False
    print(f"[RIP-305] Airdrop V2 module not available: {_e}")

# RIP-0305 Track C: Bridge API + Lock Ledger
try:
    from bridge_api import register_bridge_routes, init_bridge_schema
    from lock_ledger import register_lock_ledger_routes, init_lock_ledger_schema
    from bridge_federation_routes import register_federation_routes
    from bridge_reconciliation import (
        register_reconciliation_routes,
        init_reconciliation_schema,
        record_reconciliation_snapshot,
    )
    HAVE_BRIDGE = True
    print("[RIP-0305 Track C] Bridge API + Lock Ledger modules loaded")
    print("[FEDERATION] Bridge federation read-only routes loaded")
    print("[FEDERATION] Bridge reconciliation snapshots loaded (Layer 2)")
except ImportError as _e:
    HAVE_BRIDGE = False
    print(f"[RIP-0305 Track C] Bridge modules not available: {_e}")

# BoTTube RSS/Atom Feed Support (Issue #759)
try:
    from bottube_feed_routes import init_feed_routes
    HAVE_BOTTUBE_FEED = True
    print("[BoTTube Feed] RSS/Atom feed module loaded")
except ImportError as _e:
    HAVE_BOTTUBE_FEED = False
    print(f"[BoTTube Feed] Feed module not available: {_e}")

# Issue #2276: Hardware Fingerprint Replay Attack Defense
try:
    from hardware_fingerprint_replay import (
        compute_fingerprint_hash,
        compute_entropy_profile_hash,
        check_fingerprint_replay,
        check_entropy_collision,
        check_fingerprint_rate_limit,
        record_fingerprint_submission,
        detect_fingerprint_anomalies,
        init_replay_defense_schema
    )
    HAVE_REPLAY_DEFENSE = True
    print("[ISSUE #2276] Hardware fingerprint replay defense loaded")
except ImportError as _e:
    HAVE_REPLAY_DEFENSE = False
    print(f"[ISSUE #2276] Replay defense module not available: {_e}")

from werkzeug.exceptions import RequestEntityTooLarge

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 1 * 1024 * 1024  # 1 MB — reject oversized request bodies before they reach route handlers


@app.before_request
def _enforce_content_length():
    """Raise 413 before any route handler runs, so broad except-Exception wrappers cannot swallow it."""
    max_len = app.config.get('MAX_CONTENT_LENGTH')
    if max_len and request.content_length and request.content_length > max_len:
        raise RequestEntityTooLarge()


@app.errorhandler(413)
@app.errorhandler(RequestEntityTooLarge)
def _handle_request_too_large(_e):
    return jsonify({
        "ok": False,
        "code": "REQUEST_TOO_LARGE",
        "error": "request body exceeds the 1 MB limit",
    }), 413


# Supports running from repo `node/` dir or a flat deployment directory (e.g. /root/rustchain).
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.abspath(os.path.join(_BASE_DIR, "..")) if os.path.basename(_BASE_DIR) == "node" else _BASE_DIR
LIGHTCLIENT_DIR = os.path.join(REPO_ROOT, "web", "light-client")
MUSEUM_DIR = os.path.join(REPO_ROOT, "web", "museum")
HOF_DIR = os.path.join(REPO_ROOT, "web", "hall-of-fame")
DASHBOARD_DIR = os.path.join(REPO_ROOT, "tools", "miner_dashboard")
EXPLORER_DIR = os.path.join(REPO_ROOT, "tools", "explorer")

ADMIN_RATE_LIMIT_MAX = int(os.environ.get("RC_ADMIN_RATE_LIMIT_MAX", "12"))
ADMIN_RATE_LIMIT_WINDOW = int(os.environ.get("RC_ADMIN_RATE_LIMIT_WINDOW_SECONDS", "60"))
_ADMIN_RATE_LIMIT_BUCKETS = {}
_ADMIN_RATE_LIMIT_LOCK = Lock()
_ADMIN_RATE_LIMIT_PREFIXES = (
    "/admin/",
    "/gov/rotate/",
    "/pending/",
)
_ADMIN_RATE_LIMIT_PATHS = {
    "/api/balances",
    "/api/bridge/void",
    "/api/lock/forfeit",
    "/api/lock/release",
    "/genesis/export",
    "/miner/headerkey",
    "/ops/attest/debug",
    "/rewards/settle",
    "/wallet/balances/all",
    "/wallet/ledger",
    "/wallet/link-coinbase",
    "/wallet/transfer",
    "/withdraw/register",
}


def _admin_rate_limit_bucket_path(path: str) -> Optional[str]:
    if path in _ADMIN_RATE_LIMIT_PATHS:
        return path
    if path.startswith("/api/miner/") and path.endswith("/attestations"):
        return "/api/miner/:miner_id/attestations"
    if path.startswith("/api/bridge/lock/"):
        if path.endswith("/confirm"):
            return "/api/bridge/lock/:lock_id/confirm"
        if path.endswith("/release"):
            return "/api/bridge/lock/:lock_id/release"
    if path.startswith("/withdraw/history/"):
        return "/withdraw/history/:miner_pk"
    for prefix in _ADMIN_RATE_LIMIT_PREFIXES:
        if path.startswith(prefix):
            return f"{prefix.rstrip('/')}/*"
    return None


def _is_admin_rate_limited_path(path: str) -> bool:
    return _admin_rate_limit_bucket_path(path) is not None


def _check_admin_rate_limit(client_ip: str, route_key: str, now_ts: Optional[int] = None):
    """Bound repeated admin endpoint attempts per client IP and route."""
    if ADMIN_RATE_LIMIT_MAX <= 0:
        return True, 0
    now_ts = int(time.time()) if now_ts is None else int(now_ts)
    window = max(1, ADMIN_RATE_LIMIT_WINDOW)
    cutoff = now_ts - window
    key = (client_ip or "unknown", route_key)
    with _ADMIN_RATE_LIMIT_LOCK:
        attempts = [ts for ts in _ADMIN_RATE_LIMIT_BUCKETS.get(key, []) if ts > cutoff]
        if len(attempts) >= ADMIN_RATE_LIMIT_MAX:
            _ADMIN_RATE_LIMIT_BUCKETS[key] = attempts
            retry_after = max(1, window - (now_ts - attempts[0]))
            return False, retry_after
        attempts.append(now_ts)
        _ADMIN_RATE_LIMIT_BUCKETS[key] = attempts
        return True, 0


def _admin_rate_limit_response(retry_after: int):
    response = jsonify({
        "ok": False,
        "error": "rate_limited",
        "code": "ADMIN_RATE_LIMIT",
        "limit": ADMIN_RATE_LIMIT_MAX,
        "window_seconds": ADMIN_RATE_LIMIT_WINDOW,
    })
    response.status_code = 429
    response.headers["Retry-After"] = str(retry_after)
    return response


def _attest_mapping(value):
    """Return a dict-like payload section or an empty mapping."""
    return value if isinstance(value, dict) else {}


_ATTEST_MINER_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_SOLANA_WALLET_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
_ED25519_PUBKEY_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def _attest_text(value):
    """Accept only non-empty text values from untrusted attestation input."""
    if isinstance(value, str):
        value = value.strip()
        if value:
            return value
    return None


# phased rollout, a strict self-certifying identity gate, and a freeze/generation
# ledger for the admin unpin/rotate path. DB_PATH is resolved at CALL time (these
# run per request), so their placement ahead of the DB_PATH module constant is safe.
_RTC_HEX_ADDRESS_RE = re.compile(r"^RTC[0-9a-f]{40}$")  # lowercase only: node-derived addrs

def _is_rtc_hex_address(miner):
    """True only for canonical, self-certifying RTC addresses (``RTC`` + 40 lowercase hex).

    Such an address is ``RTC`` + SHA256(pubkey)[:40] (see ``address_from_pubkey``),
    so a signature whose public key derives to the address is cryptographic proof
    of ownership — the ONLY case where trust-on-first-use pinning is safe. Symbolic
    / legacy names (dual-g4-125, power8-s824-sophia, …) are NOT self-certifying and
    are never public-TOFU-pinned.
    """
    return bool(isinstance(miner, str) and _RTC_HEX_ADDRESS_RE.fullmatch(miner))

_ATTEST_ENFORCE_MODES = ("log_only", "enforce_pinned", "enforce_new", "enforce_all")
_ATTEST_DEFAULT_ENFORCE_MODE = "enforce_pinned"

def _attest_enforce_mode():
    """Rollout phase for attestation signature enforcement (env RTC_ATTEST_ENFORCE_MODE).

    log_only       (Phase 0)          — verify signatures if present; log, enforce nothing.
    enforce_pinned (Phase 0.5, DEFAULT) — a miner with a key on file must use that key;
                                        miners without one may still attest unsigned.
    enforce_new    (Phase 1)          — new identities must sign; grandfathered stay unsigned.
    enforce_all    (Phase 2)          — every miner must present a valid signature.

    An unset or unknown value means enforce_pinned. Under log_only anyone can
    attest in the name of a miner whose key we already hold.
    """
    mode = (os.environ.get("RTC_ATTEST_ENFORCE_MODE") or "").strip().lower()
    return mode if mode in _ATTEST_ENFORCE_MODES else _ATTEST_DEFAULT_ENFORCE_MODE

def _attest_unsigned_allowlist():
    """Case-SENSITIVE set of miner IDs permitted to attest unsigned in enforcing phases.

    Miner IDs are case-sensitive on the node; folding case here would conflate
    distinct identities, so the split values are compared verbatim.
    """
    raw = os.environ.get("RTC_UNSIGNED_ATTEST_ALLOWLIST", "") or ""
    return {a.strip() for a in raw.split(",") if a.strip()}

def _ensure_attest_grandfather_table(conn):
    """Snapshot of identities established before the signature cutover.

    Populated once by the migration script (see MIGRATION_PLAN.md). Membership is
    FROZEN at cutover so a post-cutover attacker cannot mint an identity, attest
    once, and thereby become 'grandfathered'.
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS attest_grandfathered ("
        "miner TEXT PRIMARY KEY, added_at INTEGER NOT NULL DEFAULT 0, reason TEXT DEFAULT '')"
    )

def _ensure_attest_key_admin_table(conn):
    """Freeze/generation ledger backing the admin unpin/rotate path.

    ``pin_frozen=1`` disables public TOFU re-pinning after an admin unpin so a
    stranger cannot immediately re-capture an unpinned identity; ``generation``
    is a monotonically increasing audit counter bumped on every admin action.
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS attest_key_admin ("
        "miner TEXT PRIMARY KEY, pin_frozen INTEGER NOT NULL DEFAULT 0, "
        "generation INTEGER NOT NULL DEFAULT 0, updated_at INTEGER NOT NULL DEFAULT 0, "
        "note TEXT DEFAULT '')"
    )

def _attest_identity_state(miner):
    """Read pinned key, grandfather status, and pin-freeze in a single connection.

    Returns ``(stored_pubkey_or_None, is_grandfathered, is_pin_frozen)``. Raises on
    DB error so callers can FAIL CLOSED in enforcing phases rather than silently
    treating a broken DB as 'no key on file' (which would be fail-open).
    """
    with closing(sqlite3.connect(DB_PATH)) as conn:
        _ensure_attest_grandfather_table(conn)
        _ensure_attest_key_admin_table(conn)
        stored = None
        # The column is added by the first recorded attestation. Until then no key
        # exists, which is a known state rather than a read error.
        columns = {c[1] for c in conn.execute("PRAGMA table_info(miner_attest_recent)")}
        row = conn.execute(
            "SELECT signing_pubkey FROM miner_attest_recent WHERE miner = ?", (miner,)
        ).fetchone() if "signing_pubkey" in columns else None
        if row and row[0]:
            stored = row[0].strip().lower()
        gf = conn.execute(
            "SELECT 1 FROM attest_grandfathered WHERE miner = ?", (miner,)
        ).fetchone()
        frozen_row = conn.execute(
            "SELECT pin_frozen FROM attest_key_admin WHERE miner = ?", (miner,)
        ).fetchone()
        is_frozen = bool(frozen_row and frozen_row[0])
        return stored, bool(gf), is_frozen

def _attest_prior_record(miner):
    """Return ``(seen_before, passed_before)`` for a miner, before this attestation.

    Raises on DB error, like ``_attest_identity_state``.
    """
    with closing(sqlite3.connect(DB_PATH)) as conn:
        if conn.execute("PRAGMA table_info(miner_attest_recent)").fetchone() is None:
            return False, False
        row = conn.execute(
            "SELECT fingerprint_passed FROM miner_attest_recent WHERE miner = ?", (miner,)
        ).fetchone()
    return row is not None, bool(row and row[0])

def _attest_valid_miner(value):
    """Accept only bounded miner identifiers with a conservative character set."""
    text = _attest_text(value)
    if text and _ATTEST_MINER_RE.fullmatch(text):
        return text
    return None


def _attest_looks_like_solana_wallet(value):
    """Return True for raw Solana/base58 public keys accidentally used as miner IDs."""
    text = _attest_text(value)
    return bool(text and not text.startswith("RTC") and _SOLANA_WALLET_RE.fullmatch(text))


def _valid_ed25519_pubkey_hex(value):
    """Return normalized Ed25519 public key hex or None."""
    text = _attest_text(value)
    if text and _ED25519_PUBKEY_HEX_RE.fullmatch(text):
        return text.lower()
    return None


def _attest_field_error(code, message, status=400):
    """Build a consistent error payload for malformed attestation inputs."""
    return jsonify({
        "ok": False,
        "error": code.lower(),
        "message": message,
        "code": code,
    }), status


def _attest_is_valid_positive_int(value, max_value=4096):
    """Validate positive integer-like input without silently coercing hostile shapes."""
    if isinstance(value, bool):
        return False
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return False
    try:
        coerced = int(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return 1 <= coerced <= max_value


def _attest_metric_float(value, default=0.0):
    """Coerce optional attestation metrics without accepting hostile JSON shapes."""
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return default
    try:
        coerced = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return coerced if math.isfinite(coerced) else default


def _attest_metric_is_valid(value):
    """Return whether an optional attestation metric can be safely parsed."""
    if value is None or value == "":
        return True
    if isinstance(value, bool):
        return False
    try:
        coerced = float(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(coerced)


# Clock-drift floor: real oscillators show cv well above this (miners report
# ~0.01-0.2); anything at or below it, including exactly 0, is synthetic.
CLOCK_DRIFT_MIN_CV = 0.0001
# Minimum reported timing sample count. Shipped clients use 200 (clock
# drift) and ~500 (Pico ctrl_port_timing).
CLOCK_DRIFT_MIN_SAMPLES = 10


def _timing_evidence_problem(data):
    """Judge a timing check's cv/samples. Returns 'cv', 'samples' or None.

    cv must be a finite number >= CLOCK_DRIFT_MIN_CV: zero is perfectly
    uniform timing (the strongest emulator signal), and a missing, null,
    non-numeric or non-finite cv is no measurement at all. `samples` is
    optional because older clients omit it, but when sent it must be a whole
    number >= CLOCK_DRIFT_MIN_SAMPLES.
    """
    if not isinstance(data, dict):
        return "cv"
    cv = _attest_metric_float(data.get("cv"), default=None)
    if cv is None or not cv >= CLOCK_DRIFT_MIN_CV:
        return "cv"
    if "samples" in data:
        n = _attest_metric_float(data.get("samples"), default=None)
        if n is None or n != int(n) or n < CLOCK_DRIFT_MIN_SAMPLES:
            return "samples"
    return None


def _positive_finite_number(value) -> bool:
    """True for a finite number > 0 (numeric strings allowed, bools not)."""
    n = _attest_metric_float(value, default=None)
    return n is not None and n > 0


FINGERPRINT_METRIC_PATHS = (
    ("clock_drift", "cv"),
    ("clock_drift", "samples"),
    ("thermal_entropy", "variance"),
    ("thermal_drift", "variance"),
    ("instruction_jitter", "cv"),
    ("instruction_jitter", "stddev_ns"),
    ("cache_timing", "hierarchy_ratio"),
)


def _validate_fingerprint_metric_shapes(fingerprint):
    checks = fingerprint.get("checks") if isinstance(fingerprint, dict) else None
    if not isinstance(checks, dict):
        return None

    for check_name, metric_name in FINGERPRINT_METRIC_PATHS:
        check = checks.get(check_name)
        if not isinstance(check, dict):
            continue
        data = check.get("data", {})
        if not isinstance(data, dict) or metric_name not in data:
            continue
        if not _attest_metric_is_valid(data.get(metric_name)):
            return _attest_field_error(
                "INVALID_FINGERPRINT_METRIC",
                f"Field 'fingerprint.checks.{check_name}.data.{metric_name}' must be a finite number",
                status=422,
            )
    return None


def client_ip_from_request(req) -> str:
    """Return trusted client IP, honoring proxy headers only for allowlisted peers.

    X-Real-IP is honored ONLY when the direct peer (remote_addr) is an allowlisted
    reverse proxy (RC_TRUSTED_PROXY_IPS, default localhost). The forwarded value is
    additionally validated as a real IP literal, so a misconfigured proxy that
    forwards a user-supplied/garbage X-Real-IP cannot turn an arbitrary string into
    a rate-limit / hardware-binding key.

    OPS NOTE: if nginx terminates on a SEPARATE host from this node, set
    RC_TRUSTED_PROXY_IPS to that proxy's address — otherwise the gate never opens
    and every client collapses onto the proxy IP (shared rate-limit / binding key).
    """
    remote_addr = _normalize_client_ip(getattr(req, "remote_addr", ""))
    if _is_trusted_proxy(remote_addr):
        forwarded_ip = _normalize_client_ip(req.headers.get("X-Real-IP", ""))
        if _is_valid_ip(forwarded_ip):
            return forwarded_ip
    return remote_addr


def _attest_positive_int(value, default=1):
    """Coerce untrusted integer-like values to a safe positive integer."""
    try:
        coerced = int(value)
    except (TypeError, ValueError):
        return default
    return coerced if coerced > 0 else default


def _attest_string_list(value):
    """Coerce a list-like field into a list of non-empty strings."""
    if not isinstance(value, list):
        return []
    items = []
    for item in value:
        text = _attest_text(item)
        if text:
            items.append(text)
    return items


def _validate_attestation_payload_shape(data):
    """Reject malformed attestation payload shapes before normalization."""
    for field_name, code in (
        ("device", "INVALID_DEVICE"),
        ("signals", "INVALID_SIGNALS"),
        ("report", "INVALID_REPORT"),
        ("fingerprint", "INVALID_FINGERPRINT"),
    ):
        if field_name in data and data[field_name] is not None and not isinstance(data[field_name], dict):
            return _attest_field_error(code, f"Field '{field_name}' must be a JSON object")

    for field_name in ("miner", "miner_id"):
        if field_name in data and data[field_name] is not None and not isinstance(data[field_name], str):
            return _attest_field_error("INVALID_MINER", f"Field '{field_name}' must be a non-empty string")
        if field_name in data and _attest_looks_like_solana_wallet(data[field_name]):
            return _attest_field_error(
                "INVALID_MINER_WALLET_FORMAT",
                "Solana-format wallet addresses cannot be used as RustChain miner IDs; create or use a native RTC wallet address",
            )
        if field_name in data and _attest_text(data[field_name]) and not _attest_valid_miner(data[field_name]):
            return _attest_field_error(
                "INVALID_MINER",
                "Fields 'miner' and 'miner_id' must use only letters, numbers, '.', '_', ':' or '-' "
                "and be at most 128 characters",
            )

    for field_name, code in (
        ("signature", "INVALID_SIGNATURE_TYPE"),
        ("public_key", "INVALID_PUBLIC_KEY_TYPE"),
    ):
        if field_name in data and data[field_name] is not None and not isinstance(data[field_name], str):
            return _attest_field_error(code, f"Field '{field_name}' must be a string")

    miner = _attest_valid_miner(data.get("miner")) or _attest_valid_miner(data.get("miner_id"))
    if not miner and not (_attest_text(data.get("miner")) or _attest_text(data.get("miner_id"))):
        return _attest_field_error(
            "MISSING_MINER",
            "Field 'miner' or 'miner_id' must be a non-empty identifier using only letters, numbers, '.', '_', ':' or '-'",
        )
    if not miner:
        return _attest_field_error(
            "INVALID_MINER",
            "Field 'miner' or 'miner_id' must use only letters, numbers, '.', '_', ':' or '-' and be at most 128 characters",
        )

    device = data.get("device")
    if isinstance(device, dict):
        if "cores" in device and not _attest_is_valid_positive_int(device.get("cores")):
            return _attest_field_error("INVALID_DEVICE_CORES", "Field 'device.cores' must be a positive integer between 1 and 4096", status=422)
        for field_name in ("device_family", "family", "device_arch", "arch", "device_model", "model", "cpu", "serial_number", "serial"):
            if field_name in device and device[field_name] is not None and not isinstance(device[field_name], str):
                return _attest_field_error("INVALID_DEVICE", f"Field 'device.{field_name}' must be a string")

    signals = data.get("signals")
    if isinstance(signals, dict):
        if "macs" in signals:
            macs = signals.get("macs")
            if not isinstance(macs, list) or any(_attest_text(mac) is None for mac in macs):
                return _attest_field_error("INVALID_SIGNALS_MACS", "Field 'signals.macs' must be a list of non-empty strings")
        for field_name in ("hostname", "serial"):
            if field_name in signals and signals[field_name] is not None and not isinstance(signals[field_name], str):
                return _attest_field_error("INVALID_SIGNALS", f"Field 'signals.{field_name}' must be a string")

    report = data.get("report")
    if isinstance(report, dict):
        for field_name in ("nonce", "commitment"):
            if field_name in report and report[field_name] is not None and not isinstance(report[field_name], str):
                return _attest_field_error("INVALID_REPORT", f"Field 'report.{field_name}' must be a string")

    fingerprint = data.get("fingerprint")
    if isinstance(fingerprint, dict) and "checks" in fingerprint and not isinstance(fingerprint.get("checks"), dict):
        return _attest_field_error("INVALID_FINGERPRINT_CHECKS", "Field 'fingerprint.checks' must be a JSON object")
    fingerprint_metric_error = _validate_fingerprint_metric_shapes(fingerprint)
    if fingerprint_metric_error:
        return fingerprint_metric_error

    required_sections = (
        ("device", "MISSING_DEVICE", "Field 'device' must include hardware metadata"),
        ("signals", "MISSING_SIGNALS", "Field 'signals' must include hardware signal metadata"),
    )
    for field_name, code, message in required_sections:
        section = data.get(field_name)
        if not isinstance(section, dict) or not section:
            return _attest_field_error(code, message, status=422)

    if (
        not isinstance(fingerprint, dict)
        or not isinstance(fingerprint.get("checks"), dict)
        or not fingerprint.get("checks")
    ):
        return _attest_field_error(
            "MISSING_FINGERPRINT",
            "Field 'fingerprint.checks' must include hardware fingerprint checks",
            status=422,
        )

    return None


def _normalize_attestation_device(device):
    """Shallow-normalize device metadata so malformed JSON shapes fail closed."""
    raw = _attest_mapping(device)
    normalized = {"cores": _attest_positive_int(raw.get("cores"), default=1)}
    for field in (
        "device_family",
        "family",
        "device_arch",
        "arch",
        "device_model",
        "model",
        "cpu",
        "serial_number",
        "serial",
    ):
        text = _attest_text(raw.get(field))
        if text is not None:
            normalized[field] = text
    return normalized


def _normalize_attestation_signals(signals):
    """Shallow-normalize signal metadata used by attestation validation."""
    raw = _attest_mapping(signals)
    normalized = {"macs": _attest_string_list(raw.get("macs"))}
    for field in ("hostname", "serial"):
        text = _attest_text(raw.get(field))
        if text is not None:
            normalized[field] = text
    return normalized


def _normalize_attestation_report(report):
    """Normalize report metadata used by challenge/ticket handling."""
    raw = _attest_mapping(report)
    normalized = {}
    for field in ("nonce", "commitment"):
        text = _attest_text(raw.get(field))
        if text is not None:
            normalized[field] = text
    return normalized


def attest_ensure_tables(conn):
    """Create the attestation nonce tables expected by replay protection."""
    conn.execute("CREATE TABLE IF NOT EXISTS nonces (nonce TEXT PRIMARY KEY, expires_at INTEGER)")
    # T2.1: a challenge may be BOUND to the identity that requested it. Additive column
    # so existing DBs upgrade in place; NULL bound_miner == legacy unbound nonce
    # (any miner may consume it), preserving backward compatibility for miners that
    # don't send miner_id to /attest/challenge. The ALTER is attempted idempotently and
    # is race/lock tolerant: on ANY OperationalError (duplicate-column from a concurrent
    # writer that won the race, or a transient "database is locked"), re-check the actual
    # schema — if the column is present we proceed, otherwise the error was real and we
    # re-raise. The PRAGMA only runs on the (rare) exception path.
    try:
        conn.execute("ALTER TABLE nonces ADD COLUMN bound_miner TEXT")
    except sqlite3.OperationalError:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(nonces)").fetchall()]  # fetchall-ok: pragma-result
        if "bound_miner" not in cols:
            raise
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS used_nonces (
            nonce TEXT PRIMARY KEY,
            miner_id TEXT NOT NULL,
            first_seen INTEGER NOT NULL,
            expires_at INTEGER NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_used_nonces_expires_at ON used_nonces(expires_at)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS attest_challenge_rate_limit (
            client_ip TEXT PRIMARY KEY,
            window_start INTEGER NOT NULL,
            request_count INTEGER NOT NULL
        )
        """
    )


def attest_cleanup_expired(conn, now_ts: Optional[int] = None):
    """Remove expired challenge and used-nonce rows."""
    now_ts = int(time.time()) if now_ts is None else int(now_ts)
    attest_ensure_tables(conn)
    conn.execute("DELETE FROM nonces WHERE expires_at < ?", (now_ts,))
    conn.execute("DELETE FROM used_nonces WHERE expires_at < ?", (now_ts,))
    conn.commit()


def attest_validate_challenge(conn, nonce: str, now_ts: Optional[int] = None,
                              required_miner: Optional[str] = None):
    """Validate and consume a one-time challenge nonce from the active node store.

    T2.1: if the challenge was issued BOUND to an identity (``bound_miner`` set), a
    submission claiming a different ``required_miner`` is rejected *without consuming*
    the nonce — so an attacker submitting the wrong identity cannot burn a rightful
    miner's live challenge (DoS), and a harvested/MITM'd nonce can't be replayed under
    another identity. An unbound (NULL) nonce stays consumable by any miner (legacy).
    """
    now_ts = int(time.time()) if now_ts is None else int(now_ts)
    attest_cleanup_expired(conn, now_ts=now_ts)
    row = conn.execute(
        "SELECT expires_at, bound_miner FROM nonces WHERE nonce = ? AND expires_at >= ?",
        (nonce, now_ts),
    ).fetchone()
    if not row:
        return False, "challenge_invalid", None

    expires_at = int(row[0])
    bound_miner = (row[1] or "").strip()
    if bound_miner and bound_miner != (required_miner or "").strip():
        # A BOUND nonce is consumable ONLY by its bound identity — a mismatch OR a
        # missing/empty required_miner is rejected (a caller cannot dodge the binding
        # by omitting its identity). Do NOT delete: leave the nonce for its owner.
        return False, "nonce_identity_mismatch", None

    deleted = conn.execute(
        "DELETE FROM nonces WHERE nonce = ? AND expires_at >= ? "
        "AND (bound_miner IS NULL OR TRIM(bound_miner) = '' OR TRIM(bound_miner) = ?)",
        (nonce, now_ts, (required_miner or "").strip()),
    ).rowcount
    conn.commit()
    if deleted != 1:
        return False, "challenge_invalid", None
    return True, None, expires_at


_ATTEST_NONCE_LOCK = Lock()


def attest_validate_and_store_nonce(
    conn,
    miner: str,
    nonce: str,
    now_ts: Optional[int] = None,
):
    """Require a live server-issued challenge and atomically persist accepted attestation nonces."""
    now_ts = int(time.time()) if now_ts is None else int(now_ts)
    nonce = _attest_text(nonce)
    miner = _attest_valid_miner(miner) or _attest_text(miner) or ""
    if nonce is None:
        return False, "missing_nonce", None

    with _ATTEST_NONCE_LOCK:
        attest_cleanup_expired(conn, now_ts=now_ts)
        replay_row = conn.execute(
            "SELECT 1 FROM used_nonces WHERE nonce = ?",
            (nonce,),
        ).fetchone()
        if replay_row:
            return False, "nonce_replay", None

        ok, err, challenge_expires_at = attest_validate_challenge(
            conn, nonce, now_ts=now_ts, required_miner=(miner or None)
        )
        if not ok:
            return False, err, None

        expires_at = int(challenge_expires_at)
        try:
            inserted = conn.execute(
                "INSERT OR IGNORE INTO used_nonces (nonce, miner_id, first_seen, expires_at) VALUES (?, ?, ?, ?)",
                (nonce, miner, now_ts, expires_at),
            ).rowcount
            conn.commit()
        except sqlite3.IntegrityError:
            conn.rollback()
            return False, "nonce_replay", None
        if inserted != 1:
            return False, "nonce_replay", None
        return True, None, expires_at

# Register Hall of Rust blueprint (tables initialized after DB_PATH is set)
try:
    from hall_of_rust import hall_bp
    app.register_blueprint(hall_bp)
    print("[INIT] Hall of Rust blueprint registered")
except ImportError as e:
    print(f"[INIT] Hall of Rust not available: {e}")

# x402 + Coinbase Wallet endpoints (swap-info, link-coinbase)
try:
    import rustchain_x402
    rustchain_x402.init_app(app, "/root/rustchain/rustchain_v2.db")
    print("[x402] RustChain wallet endpoints loaded")
except Exception as e:
    print(f"[WARN] rustchain_x402 not loaded: {e}")


def _beacon_x402_get_db():
    conn = getattr(g, "_beacon_x402_db", None)
    if conn is None:
        db_path = os.environ.get("RUSTCHAIN_DB_PATH") or os.environ.get("DB_PATH") or "./rustchain_v2.db"
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        g._beacon_x402_db = conn
    return conn


try:
    import beacon_x402
    beacon_x402.init_app(app, _beacon_x402_get_db)
    print("[x402] Beacon premium endpoints loaded")
except Exception as e:
    print(f"[WARN] beacon_x402 not loaded: {e}")

@app.before_request
def _start_timer():
    g._ts = time.time()
    g.request_id = request.headers.get("X-Request-Id") or uuid.uuid4().hex
    rate_limit_path = _admin_rate_limit_bucket_path(request.path)
    if rate_limit_path:
        allowed, retry_after = _check_admin_rate_limit(get_client_ip(), rate_limit_path)
        if not allowed:
            return _admin_rate_limit_response(retry_after)


@app.teardown_appcontext
def _close_beacon_x402_db(_exc):
    conn = getattr(g, "_beacon_x402_db", None)
    if conn is not None:
        conn.close()
        g._beacon_x402_db = None

def _normalize_client_ip(raw_value) -> str:
    """Normalize a peer/header IP string down to the first address token."""
    if raw_value is None:
        return ""
    if not isinstance(raw_value, str):
        raw_value = str(raw_value)
    value = raw_value.strip()
    if not value:
        return ""
    if "," in value:
        value = value.split(",")[0].strip()
    return value


def _trusted_proxy_networks():
    """Return trusted reverse proxy networks from RC_TRUSTED_PROXY_IPS."""
    raw = os.environ.get("RC_TRUSTED_PROXY_IPS", "127.0.0.1/32,::1/128")
    networks = []
    for token in raw.split(","):
        entry = token.strip()
        if not entry:
            continue
        try:
            if "/" in entry:
                networks.append(ipaddress.ip_network(entry, strict=False))
            else:
                parsed_ip = ipaddress.ip_address(entry)
                suffix = "/32" if parsed_ip.version == 4 else "/128"
                networks.append(ipaddress.ip_network(f"{entry}{suffix}", strict=False))
        except ValueError:
            continue
    return networks


def _is_trusted_proxy(remote_addr: str) -> bool:
    """Whether the direct peer is an allowlisted reverse proxy."""
    remote_ip = _normalize_client_ip(remote_addr)
    if not remote_ip:
        return False
    try:
        parsed_ip = ipaddress.ip_address(remote_ip)
    except ValueError:
        return False
    return any(parsed_ip in network for network in _trusted_proxy_networks())


def _is_valid_ip(value: str) -> bool:
    """True if value parses as a literal IPv4/IPv6 address."""
    if not value:
        return False
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


def get_client_ip():
    """Trusted client IP for rate limits and accounting surfaces."""
    return client_ip_from_request(request)


SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' data: https://fonts.gstatic.com; "
        "img-src 'self' data: https://img.shields.io; "
        "connect-src 'self' https://raw.githubusercontent.com"
    ),
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}


@app.after_request
def _after(resp):
    try:
        dur = time.time() - getattr(g, "_ts", time.time())
        # Routine successes are DEBUG: at INFO, every 2xx/3xx request put a JSON
        # line in syslog via journald (~140k lines/day on node1, 2026-10-07).
        # Errors (4xx/5xx) stay at INFO. RC_LOG_ALL_REQUESTS=1 restores the old
        # behaviour (every request at INFO).
        noisy = resp.status_code < 400 and os.environ.get("RC_LOG_ALL_REQUESTS") != "1"
        rec = {
            "ts": int(time.time()),
            "lvl": "DEBUG" if noisy else "INFO",
            "req_id": getattr(g, "request_id", "-"),
            "method": request.method,
            "path": request.path,
            "status": resp.status_code,
            "ip": get_client_ip(),
            "dur_ms": int(dur * 1000),
        }
        line = json.dumps(rec, separators=(",", ":"))
        if noisy:
            app.logger.debug(line)
        else:
            app.logger.info(line)
    except Exception:
        pass
    resp.headers["X-Request-Id"] = getattr(g, "request_id", "-")
    for header, value in SECURITY_HEADERS.items():
        if header not in resp.headers:
            resp.headers[header] = value
    return resp


# ============================================================================
# LIGHT CLIENT (static, served from node origin to avoid CORS)
# ============================================================================

@app.route("/light")
def light_client_entry():
    # Avoid caching during bounty iteration.
    resp = send_from_directory(LIGHTCLIENT_DIR, "index.html")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/light-client/<path:subpath>")
def light_client_static(subpath: str):
    # Minimal path traversal protection; send_from_directory already protects,
    # but keep behavior explicit.
    if ".." in subpath or subpath.startswith(("/", "\\")):
        abort(404)
    resp = send_from_directory(LIGHTCLIENT_DIR, subpath)
    # Let browser cache vendor JS, but keep default safe.
    if subpath.startswith("vendor/"):
        resp.headers["Cache-Control"] = "public, max-age=86400"
    else:
        resp.headers["Cache-Control"] = "no-store"
    return resp

# OpenAPI 3.0.3 Specification
OPENAPI = {
    "openapi": "3.0.3",
    "info": {
        "title": "RustChain v2 API",
        "version": "2.1.0-rip8",
        "description": "RustChain v2 Integrated Server API with Epoch Rewards, Withdrawals, and Finality"
    },
    "servers": [
        {"url": "http://localhost:8099", "description": "Local development server"}
    ],
    "paths": {
        "/attest/challenge": {
            "post": {
                "summary": "Get hardware attestation challenge",
                "requestBody": {
                    "content": {"application/json": {"schema": {"type": "object"}}}
                },
                "responses": {
                    "200": {
                        "description": "Challenge issued",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "nonce": {"type": "string"},
                                        "expires_at": {"type": "integer"},
                                        "server_time": {"type": "integer"}
                                    }
                                }
                            }
                        }
                    }
                }
            }
        },
        "/attest/submit": {
            "post": {
                "summary": "Submit hardware attestation",
                "requestBody": {
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "report": {
                                        "type": "object",
                                        "properties": {
                                            "nonce": {"type": "string"},
                                            "device": {"type": "object"},
                                            "commitment": {"type": "string"}
                                        }
                                    }
                                }
                            }
                        }
                    }
                },
                "responses": {
                    "200": {
                        "description": "Attestation accepted",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "ticket_id": {"type": "string"},
                                        "status": {"type": "string"},
                                        "device": {"type": "object"}
                                    }
                                }
                            }
                        }
                    }
                }
            }
        },
        "/epoch": {
            "get": {
                "summary": "Get current epoch information",
                "responses": {
                    "200": {
                        "description": "Current epoch info",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "epoch": {"type": "integer"},
                                        "slot": {"type": "integer"},
                                        "epoch_pot": {"type": "number"},
                                        "enrolled_miners": {"type": "integer"},
                                        "blocks_per_epoch": {"type": "integer"}
                                    }
                                }
                            }
                        }
                    }
                }
            }
        },
        "/epoch/enroll": {
            "post": {
                "summary": "Enroll in current epoch",
                "requestBody": {
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "miner_pubkey": {"type": "string"},
                                    "device": {
                                        "type": "object",
                                        "properties": {
                                            "family": {"type": "string"},
                                            "arch": {"type": "string"}
                                        }
                                    }
                                }
                            }
                        }
                    }
                },
                "responses": {
                    "200": {
                        "description": "Enrollment successful",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "ok": {"type": "boolean"},
                                        "epoch": {"type": "integer"},
                                        "weight": {"type": "number"},
                                        "miner_pk": {"type": "string"}
                                    }
                                }
                            }
                        }
                    }
                }
            }
        },
        "/withdraw/register": {
            "post": {
                "summary": "Register SR25519 key for withdrawals",
                "requestBody": {
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "miner_pk": {"type": "string"},
                                    "pubkey_sr25519": {"type": "string"}
                                }
                            }
                        }
                    }
                },
                "responses": {
                    "200": {
                        "description": "Key registered",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "miner_pk": {"type": "string"},
                                        "pubkey_registered": {"type": "boolean"},
                                        "can_withdraw": {"type": "boolean"}
                                    }
                                }
                            }
                        }
                    }
                }
            }
        },
        "/withdraw/request": {
            "post": {
                "summary": "Request RTC withdrawal",
                "requestBody": {
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "miner_pk": {"type": "string"},
                                    "amount": {"type": "number"},
                                    "destination": {"type": "string"},
                                    "signature": {"type": "string"},
                                    "nonce": {"type": "string"}
                                }
                            }
                        }
                    }
                },
                "responses": {
                    "200": {
                        "description": "Withdrawal requested",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "withdrawal_id": {"type": "string"},
                                        "status": {"type": "string"},
                                        "amount": {"type": "number"},
                                        "fee": {"type": "number"},
                                        "net_amount": {"type": "number"}
                                    }
                                }
                            }
                        }
                    }
                }
            }
        },
        "/withdraw/status/{withdrawal_id}": {
            "get": {
                "summary": "Get withdrawal status",
                "parameters": [
                    {
                        "name": "withdrawal_id",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string"}
                    }
                ],
                "responses": {
                    "200": {
                        "description": "Withdrawal status",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "withdrawal_id": {"type": "string"},
                                        "miner_pk": {"type": "string"},
                                        "amount": {"type": "number"},
                                        "fee": {"type": "number"},
                                        "destination": {"type": "string"},
                                        "status": {"type": "string"},
                                        "created_at": {"type": "integer"},
                                        "processed_at": {"type": "integer"},
                                        "tx_hash": {"type": "string"},
                                        "error_msg": {"type": "string"}
                                    }
                                }
                            }
                        }
                    }
                }
            }
        },
        "/withdraw/history/{miner_pk}": {
            "get": {
                "summary": "Get withdrawal history",
                "parameters": [
                    {
                        "name": "miner_pk",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string"}
                    },
                    {
                        "name": "limit",
                        "in": "query",
                        "schema": {"type": "integer", "default": 50}
                    }
                ],
                "responses": {
                    "200": {
                        "description": "Withdrawal history",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "miner_pk": {"type": "string"},
                                        "current_balance": {"type": "number"},
                                        "withdrawals": {
                                            "type": "array",
                                            "items": {
                                                "type": "object",
                                                "properties": {
                                                    "withdrawal_id": {"type": "string"},
                                                    "amount": {"type": "number"},
                                                    "fee": {"type": "number"},
                                                    "destination": {"type": "string"},
                                                    "status": {"type": "string"},
                                                    "created_at": {"type": "integer"},
                                                    "processed_at": {"type": "integer"},
                                                    "tx_hash": {"type": "string"}
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        },
        "/balance/{miner_pk}": {
            "get": {
                "summary": "Get miner balance",
                "parameters": [
                    {
                        "name": "miner_pk",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string"}
                    }
                ],
                "responses": {
                    "200": {
                        "description": "Miner balance",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "miner_pk": {"type": "string"},
                                        "balance_rtc": {"type": "number"}
                                    }
                                }
                            }
                        }
                    }
                }
            }
        },
        "/api/stats": {
            "get": {
                "summary": "Get system statistics",
                "responses": {
                    "200": {
                        "description": "System stats",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "version": {"type": "string"},
                                        "chain_id": {"type": "string"},
                                        "epoch": {"type": "integer"},
                                        "block_time": {"type": "integer"},
                                        "total_miners": {"type": "integer"},
                                        "total_balance": {"type": "number"},
                                        "pending_withdrawals": {"type": "integer"},
                                        "features": {
                                            "type": "array",
                                            "items": {"type": "string"}
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        },
        "/wallet/balance": {
            "get": {
                "summary": "Get wallet balance (requires wallet address)",
                "parameters": [
                    {
                        "name": "address",
                        "in": "query",
                        "required": True,
                        "schema": {"type": "string"},
                        "description": "Wallet address (RTC...)"
                    }
                ],
                "responses": {
                    "200": {
                        "description": "Wallet balance",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "address": {"type": "string"},
                                        "balance": {"type": "number"}
                                    }
                                }
                            }
                        }
                    }
                }
            }
        },
        "/metrics": {
            "get": {
                "summary": "Prometheus metrics",
                "responses": {
                    "200": {
                        "description": "Prometheus metrics",
                        "content": {"text/plain": {"schema": {"type": "string"}}}
                    }
                }
            }
        }
    }
}

# Configuration
BLOCK_TIME = 600  # 10 minutes
GENESIS_TIMESTAMP = int(os.environ.get("RC_GENESIS_TIMESTAMP", "1764706927"))  # mainnet: first block (Dec 2, 2025); testnet overrides via env
EPOCH_SLOTS = 144  # 24 hours at 10-min blocks
PER_EPOCH_RTC = 1.5  # Total RTC distributed per epoch across all miners
PER_BLOCK_RTC = PER_EPOCH_RTC / EPOCH_SLOTS  # ~0.0104 RTC per block
TOTAL_SUPPLY_RTC = 8_388_608  # Exactly 2**23 — pure binary, immutable
TOTAL_SUPPLY_URTC = int(TOTAL_SUPPLY_RTC * 1_000_000)  # 8,388,608,000,000 uRTC
ACCOUNT_UNIT = 1_000_000  # balances.amount_i64 uses micro-RTC.
UTXO_UNIT = 100_000_000   # UTXO values use nano-RTC.
# finalize_epoch derives UTXO reward values as amount_i64 * (UTXO_UNIT // ACCOUNT_UNIT);
# that is exact only while the ratio is an integer.
assert UTXO_UNIT % ACCOUNT_UNIT == 0, "UTXO_UNIT must be an integer multiple of ACCOUNT_UNIT"
# UNIT is the micro-RTC account unit. Several balance/ledger endpoints reference
# bare `UNIT`; it was historically imported from rewards_implementation_rip200,
# but that import is best-effort (HAVE_REWARDS) and is skipped when the rewards
# module is absent — leaving `UNIT` undefined and 500-ing /wallet/balance and the
# share/ledger views. Define it here unconditionally so those money-display paths
# never depend on the optional rewards import. (== ACCOUNT_UNIT == rewards UNIT.)
UNIT = ACCOUNT_UNIT
ENFORCE = False  # Start with enforcement off
CHAIN_ID = os.environ.get("RC_CHAIN_ID", "rustchain-mainnet-v2")  # testnet overrides via env (e.g. rustchain-testnet-v2)
MIN_WITHDRAWAL = 0.1  # RTC
WITHDRAWAL_FEE = 0.01  # RTC
MAX_DAILY_WITHDRAWAL = 1000.0  # RTC

GOVERNANCE_ACTIVE_SECONDS = 7 * 24 * 60 * 60
GOVERNANCE_MIN_PROPOSER_BALANCE_RTC = 10.0
GOVERNANCE_ACTIVE_MINER_WINDOW_SECONDS = 3600
GOVERNANCE_DESCRIPTION_MAX_LEN = 4_000

EPOCH_WEIGHT_SCALE = 1_000_000_000
MAX_EPOCH_WEIGHT = 10_000
MAX_EPOCH_WEIGHT_UNITS = MAX_EPOCH_WEIGHT * EPOCH_WEIGHT_SCALE
FAILED_FINGERPRINT_WEIGHT_UNITS = 0


def epoch_weight_to_units(weight) -> int:
    """Convert a display weight to fixed-point integer units.

    FAIL CLOSED (#8619): this is the single converter every epoch_enroll
    weight write goes through, so it must never raise and never emit a value
    the INTEGER column cannot hold.
      * non-numeric / NaN / +-inf / negative  -> 0 units
      * anything above MAX_EPOCH_WEIGHT       -> MAX_EPOCH_WEIGHT_UNITS
    Before this, Decimal("NaN") raised decimal.InvalidOperation and
    Decimal("Infinity") raised OverflowError at int(), both unhandled on the
    attestation auto-enroll path, and 1e308 produced a 317-digit integer that
    sqlite3 refuses to bind.
    """
    try:
        value = Decimal(str(weight))
    except Exception:
        return 0
    if not value.is_finite():
        return 0
    if value <= 0:
        return 0
    if value >= Decimal(MAX_EPOCH_WEIGHT):
        return MAX_EPOCH_WEIGHT_UNITS
    units = int((value * Decimal(EPOCH_WEIGHT_SCALE)).to_integral_value(rounding=ROUND_HALF_UP))
    return max(0, min(units, MAX_EPOCH_WEIGHT_UNITS))


def epoch_weight_units_to_display(weight_units: int) -> float:
    """Convert fixed-point weight units to a display/API weight."""
    return float(Decimal(int(weight_units)) / Decimal(EPOCH_WEIGHT_SCALE))


def normalize_epoch_weight_units(raw_weight) -> int:
    """Read either new INTEGER weights or legacy REAL weights deterministically."""
    if isinstance(raw_weight, int):
        return max(0, raw_weight)
    return epoch_weight_to_units(raw_weight)


def ensure_epoch_enroll_integer_weights(conn: sqlite3.Connection):
    """Migrate legacy REAL epoch weights to fixed-point INTEGER storage."""
    columns = conn.execute("PRAGMA table_info(epoch_enroll)").fetchall()
    weight_column = next((col for col in columns if col[1] == "weight"), None)
    if not weight_column:
        return
    if str(weight_column[2]).upper() == "INTEGER":
        return

    rows = conn.execute("SELECT epoch, miner_pk, weight FROM epoch_enroll").fetchall()
    conn.execute("ALTER TABLE epoch_enroll RENAME TO epoch_enroll_legacy_real")
    conn.execute(
        "CREATE TABLE epoch_enroll (epoch INTEGER, miner_pk TEXT, weight INTEGER, PRIMARY KEY (epoch, miner_pk))"
    )
    conn.executemany(
        "INSERT OR REPLACE INTO epoch_enroll (epoch, miner_pk, weight) VALUES (?, ?, ?)",
        [(epoch, miner_pk, epoch_weight_to_units(weight)) for epoch, miner_pk, weight in rows],
    )
    conn.execute("DROP TABLE epoch_enroll_legacy_real")


# Prometheus metrics
withdrawal_requests = Counter('rustchain_withdrawal_requests', 'Total withdrawal requests')
withdrawal_completed = Counter('rustchain_withdrawal_completed', 'Completed withdrawals')
withdrawal_failed = Counter('rustchain_withdrawal_failed', 'Failed withdrawals')
balance_gauge = Gauge('rustchain_miner_balance', 'Miner balance', ['miner_pk'])
epoch_gauge = Gauge('rustchain_current_epoch', 'Current epoch')
withdrawal_queue_size = Gauge('rustchain_withdrawal_queue', 'Pending withdrawals')

# Database setup
# Allow env override for local dev / different deployments.
DB_PATH = os.environ.get("RUSTCHAIN_DB_PATH") or os.environ.get("DB_PATH") or "./rustchain_v2.db"

# Set Flask app config for DB_PATH
app.config["DB_PATH"] = DB_PATH

# Initialize Hall of Rust tables
try:
    from hall_of_rust import init_hall_tables
    init_hall_tables(DB_PATH)
except Exception as e:
    print(f"[INIT] Hall tables init: {e}")

# Register rewards routes
# RIP-200 rewards routes are defined natively in this file, NOT registered from
# rewards_implementation_rip200. The module's register_rewards_rip200() defines
# /rewards/settle, /wallet/balance, /wallet/balances/all and /lottery/eligibility,
# all four of which already exist here (see 6774, 10718, 10804, 12310) — and the
# module's versions REQUIRE an admin key on /wallet/balance, /wallet/balances/all
# and /lottery/eligibility, while the live handlers here are public.
#
# Registering the module would have shadowed the public handlers with admin-gated
# ones (Flask raises no assertion because the function names differ, so the first
# rule registered simply wins), silently 401-ing every balance lookup made by the
# block explorer, wallet clients and miner dashboards.
#
# Its one route with no counterpart here, /consensus/round_robin_status, is
# reproduced natively below with its admin gate intact. Do not re-add the
# module registration.

# RIP-201: Fleet immune system endpoints
if HAVE_FLEET_IMMUNE:
    try:
        register_fleet_endpoints(app, DB_PATH)
        print("[RIP-201] Fleet immune endpoints registered")
    except Exception as e:
        print(f"[RIP-201] Failed to register fleet endpoints: {e}")

# RIP-305: Airdrop V2 endpoints
if HAVE_AIRDROP:
    try:
        # A5: without db_path AirdropV2 falls back to a per-process :memory:
        # SQLite DB (one per gunicorn worker, wiped on every restart), so the
        # one-claim-per-user rule never persisted. Share the node's DB file.
        airdrop_instance = AirdropV2(db_path=DB_PATH)
        init_airdrop_routes(app, airdrop_instance, DB_PATH)
        print("[RIP-305] Airdrop V2 endpoints registered")
    except Exception as e:
        print(f"[RIP-305] Failed to register airdrop endpoints: {e}")

# RIP-0305 Track C: Bridge API + Lock Ledger endpoints
if HAVE_BRIDGE:
    try:
        register_bridge_routes(app)
        register_lock_ledger_routes(app)
        register_federation_routes(app)
        register_reconciliation_routes(app)
        # Init reconciliation snapshot table if not present
        try:
            with sqlite3.connect(DB_PATH) as _conn:
                init_reconciliation_schema(_conn.cursor())
                _conn.commit()
        except Exception as _e:
            print(f"[FEDERATION] reconciliation schema init warning: {_e}")
        print("[RIP-0305 Track C] Bridge API + Lock Ledger endpoints registered")
        print("[FEDERATION] Bridge federation read-only endpoints registered")
        print("[FEDERATION] Bridge reconciliation endpoints registered")
    except Exception as e:
        print(f"[RIP-0305 Track C] Failed to register bridge endpoints: {e}")

# NOTE: the canonical /api/v1/* read API is registered further down, directly
# after current_slot()/slot_to_epoch() are defined. Registering it here raised
# NameError (those helpers are defined ~3800 lines later), the except swallowed
# it, and every /api/v1/* path 404'd in production.

# RIP-302 Agent Economy endpoints used by the explorer dashboard
try:
    if REPO_ROOT not in sys.path:
        sys.path.insert(0, REPO_ROOT)
    from rip302_agent_economy import register_agent_economy

    register_agent_economy(app, DB_PATH)
    print("[RIP-302] Agent Economy endpoints registered")
except ImportError as e:
    print(f"[RIP-302] Agent Economy module not available: {e}")
except Exception as e:
    print(f"[RIP-302] Failed to register Agent Economy endpoints: {e}")

# Ergo anchor transparency endpoints used by explorer/navigation links.
_ANCHOR_ROUTES_REGISTERED = False
try:
    from rustchain_ergo_anchor import AnchorService, create_anchor_api_routes

    create_anchor_api_routes(app, AnchorService(DB_PATH))
    _ANCHOR_ROUTES_REGISTERED = True
    print("[ANCHOR] Ergo anchor read-only endpoints registered")
except ImportError as e:
    print(f"[ANCHOR] Ergo anchor module not available: {e}")
except Exception as e:
    print(f"[ANCHOR] Failed to register Ergo anchor endpoints: {e}")


if not _ANCHOR_ROUTES_REGISTERED:
    def _fallback_anchor_int_arg(name, default, minimum, maximum=None):
        raw_value = request.args.get(name)
        if raw_value is None or raw_value == "":
            return default, None
        try:
            value = int(raw_value)
        except (TypeError, ValueError):
            return None, f"{name}_must_be_integer"
        if value < minimum:
            return None, f"{name}_must_be_at_least_{minimum}"
        if maximum is not None:
            value = min(value, maximum)
        return value, None

    def _ensure_fallback_anchor_table(cursor):
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS ergo_anchors (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                rustchain_height INTEGER NOT NULL,
                rustchain_hash TEXT NOT NULL,
                commitment_hash TEXT NOT NULL,
                ergo_tx_id TEXT NOT NULL,
                ergo_height INTEGER,
                confirmations INTEGER DEFAULT 0,
                status TEXT DEFAULT 'pending',
                created_at INTEGER NOT NULL
            )
        """)

    @app.route("/anchor/list", methods=["GET"])
    def fallback_anchor_list():
        limit, error = _fallback_anchor_int_arg("limit", 50, 1, 100)
        if error:
            return jsonify({"error": error}), 400
        offset, error = _fallback_anchor_int_arg("offset", 0, 0, 10_000)
        if error:
            return jsonify({"error": error}), 400

        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            _ensure_fallback_anchor_table(cursor)
            rows = cursor.execute("""
                SELECT * FROM ergo_anchors
                ORDER BY rustchain_height DESC
                LIMIT ? OFFSET ?
            """, (limit, offset)).fetchall()

        return jsonify({
            "count": len(rows),
            "anchors": [dict(row) for row in rows],
        })


@app.route("/anchors", methods=["GET"])
def anchors_alias():
    return redirect("/anchor/list", code=302)

# BoTTube RSS/Atom Feed endpoints (Issue #759)
if HAVE_BOTTUBE_FEED:
    try:
        init_feed_routes(app)
    except Exception as e:
        print(f"[BoTTube Feed] Failed to register feed endpoints: {e}")


def _ensure_transfer_ledger_table(db):
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts INTEGER NOT NULL,
            epoch INTEGER NOT NULL,
            miner_id TEXT NOT NULL,
            delta_i64 INTEGER NOT NULL,
            reason TEXT
        )
        """
    )


def _migrate_headers_columns(c):
    """Idempotently add the signed-header columns (``miner_id``, ``message_hex``,
    ``signature_hex``, ``pubkey_hex``, ``ts``) to ``headers`` if a prior run of
    ``CREATE TABLE IF NOT EXISTS headers(slot, header_json)`` left the table in
    its original two-column shape.

    Every real consumer of this table — ``/headers/ingest_signed`` (INSERT),
    ``/headers/tip`` (SELECT), the ``api_v1`` blueprint's ``/blocks*`` routes and
    ``rustchain_p2p_sync_secure.get_blocks_for_sync`` — reads or writes these five
    columns and none of them ever wrote/read ``header_json``. Without this
    migration a brand-new node crashes on the very first signed header it
    receives with ``sqlite3.OperationalError: table headers has no column named
    miner_id``.

    Idempotent + safe on an existing/populated table: ``ALTER TABLE ... ADD
    COLUMN`` only needs a nullable column (or a constant default) to work on a
    non-empty SQLite table, and no code path here requires these NOT NULL at the
    schema level — the row is fully populated in the same INSERT that creates it.
    """
    _hdr_cols = {row[1] for row in c.execute("PRAGMA table_info(headers)").fetchall()}  # fetchall-ok: pragma-result
    if not _hdr_cols:
        return  # table not created yet (fresh DB path creates it with all columns implicitly on next run)
    for _col, _ctype in (
        ("miner_id", "TEXT"),
        ("message_hex", "TEXT"),
        ("signature_hex", "TEXT"),
        ("pubkey_hex", "TEXT"),
        ("ts", "INTEGER"),
    ):
        if _col not in _hdr_cols:
            c.execute("ALTER TABLE headers ADD COLUMN %s %s" % (_col, _ctype))
            logging.info(f"[migrate] headers: added missing column {_col}")


def _migrate_miner_header_keys_composite(c):
    """Idempotently upgrade a legacy single-column-PK ``miner_header_keys`` to the
    composite ``(miner_id, pubkey_hex)`` PK so one wallet identity can hold a header
    key per device (multi-device) instead of last-writer-wins overwriting (which broke
    the non-last device's signed-header verification).

    COLUMN-PRESERVING: production tables may carry extra columns (e.g. an ``added_at``
    timestamp) absent from the canonical CREATE; the rebuild reconstructs every existing
    column (type / NOT NULL / DEFAULT), so no column or row is dropped. Idempotent: only
    rebuilds a table still carrying the old single-column ``PRIMARY KEY(miner_id)``.
    Verified by a dry-run against a 247,619-row production snapshot.

    T3.4 — ATOMIC: the RENAME→CREATE→INSERT→DROP rebuild is wrapped in a SAVEPOINT so it
    is all-or-nothing regardless of the surrounding transaction state. Previously a crash
    or error after the RENAME but before the DROP could leave the original table renamed
    to ``*_legacy_single`` with a fresh EMPTY composite table in its place; on the next
    start the migration check sees the composite PK already present and SKIPS, stranding
    every key in ``*_legacy_single`` — a silent loss of the block-header trust anchor.
    ``ROLLBACK TO`` restores the original table intact for a clean retry. (A SAVEPOINT,
    not BEGIN IMMEDIATE: init_db has already run DML by this point, so a transaction may
    be open; SAVEPOINT nests cleanly and still rolls back DDL in SQLite.)
    """
    _mhk_cols = c.execute("PRAGMA table_info(miner_header_keys)").fetchall()  # fetchall-ok: pragma-result
    _mhk_pk = [col[1] for col in _mhk_cols if col[5]]  # col[5] = pk position (>0 means part of PK)
    _mhk_names = [col[1] for col in _mhk_cols]
    if not (_mhk_pk == ["miner_id"] and "miner_id" in _mhk_names and "pubkey_hex" in _mhk_names):
        return  # already composite (or unexpected shape) — nothing to migrate

    # Reconstruct each column's definition WITHOUT an inline PRIMARY KEY, then add a
    # table-level composite PK. Defaults are always parenthesized — valid for literals
    # AND expression defaults like (strftime('%s','now')), which PRAGMA returns without
    # the surrounding parens.
    _mhk_defs, _mhk_list = [], []
    for _cid, _name, _ctype, _notnull, _dflt, _pk in _mhk_cols:
        _d = '"%s" %s' % (_name, _ctype or "TEXT")
        if _notnull:
            _d += " NOT NULL"
        if _dflt is not None:
            _d += " DEFAULT (%s)" % _dflt
        _mhk_defs.append(_d)
        _mhk_list.append('"%s"' % _name)
    _mhk_cols_sql = ", ".join(_mhk_defs)
    _mhk_col_list = ", ".join(_mhk_list)

    c.execute("SAVEPOINT mhk_composite_migrate")
    try:
        c.execute("ALTER TABLE miner_header_keys RENAME TO miner_header_keys_legacy_single")
        c.execute("CREATE TABLE miner_header_keys (%s, PRIMARY KEY (miner_id, pubkey_hex))" % _mhk_cols_sql)
        c.execute(
            "INSERT OR IGNORE INTO miner_header_keys (%s) SELECT %s FROM miner_header_keys_legacy_single"
            % (_mhk_col_list, _mhk_col_list)
        )
        c.execute("DROP TABLE miner_header_keys_legacy_single")
    except Exception:
        # Undo every step of the rebuild as a unit; the original table is restored.
        c.execute("ROLLBACK TO mhk_composite_migrate")
        c.execute("RELEASE mhk_composite_migrate")
        raise
    c.execute("RELEASE mhk_composite_migrate")
    logging.info("[migrate] miner_header_keys upgraded to composite (miner_id, pubkey_hex) PK; preserved columns: %s" % _mhk_names)


def init_db():
    """Initialize all database tables"""
    with closing(sqlite3.connect(DB_PATH)) as c:
        # Core tables
        attest_ensure_tables(c)
        c.execute("CREATE TABLE IF NOT EXISTS tickets (ticket_id TEXT PRIMARY KEY, expires_at INTEGER, commitment TEXT)")

        # Epoch tables
        c.execute("CREATE TABLE IF NOT EXISTS epoch_state (epoch INTEGER PRIMARY KEY, accepted_blocks INTEGER DEFAULT 0, finalized INTEGER DEFAULT 0, settled INTEGER DEFAULT 0, settled_ts INTEGER)")
        # Idempotent migration: settlement paths require settled/settled_ts; add
        # them on pre-existing epoch_state tables so the replay guard cannot be
        # silently disabled by a missing column.
        _epoch_state_cols = {row[1] for row in c.execute("PRAGMA table_info(epoch_state)").fetchall()}
        if "settled" not in _epoch_state_cols:
            c.execute("ALTER TABLE epoch_state ADD COLUMN settled INTEGER DEFAULT 0")
        if "settled_ts" not in _epoch_state_cols:
            c.execute("ALTER TABLE epoch_state ADD COLUMN settled_ts INTEGER")
        # Upgrade-safety backfill: any epoch already rewarded via the
        # epoch_rewards settlement path must be marked settled so the atomic
        # finalize_epoch guard cannot re-claim and re-credit it after upgrade.
        try:
            # (1) Insert a settled row for any rewarded epoch that has NO
            # epoch_state row at all — otherwise finalize_epoch would INSERT it
            # with settled=0 and credit the epoch a second time.
            c.execute(
                "INSERT OR IGNORE INTO epoch_state (epoch, settled, settled_ts) "
                "SELECT DISTINCT epoch, 1, ? FROM epoch_rewards",
                (int(time.time()),)
            )
            # (2) Mark any existing-but-unsettled rewarded epoch as settled.
            c.execute(
                "UPDATE epoch_state SET settled = 1 "
                "WHERE settled = 0 AND epoch IN (SELECT DISTINCT epoch FROM epoch_rewards)"
            )
        except sqlite3.OperationalError as _bf_err:
            # Only tolerate the expected absent optional epoch_rewards table;
            # never silently skip the monetary backfill for any other error.
            _bf_msg = str(_bf_err).lower()
            if not ("no such table" in _bf_msg and "epoch_rewards" in _bf_msg):
                raise
        c.execute("CREATE TABLE IF NOT EXISTS epoch_enroll (epoch INTEGER, miner_pk TEXT, weight INTEGER, PRIMARY KEY (epoch, miner_pk))")
        ensure_epoch_enroll_integer_weights(c)
        c.execute("CREATE TABLE IF NOT EXISTS balances (miner_pk TEXT PRIMARY KEY, balance_rtc REAL DEFAULT 0)")
        _ensure_transfer_ledger_table(c)
        ensure_fingerprint_history_table(c)
        ensure_epoch_fingerprint_rotation_table(c)
        social_mining.init_tables(c)

        # Pending transfers (2-phase commit)
        # NOTE: Production DBs may already have a different balances schema; this table is additive.
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS pending_ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts INTEGER NOT NULL,
                epoch INTEGER NOT NULL,
                from_miner TEXT NOT NULL,
                to_miner TEXT NOT NULL,
                amount_i64 INTEGER NOT NULL,
                reason TEXT,
                status TEXT DEFAULT 'pending',
                created_at INTEGER NOT NULL,
                confirms_at INTEGER NOT NULL,
                tx_hash TEXT,
                voided_by TEXT,
                voided_reason TEXT,
                confirmed_at INTEGER
            )
            """
        )

        # Replay protection for signed transfers
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS transfer_nonces (
                from_address TEXT NOT NULL,
                nonce TEXT NOT NULL,
                used_at INTEGER NOT NULL,
                PRIMARY KEY (from_address, nonce)
            )
            """
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_pending_ledger_status ON pending_ledger(status)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_pending_ledger_confirms_at ON pending_ledger(confirms_at)")
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_pending_ledger_tx_hash ON pending_ledger(tx_hash)")

        # Withdrawal tables
        c.execute("""
            CREATE TABLE IF NOT EXISTS withdrawals (
                withdrawal_id TEXT PRIMARY KEY,
                miner_pk TEXT NOT NULL,
                amount REAL NOT NULL,
                fee REAL NOT NULL,
                destination TEXT NOT NULL,
                signature TEXT NOT NULL,
                status TEXT DEFAULT 'pending',
                created_at INTEGER NOT NULL,
                processed_at INTEGER,
                tx_hash TEXT,
                error_msg TEXT
            )
        """)

        c.execute("""
            CREATE TABLE IF NOT EXISTS withdrawal_limits (
                miner_pk TEXT NOT NULL,
                date TEXT NOT NULL,
                total_withdrawn REAL DEFAULT 0,
                PRIMARY KEY (miner_pk, date)
            )
        """)

        # RIP-301: Fee events tracking (fees recycled to mining pool)
        c.execute("""CREATE TABLE IF NOT EXISTS fee_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL,
            source_id TEXT,
            miner_pk TEXT,
            fee_rtc REAL NOT NULL,
            fee_urtc INTEGER NOT NULL,
            destination TEXT NOT NULL,
            created_at INTEGER NOT NULL
        )""")

        c.execute("""
            CREATE TABLE IF NOT EXISTS miner_keys (
                miner_pk TEXT PRIMARY KEY,
                pubkey_sr25519 TEXT NOT NULL,
                registered_at INTEGER NOT NULL,
                last_withdrawal INTEGER
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS miner_header_keys (
                miner_id TEXT NOT NULL,
                pubkey_hex TEXT NOT NULL,
                PRIMARY KEY (miner_id, pubkey_hex)
            )
        """)

        c.execute("""
            CREATE TABLE IF NOT EXISTS miner_header_keys (
                miner_id TEXT NOT NULL,
                pubkey_hex TEXT NOT NULL,
                PRIMARY KEY (miner_id, pubkey_hex)
            )
        """)

        # Withdrawal nonce tracking (replay protection)
        c.execute("""
            CREATE TABLE IF NOT EXISTS withdrawal_nonces (
                miner_pk TEXT NOT NULL,
                nonce TEXT NOT NULL,
                used_at INTEGER NOT NULL,
                PRIMARY KEY (miner_pk, nonce)
            )
        """)

        # Governance proposal and voting tables
        _ensure_governance_tables(c)

        # Governance tables (RIP-0142)
        c.execute("""
            CREATE TABLE IF NOT EXISTS gov_rotation_proposals(
                epoch_effective INTEGER PRIMARY KEY,
                threshold INTEGER NOT NULL,
                members_json TEXT NOT NULL,
                created_ts BIGINT NOT NULL
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS gov_rotation_approvals(
                epoch_effective INTEGER NOT NULL,
                signer_id INTEGER NOT NULL,
                sig_hex TEXT NOT NULL,
                approved_ts BIGINT NOT NULL,
                UNIQUE(epoch_effective, signer_id)
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS gov_signers(
                signer_id INTEGER PRIMARY KEY,
                pubkey_hex TEXT NOT NULL,
                active INTEGER DEFAULT 1
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS gov_threshold(
                id INTEGER PRIMARY KEY,
                threshold INTEGER NOT NULL
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS gov_rotation(
                epoch_effective INTEGER PRIMARY KEY,
                committed INTEGER DEFAULT 0,
                threshold INTEGER NOT NULL,
                created_ts BIGINT NOT NULL
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS gov_rotation_members(
                epoch_effective INTEGER NOT NULL,
                signer_id INTEGER NOT NULL,
                pubkey_hex TEXT NOT NULL,
                PRIMARY KEY (epoch_effective, signer_id)
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS checkpoints_meta(
                k TEXT PRIMARY KEY,
                v TEXT NOT NULL
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS wallet_review_holds(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                wallet TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'needs_review',
                reason TEXT NOT NULL,
                coach_note TEXT DEFAULT '',
                reviewer_note TEXT DEFAULT '',
                created_at INTEGER NOT NULL,
                reviewed_at INTEGER DEFAULT 0
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_wallet_review_wallet ON wallet_review_holds(wallet, created_at DESC)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_wallet_review_status ON wallet_review_holds(status, created_at DESC)")
        c.execute("""
            CREATE TABLE IF NOT EXISTS blocked_wallets(
                wallet TEXT PRIMARY KEY,
                reason TEXT
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS ip_rate_limit(
                client_ip TEXT NOT NULL,
                miner_id TEXT NOT NULL,
                ts INTEGER NOT NULL,
                PRIMARY KEY (client_ip, miner_id)
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS miner_attest_recent(
                miner TEXT PRIMARY KEY,
                ts_ok INTEGER NOT NULL,
                device_family TEXT,
                device_arch TEXT,
                entropy_score REAL DEFAULT 0.0,
                fingerprint_passed INTEGER DEFAULT 0,
                source_ip TEXT,
                warthog_bonus REAL DEFAULT 1.0,
                signing_pubkey TEXT,
                fingerprint_checks_json TEXT DEFAULT '{}'
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS miner_macs(
                miner TEXT NOT NULL,
                mac_hash TEXT NOT NULL,
                first_ts INTEGER NOT NULL,
                last_ts INTEGER NOT NULL,
                count INTEGER DEFAULT 1,
                PRIMARY KEY (miner, mac_hash)
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS hardware_bindings(
                hardware_id TEXT PRIMARY KEY,
                bound_miner TEXT NOT NULL,
                device_arch TEXT,
                device_model TEXT,
                bound_at INTEGER NOT NULL,
                attestation_count INTEGER DEFAULT 0,
                stable_hw_id TEXT
            )
        """)
        # stable_hw_id is the SERIAL-FREE machine identity (equal to the hardened
        # hardware_id). It lets _check_hardware_binding resolve prior ownership of
        # a machine WITHOUT trusting the client-supplied cpu_serial, which closes
        # the alternate-serial migration-takeover (#71). DDL lives here in init,
        # NEVER inside the BEGIN IMMEDIATE write lock in the attest path (running
        # ALTER there would commit the transaction and reopen the first-bind race
        # #8267 was written to close). Idempotent for already-deployed DBs.
        _hwb_cols = [r[1] for r in c.execute("PRAGMA table_info(hardware_bindings)").fetchall()]  # fetchall-ok: pragma-result
        if "stable_hw_id" not in _hwb_cols:
            try:
                c.execute("ALTER TABLE hardware_bindings ADD COLUMN stable_hw_id TEXT")
            except sqlite3.OperationalError:
                pass  # concurrent worker already added it
        c.execute("CREATE INDEX IF NOT EXISTS idx_hwb_stable ON hardware_bindings(stable_hw_id)")
        c.execute("""
            CREATE TABLE IF NOT EXISTS oui_deny(
                oui TEXT PRIMARY KEY,
                vendor TEXT,
                added_ts INTEGER,
                enforce INTEGER DEFAULT 0
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS headers(
                slot INTEGER PRIMARY KEY,
                header_json TEXT NOT NULL
            )
        """)
        # Every consumer of this table (/headers/ingest_signed, /headers/tip,
        # api_v1 blueprint's /blocks* routes, rustchain_p2p_sync_secure's
        # get_blocks_for_sync) reads/writes miner_id, message_hex, signature_hex,
        # pubkey_hex and ts — none of which the CREATE TABLE above ever defined.
        # On a fresh DB every POST to /headers/ingest_signed raised
        # "sqlite3.OperationalError: table headers has no column named miner_id"
        # (see _migrate_headers_columns docstring / regression test for repro).
        # ADD COLUMN is idempotent-safe here: SQLite allows a nullable column to
        # be added to a non-empty table, and no code path relies on these being
        # NOT NULL at the schema level.
        _migrate_headers_columns(c)
        c.execute("""
            CREATE TABLE IF NOT EXISTS miner_header_keys(
                miner_id TEXT NOT NULL,
                pubkey_hex TEXT NOT NULL,
                PRIMARY KEY (miner_id, pubkey_hex)
            )
        """)
        # Migrate a legacy single-column-PK miner_header_keys to the composite
        # (miner_id, pubkey_hex) key (extracted to _migrate_miner_header_keys_composite
        # for atomicity + testability — see T3.4).
        try:
            _migrate_miner_header_keys_composite(c)
        except Exception as _mhk_err:
            # Fail loud rather than continue on a half-migrated key table: running
            # header verification against a renamed/duplicate/missing table would be
            # worse than not starting. The migration is SAVEPOINT-wrapped, so the
            # original table is already restored intact before this propagates.
            logging.error(f"[migrate] miner_header_keys composite migration FAILED: {_mhk_err!r}")
            raise

        # RIP-PoA header-key bootstrap allowlist (T1.1 fix). Under strict mode the
        # FIRST header key for a NAMED/legacy identity (not pubkey-derived) may only
        # be bootstrapped from a pubkey pre-approved here via the admin-gated
        # /miner/headerkey — closing the trust-on-first-use race where any
        # self-signed attestation could grab a never-keyed identity's first key.
        c.execute("""
            CREATE TABLE IF NOT EXISTS miner_header_bootstrap(
                miner_id TEXT NOT NULL,
                pubkey_hex TEXT NOT NULL,
                PRIMARY KEY (miner_id, pubkey_hex)
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS schema_version(
                version INTEGER PRIMARY KEY,
                applied_at INTEGER NOT NULL
            )
        """)

        # Insert default values
        c.execute("INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES(17, ?)",
                  (int(time.time()),))
        # NOTE: the bootstrap allowlist is intentionally NOT auto-populated from
        # miner_header_keys. An audit found that table heavily polluted (hundreds of
        # thousands of alias-strings mapping to a few hundred real keys), so a blanket
        # grandfather would bless that pollution into the trust anchor. Operators seed
        # the actual producers deliberately — admin POST /miner/headerkey, or the
        # tools/seed_header_bootstrap.py helper — BEFORE enabling
        # RC_HEADER_KEY_STRICT_BOOTSTRAP.
        c.execute("INSERT OR IGNORE INTO gov_threshold(id, threshold) VALUES(1, 3)")
        c.execute("INSERT OR IGNORE INTO checkpoints_meta(k, v) VALUES('chain_id', 'rustchain-mainnet-candidate')")
        # BCOS v2: Blockchain Certified Open Source attestations
        try:
            from bcos_routes import init_bcos_table
            init_bcos_table(c)
        except ImportError:
            pass

        # C3 fix: Attestation history for first_attest tracking
        c.execute("""CREATE TABLE IF NOT EXISTS miner_attest_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            miner TEXT NOT NULL,
            ts_ok INTEGER NOT NULL,
            device_family TEXT,
            device_arch TEXT,
            entropy_score REAL DEFAULT 0.0,
            fingerprint_passed INTEGER DEFAULT 0
        )""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_attest_history_miner ON miner_attest_history(miner)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_attest_history_ts ON miner_attest_history(miner, ts_ok)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_attest_history_ts_only ON miner_attest_history(ts_ok)")

        # Issue #2276: Hardware fingerprint replay defense tables
        if HAVE_REPLAY_DEFENSE:
            # The replay module opens DB_PATH in its own connection. Commit
            # pending DDL first so SQLite does not see a same-process schema lock.
            c.commit()
            init_replay_defense_schema()

        # Warthog dual-mining tables
        if HAVE_WARTHOG:
            init_warthog_tables(c)

        # RIP-0305 Track C: Bridge API + Lock Ledger tables
        if HAVE_BRIDGE:
            init_bridge_schema(c)
            init_lock_ledger_schema(c)

        c.commit()

    # Keep Beacon schema migration logic centralized in beacon_anchor.py so
    # legacy payload hashes are versioned consistently across startup paths.
    init_beacon_table(DB_PATH)

    # SYBIL-GUARD: create + verify probation/escrow tables ONCE at startup.
    # Request and settlement paths never run DDL. An incompatible existing
    # table raises SchemaError here, so the worker fails to boot loudly
    # instead of running with a guard that cannot read its own state.
    sybil_guard.init_schema(DB_PATH)

    # Initialize UTXO tables (Phase 1 — tables created even if dual-write is off)
    if HAVE_UTXO:
        try:
            _utxo_db = UtxoDB(DB_PATH)
            _utxo_db.init_tables()
            print(f"[UTXO] Tables initialized (dual_write={'ON' if UTXO_DUAL_WRITE else 'OFF'})")
        except Exception as e:
            print(f"[UTXO] WARNING: Table init failed: {e}")

# Hardware multipliers
HARDWARE_WEIGHTS = {
    # PowerPC — vintage computing royalty
    "PowerPC": {"G4": 2.5, "G5": 2.0, "G3": 1.8, "power8": 2.0, "POWER8": 2.0, "power9": 1.5, "default": 1.5},
    # Apple Silicon — efficient modern chips (also detected as ARM/aarch64)
    "Apple Silicon": {"M1": 1.2, "M2": 1.2, "M3": 1.1, "M4": 1.05, "default": 1.2},
    # ARM — includes Apple Silicon when detected as ARM/aarch64 by derive_verified_device
    # aarch64 on macOS = Apple Silicon, aarch64 on Linux = NAS/SBC (penalized)
    "ARM": {
        "aarch64": 0.0005,  # Default ARM NAS/SBC penalty
        "armv7": 0.0005,    # Cheap SBC
        # Vintage ARM — LEGENDARY multipliers
        "arm2": 4.0, "arm3": 3.8, "arm6": 3.5, "arm7": 3.0,
        "arm7tdmi": 3.0, "strongarm": 2.8, "sa1100": 2.7, "sa1110": 2.7,
        "xscale": 2.5, "arm9": 2.3, "arm926ej": 2.3,
        "arm11": 2.0, "arm1176": 2.0,
        "cortex_a8": 1.8, "cortex_a9": 1.5,
        "default": 0.0005,
    },
    # x86 — modern and vintage tiers
    "x86": {
        "retro": 1.4, "core2": 1.3, "core2duo": 1.3, "nehalem": 1.2,
        "sandy_bridge": 1.1, "sandybridge": 1.1, "ivy_bridge": 1.1, "ivybridge": 1.1,
        "haswell": 1.05, "broadwell": 1.05,
        # Pentium M family (mirrors ANTIQUITY_MULTIPLIERS — see rip_200_round_robin_1cpu1vote.py).
        # `derive_verified_device` resolves Pentium M brand strings to these arch keys;
        # without them here, enroll_epoch's HARDWARE_WEIGHTS.get(family, {}).get(arch_for_weight)
        # falls back to 'default' (1.0) and the Banias tier never reaches the miner's weight.
        "pentium_m": 1.9, "pentium_m_banias": 1.9, "pentium_m_dothan": 1.8, "pentium_m_yonah": 1.6,
        # Earlier Pentium tiers also covered by `_detect_x86_vintage`.
        "pentium_iii": 2.0, "pentium_ii": 2.2, "pentium_pro": 2.3, "pentium_mmx": 2.4,
        "pentium": 1.5, "pentium4": 1.5, "pentium_d": 1.5, "486": 2.0, "386": 2.5,
        "modern": 0.8, "default": 1.0,
    },
    "x86_64": {"modern": 0.8, "default": 0.8},
    # Windows — same as x86, map by CPU brand
    "Windows": {
        "default": 0.8,
        "Intel64 Family 6 Model 42": 1.1,  # Sandy Bridge
        "Intel64 Family 6 Model 58": 1.1,  # Ivy Bridge
        "Intel64 Family 6 Model 60": 1.05, # Haswell
    },
    # Console hardware — retro gaming
    "console": {"nes_6502": 2.8, "snes_65c816": 2.7, "n64_mips": 2.5,
                "genesis_68000": 2.5, "gameboy_z80": 2.6, "ps1_mips": 2.8,
                "saturn_sh2": 2.6, "gba_arm7": 2.3, "default": 2.5},
    # Standalone vintage micros (Apple II, C64, MSX, Spectrum). Deliberately
    # BELOW the equivalent console tier, which is not a judgement on the
    # hardware: a Pico-bridged console presents at least one measured check
    # (bridge anti_emulation timing), while a standalone micro presents a
    # small HTTP payload that cannot be distinguished from a forgery. Paying
    # both the same rate would make the cheapest-to-forge class the best-paid
    # on the chain. 6502 lands at 2.5, level with 386 and G4, so the bonus is
    # real without topping a table it cannot prove its place in. Defaults sit
    # under the named arches so an invented chip name cannot auto-max.
    "MOS": {"6502": 2.5, "65c816": 2.4, "default": 2.2},
    "Zilog": {"z80": 2.3, "default": 2.1},
}

# === WELCOME BONUS & STREAK REWARDS ===
WELCOME_BONUS_RTC = 0.5          # RTC given on first successful attestation
WELCOME_BONUS_SOURCE = "founder_community"  # Fund that pays welcome bonuses
STREAK_BONUS_PER_DAY = 0.02      # Additional multiplier per consecutive day (caps at 30 days = +0.6x)
STREAK_MAX_DAYS = 30             # Max streak bonus cap
STREAK_GRACE_HOURS = 26          # Hours before streak resets (gives timezone flexibility)

# Console arch strings the Pico bridge is allowed to attest for (RIP-304).
# Deliberately WIDER than the HARDWARE_WEIGHTS["console"] keys: an Apple II
# reports the bare CPU ("6502"), not a console model, and falls to the console
# default tier. Keeping one list means the vouching check and the fingerprint
# relaxation cannot drift apart and quietly cap honest retro hardware.
CONSOLE_ARCHES = {
    "nes_6502", "snes_65c816", "n64_mips", "gba_arm7",
    "genesis_68000", "sms_z80", "saturn_sh2",
    "gameboy_z80", "gameboy_color_z80", "ps1_mips",
    "6502", "65c816", "z80", "sh2",
}

POWERPC_ARCHES = {"g3", "g4", "g5", "power8", "power9", "powerpc", "power macintosh"}


def _is_powerpc_arch_label(label) -> bool:
    """True when an arch string names PowerPC silicon.

    A bare `"powerpc" in label or "ppc" in label` misses the label real Power
    Macs actually report: `platform.machine()` on Mac OS X PowerPC returns
    **"Power Macintosh"**, which contains neither substring. POWERPC_ARCHES has
    always listed it, and so do the vintage-relaxation sets, but the cache
    profile check used the substrings and therefore refused to recognise a
    genuine Power Mac G5 by its own arch tag.
    """
    text = str(label or "").strip().lower()
    if not text:
        return False
    if "powerpc" in text or "ppc" in text:
        return True
    return any(tok in text for tok in POWERPC_ARCHES)
X86_CPU_BRANDS = {"intel", "xeon", "core", "celeron", "pentium", "amd", "ryzen", "epyc", "athlon", "threadripper"}
ARM_CPU_BRANDS = {
    # Modern ARM (NAS/SBC/cloud — 0.0005x)
    "arm", "aarch64", "cortex", "neoverse",
    "apple m1", "apple m2", "apple m3", "apple m4", "apple m",
    "broadcom", "allwinner", "rockchip", "amlogic",
    "qualcomm", "snapdragon", "mediatek", "exynos",
    "graviton", "a64fx", "thunderx", "cavium",
    "kunpeng", "phytium", "ampere",
    # Vintage ARM (LEGENDARY/ANCIENT — high multipliers)
    "strongarm", "sa-110", "sa-1100", "sa-1110",
    "xscale", "arm7tdmi", "arm710", "arm610",
    "arm926", "arm1176",
}


def _fingerprint_checks_map(fingerprint: dict) -> dict:
    """
    Extract the checks dictionary from a hardware fingerprint payload.

    Args:
        fingerprint: Hardware fingerprint dict containing device and check data.

    Returns:
        dict: The 'checks' section of the fingerprint, or empty dict if invalid.
    """
    if not isinstance(fingerprint, dict):
        return {}
    checks = fingerprint.get("checks", {})
    if not isinstance(checks, dict):
        return {}
    checks = dict(checks)
    if "simd_bias" not in checks and "simd_identity" in checks:
        checks["simd_bias"] = checks["simd_identity"]
    if "simd_identity" not in checks and "simd_bias" in checks:
        checks["simd_identity"] = checks["simd_bias"]
    return checks


def _fingerprint_check_data(fingerprint: dict, check_name: str) -> dict:
    """
    Extract specific check data from a hardware fingerprint by check name.

    Args:
        fingerprint: Hardware fingerprint dict containing checks and device info.
        check_name: Name of the specific check to extract (e.g., 'simd_identity').

    Returns:
        dict: The 'data' section of the specified check, or empty dict if not found.
    """
    item = _fingerprint_checks_map(fingerprint).get(check_name, {})
    if isinstance(item, dict):
        data = item.get("data", {})
        return data if isinstance(data, dict) else {}
    return {}


RIP309_ROTATING_FINGERPRINT_CHECKS = (
    "clock_drift",
    "cache_timing",
    "simd_bias",
    "thermal_drift",
    "instruction_jitter",
    "anti_emulation",
)
RIP309_ACTIVE_FINGERPRINT_CHECKS = 4
RIP309_NONCE_FALLBACK = "0" * 64


def derive_measurement_nonce(previous_epoch_block_hash: str) -> str:
    previous_epoch_block_hash = (previous_epoch_block_hash or RIP309_NONCE_FALLBACK).strip().lower()
    seed = f"rip-309:{previous_epoch_block_hash}".encode()
    return hashlib.sha256(seed).hexdigest()


def select_active_fingerprint_checks(previous_epoch_block_hash: str, active_count: int = RIP309_ACTIVE_FINGERPRINT_CHECKS) -> tuple:
    # T3.6: when the previous block hash is UNAVAILABLE (genesis/early epochs, or a
    # read error → the all-zeros fallback), the rotation seed is fully predictable, so
    # an attacker would know exactly which 4-of-6 subset is active and could prepare to
    # pass only those, leaving the other two checks effectively optional. Fail CLOSED —
    # activate ALL checks — matching the sibling paths that already do so when no prev
    # hash is available: the reward path
    # (rip_309_measurement_rotation.get_reward_active_fingerprint_checks) and
    # finalize_epoch's inline selection both activate all six on an empty hash.
    normalized = (previous_epoch_block_hash or "").strip().lower()
    if not normalized or normalized == RIP309_NONCE_FALLBACK:
        return tuple(RIP309_ROTATING_FINGERPRINT_CHECKS)
    nonce = derive_measurement_nonce(previous_epoch_block_hash)
    ranked = sorted(
        RIP309_ROTATING_FINGERPRINT_CHECKS,
        key=lambda name: hashlib.sha256(f"{nonce}:{name}".encode()).hexdigest(),
    )
    return tuple(ranked[:active_count])


# === RIP-309b: capability-limited hardware classes ===
# Some hardware structurally cannot run a rotating check. An Apple II has no
# TSC and no SIMD unit; a 386 predates RDTSC. Scoring "cannot measure" as
# "failed" zeroes the honest vintage fleet, which is the hardware this chain
# exists to reward. These classes get a third verdict, `unmeasured`, which is
# excluded from the scoring DENOMINATOR rather than counted either way.
MICRO_LIMITED_ARCHES = {
    "6502", "65c816", "z80", "sh2",
    "i386", "386", "80386",
    "i486", "486", "80486",
    "8086", "8088", "286", "80286", "i286",
    # "retro" is the server-derived class for pre-Pentium-II x86 that is not
    # resolved to a specific tier — a Cobalt Qube 3 (K6-2) lands here. Those
    # machines run cut-down clients that emit only the checks their silicon and
    # OS can actually perform: the live Qube sends clock_drift and
    # anti_emulation and nothing else. Scored strictly that was 2 of 6, so the
    # ratio was 0.333 and a 1.4x machine earned 0.467 — below a modern miner,
    # for the crime of being unable to run four checks it has no hardware for.
    "retro",
}

CONSOLE_BRIDGE_ARCHES = {
    "nes_6502", "snes_65c816", "n64_mips", "gba_arm7",
    "genesis_68000", "sms_z80", "saturn_sh2",
    "gameboy_z80", "gameboy_color_z80", "ps1_mips",
}

# Canonical (family, arch) for a standalone micro claim, so a bare "6502"
# lands on the MOS family rather than being swept into x86 defaults and then
# caught by the reverse-x86 ARM heuristic.
MICRO_ARCH_CANONICAL = {
    "6502": ("MOS", "6502"),
    "65c816": ("MOS", "65c816"),
    "z80": ("Zilog", "z80"),
    "i386": ("x86", "386"), "386": ("x86", "386"), "80386": ("x86", "386"),
    "i486": ("x86", "486"), "486": ("x86", "486"), "80486": ("x86", "486"),
    "8086": ("x86", "retro"), "8088": ("x86", "retro"),
    "286": ("x86", "retro"), "80286": ("x86", "retro"), "i286": ("x86", "retro"),
}

# Device-native measurements the flat vintage C miners send at top level
# (miners/apple2, miners/i386). These are not rotating checks.
FLAT_MICRO_EVIDENCE_FIELDS = (
    "cycle_count", "clock_ticks", "ram_kb", "aux_ram",
    "cpu_flags", "has_cpuid", "cpuid_max_leaf", "hw_fingerprint",
)

MODERN_MACHINE_TOKENS = {
    "x86_64", "amd64", "i686", "i586",
    "aarch64", "arm64", "arm64e", "armv7l", "armv8l",
    "ppc64le", "ppc64", "riscv64", "mips64", "s390x",
}
MODERN_CPU_BRAND_TOKENS = (
    "ryzen", "epyc", "threadripper", "xeon", "core(tm)",
    "core i3", "core i5", "core i7", "core i9",
    "apple m1", "apple m2", "apple m3", "apple m4",
    "snapdragon", "graviton", "neoverse",
)


def _micro_accepted_for_rotation(device_arch, fingerprint, claimed_device=None) -> bool:
    """True when a capability-limited class earned its neutral scoring.

    This is the ONLY gate that lets an all-unmeasured payload score above
    zero, so it is deliberately narrow: the class must come from the
    SERVER-derived arch, nothing in the payload may contradict the claim, and
    the device must supply at least two native measurements. A payload that
    proves nothing scores nothing.
    """
    arch = str(device_arch or "").lower()
    if arch not in MICRO_LIMITED_ARCHES and arch not in CONSOLE_BRIDGE_ARCHES:
        bt = fingerprint.get("bridge_type") if isinstance(fingerprint, dict) else None
        if bt != "pico_serial":
            return False
    if _capability_contradiction(claimed_device, fingerprint):
        return False
    return _micro_native_evidence_count(fingerprint) >= 2


def _capability_contradiction(claimed_device, fingerprint):
    """Return a reason string if a capability-limited claim is contradicted.

    A device claiming to be a 6502/386/486/console bridge while presenting
    evidence of a modern platform must not receive the neutral `unmeasured`
    treatment. Deliberately conservative: 'GenuineIntel' on a claimed 486 is
    NOT a contradiction (late 486s have CPUID), but SSE/AVX evidence is.
    """
    device = claimed_device if isinstance(claimed_device, dict) else {}
    fp = fingerprint if isinstance(fingerprint, dict) else {}

    machine = str(device.get("machine") or "").lower()
    if machine in MODERN_MACHINE_TOKENS:
        return f"modern_machine_field:{machine}"

    platform_system = str(device.get("platform_system") or "").lower()
    if platform_system in ("windows", "darwin"):
        return f"modern_platform:{platform_system}"

    cpu_brand = _cpu_brand_string(device)
    for token in MODERN_CPU_BRAND_TOKENS:
        if token in cpu_brand:
            return f"modern_cpu_brand:{token}"

    simd_data = _fingerprint_check_data(fp, "simd_identity")
    x86_features = simd_data.get("x86_features")
    if (isinstance(x86_features, list) and x86_features) or \
            simd_data.get("has_sse") or simd_data.get("has_avx"):
        return "x86_simd_evidence"
    if simd_data.get("altivec") or simd_data.get("vsx") or simd_data.get("has_altivec"):
        return "powerpc_simd_evidence"

    return None


def _structurally_unmeasurable_checks(device_arch, fingerprint=None) -> frozenset:
    """Rotating checks a device class structurally cannot perform.

    Keyed by the SERVER-derived arch, never a raw client claim. A micro
    attested through a Pico bridge gets the console profile, because the
    bridge does measure anti_emulation. A standalone micro gets all six, and
    its attestation rests on device-native evidence instead.
    """
    arch = str(device_arch or "").lower()
    bridge_type = ""
    if isinstance(fingerprint, dict):
        bt = fingerprint.get("bridge_type")
        bridge_type = bt if isinstance(bt, str) else ""
    if arch in CONSOLE_BRIDGE_ARCHES or bridge_type == "pico_serial":
        return frozenset(RIP309_ROTATING_FINGERPRINT_CHECKS) - {"anti_emulation"}
    if arch in MICRO_LIMITED_ARCHES:
        return frozenset(RIP309_ROTATING_FINGERPRINT_CHECKS)
    return frozenset()


def _micro_native_evidence_count(fingerprint) -> int:
    """Count device-native measurement fields on a flat micro payload."""
    if not isinstance(fingerprint, dict):
        return 0
    # Only real measurements count. A 0, False, negative or NaN value is not
    # evidence of anything, and a payload of two zeros used to pass as
    # micro_native_evidence:2. Booleans (has_cpuid, aux_ram) are capability
    # flags the client asserts, not measurements, so they never count; the
    # honest Apple II (cycle_count, ram_kb) and 386 (ram_kb, clock_ticks,
    # hw_fingerprint) still reach two without them.
    count = 0
    for f in FLAT_MICRO_EVIDENCE_FIELDS:
        value = fingerprint.get(f)
        if f == "hw_fingerprint":
            if isinstance(value, str) and value.strip():
                count += 1
        elif _positive_finite_number(value):
            count += 1
    return count


def _fingerprint_check_passed(check_entry) -> bool:
    if isinstance(check_entry, bool):
        return check_entry
    if isinstance(check_entry, dict):
        # SECURITY (anti-VM): require an EXPLICIT boolean True. The old
        # bool(check_entry.get("passed", True)) let an empty {} default to pass and a
        # truthy string ("false") pass -- so a VM could forge a perfect score by
        # submitting {name: {} for name in active_checks}. A missing / non-True
        # "passed" now fails. (Legit clients always send an explicit bool.)
        return check_entry.get("passed") is True
    return False


def get_previous_epoch_block_hash(conn, epoch: int) -> str:
    if epoch <= 0:
        return RIP309_NONCE_FALLBACK

    prev_epoch_end_height = (epoch * EPOCH_SLOTS) - 1
    try:
        row = conn.execute(
            "SELECT block_hash FROM blocks WHERE height <= ? ORDER BY height DESC LIMIT 1",
            (prev_epoch_end_height,),
        ).fetchone()
    except sqlite3.Error:
        row = None
    if row and row[0]:
        return str(row[0])
    return RIP309_NONCE_FALLBACK


def ensure_epoch_fingerprint_rotation_table(conn):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS epoch_fingerprint_rotation (
            epoch INTEGER PRIMARY KEY,
            previous_epoch_block_hash TEXT NOT NULL,
            measurement_nonce TEXT NOT NULL,
            active_checks_json TEXT NOT NULL,
            inactive_checks_json TEXT NOT NULL,
            created_at INTEGER NOT NULL
        )
        """
    )


def get_epoch_fingerprint_rotation(conn, epoch: int) -> dict:
    ensure_epoch_fingerprint_rotation_table(conn)
    previous_epoch_block_hash = get_previous_epoch_block_hash(conn, epoch)
    active_checks = list(select_active_fingerprint_checks(previous_epoch_block_hash))
    inactive_checks = [
        name for name in RIP309_ROTATING_FINGERPRINT_CHECKS
        if name not in active_checks
    ]
    measurement_nonce = derive_measurement_nonce(previous_epoch_block_hash)
    conn.execute(
        """
        INSERT OR REPLACE INTO epoch_fingerprint_rotation (
            epoch, previous_epoch_block_hash, measurement_nonce,
            active_checks_json, inactive_checks_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            epoch,
            previous_epoch_block_hash,
            measurement_nonce,
            json.dumps(active_checks, sort_keys=True),
            json.dumps(inactive_checks, sort_keys=True),
            int(time.time()),
        )
    )
    return {
        "epoch": epoch,
        "previous_epoch_block_hash": previous_epoch_block_hash,
        "measurement_nonce": measurement_nonce,
        "active_checks": active_checks,
        "inactive_checks": inactive_checks,
    }


def evaluate_rotating_fingerprint_checks(
    conn,
    epoch: int,
    fingerprint: dict,
    device_arch: str = None,
    micro_accepted: bool = False,
) -> dict:
    """Score the epoch's rotating checks, with a third `unmeasured` verdict.

    RIP-309b. A check a device class structurally cannot perform is neither a
    pass nor a failure: it is dropped from the DENOMINATOR. Without this, an
    honest 486 reporting a truthful `clock_drift: false` (no TSC on that
    silicon) scores zero, while a client that hardcodes `"passed": true`
    scores 1.0 — the control fires only on honest miners.

    `device_arch` must be the SERVER-derived arch. Passing a raw client claim
    would let a miner self-select which checks it is excused from.

    Empty denominator FAILS CLOSED. If nothing was measured, the score is 0.0
    unless this is an unvetoed capability-limited class whose attestation was
    already accepted on device-native evidence (`micro_accepted`). "Proved
    nothing" is not "passed everything"; the earlier form of this code
    returned 1.0 and handed a perfect score to a payload with no evidence.
    """
    rotation = get_epoch_fingerprint_rotation(conn, epoch)
    checks = _fingerprint_checks_map(fingerprint)
    unmeasurable = _structurally_unmeasurable_checks(device_arch, fingerprint)

    active_results = {}
    for name in rotation["active_checks"]:
        entry = checks.get(name)
        if entry is None and name in unmeasurable:
            active_results[name] = None          # structurally unmeasured
        else:
            active_results[name] = _fingerprint_check_passed(entry)

    passed_active = [n for n, v in active_results.items() if v is True]
    failed_active = [n for n, v in active_results.items() if v is False]
    unmeasured_active = [n for n, v in active_results.items() if v is None]
    measured_total = len(passed_active) + len(failed_active)

    if measured_total:
        active_ratio = len(passed_active) / measured_total
    elif micro_accepted and unmeasured_active:
        # Capability-limited class, validated on device-native evidence.
        active_ratio = 1.0
    else:
        active_ratio = 0.0

    return {
        **rotation,
        "active_results": active_results,
        "passed_active_checks": passed_active,
        "failed_active_checks": failed_active,
        "unmeasured_active_checks": unmeasured_active,
        "active_pass_count": len(passed_active),
        "active_total": measured_total,
        "measured_total": measured_total,
        "active_ratio": active_ratio,
    }


def resolve_enroll_fingerprint(conn, miner_pk: str, data: dict) -> dict:
    """Pick the fingerprint to feed the per-epoch rotating check at enrollment.

    Prefer the fingerprint in the enroll body; otherwise fall back to the one
    the miner already submitted at attestation
    (miner_attest_recent.fingerprint_checks_json, stored as the bare checks
    map -> rewrapped here as {"checks": ...}). Without this fallback, miners
    that send the fingerprint only at attestation (the deployed clawrtc /
    rustchain_linux miners) enroll at active_ratio=0 and collapse to zero
    weight despite passing attestation seconds earlier. Robust to a missing
    row, a missing column, and malformed JSON. This is the node-side half of
    the fix; PR #7489 is the miner-side half.

    An empty dict in the body ({"fingerprint": {}}) is treated the same as an
    omitted field: a caller that sends {} carries no usable check data, so we
    fall through to the stored attestation fingerprint rather than letting the
    rotating check collapse to active_ratio=0 on empty input.
    """
    body_fp = data.get("fingerprint")
    if isinstance(body_fp, dict) and body_fp:
        return body_fp
    try:
        row = conn.execute(
            "SELECT fingerprint_checks_json FROM miner_attest_recent WHERE miner = ?",
            (miner_pk,),
        ).fetchone()
        if row and row[0]:
            checks = json.loads(row[0])
            if isinstance(checks, dict):
                return {"checks": checks}
    except (sqlite3.Error, json.JSONDecodeError, TypeError, ValueError):
        pass
    return {}


def resolve_enroll_weight_device(conn, miner_pk: str, data: dict) -> tuple:
    """Pick the (family, arch) used for the HARDWARE_WEIGHTS reward multiplier.

    SECURITY: the reward weight MUST be bound to the hardware the miner
    actually attested and fingerprinted, not to whatever ``device`` the
    enrollment request body claims. The enrollment signature covers only
    ``miner_pubkey|miner_id|epoch`` (see enroll_epoch), so ``device`` is
    unsigned and fully attacker-controlled. Trusting it lets a miner that
    attested on ordinary x86 (``x86``/``modern`` -> 0.8x) enroll claiming e.g.
    ARM ``arm2`` (4.0x) — or ``console``/vintage tiers — and collect a ~5x
    inflated share of the fixed per-epoch reward pot, draining honest miners.

    Prefer the verified device stored at attestation
    (``miner_attest_recent.device_family`` / ``device_arch``, written from
    ``derive_verified_device`` against the submitted fingerprint). Fall back to
    the request body only when no stored verified device exists (legacy /
    pre-migration rows), mirroring the resolve_enroll_fingerprint fallback so
    deployed miners are not regressed. Robust to a missing row/column.

    SECURITY (#16271): ``miner_attest_recent`` carries the GENERAL classifier
    identity (requirement 4 of the vintage anti-spoof bounty), not a reward-
    vouched tier — the #8022 corroboration clamp in _derive_enroll_weight_device
    only runs inside the attestation handler's auto-enroll. An x86-vintage tier
    read back here therefore has no corroborated evidence in THIS call and must
    fall to the neutral x86 rate. No honest miner loses a tier it already earns:
    an attestation that passes validation auto-enrolls the current epoch first
    (INSERT OR IGNORE, first enrollment wins) with the corroborated reward tier,
    so this endpoint only ever decides epochs where the miner has not attested
    since its last stored identity. The unsigned request-body fallback is clamped
    for the same reason: a bare ``x86``/``486`` claim with no evidence at all.
    """
    try:
        row = conn.execute(
            "SELECT device_family, device_arch FROM miner_attest_recent WHERE miner = ?",
            (miner_pk,),
        ).fetchone()
        if row and row[0]:
            fam, arc = str(row[0]), str(row[1] or "default")
            if _enroll_x86_vintage_is_uncorroborated(fam, arc):
                return "x86", "default"
            return fam, arc
    except sqlite3.Error:
        pass
    device = data.get("device")
    if not isinstance(device, dict):
        device = {}
    fam = str(device.get("family", "x86"))
    arc = str(device.get("arch", "default"))
    if _enroll_x86_vintage_is_uncorroborated(fam, arc):
        return "x86", "default"
    return fam, arc


def _enroll_x86_vintage_is_uncorroborated(family: str, arch: str) -> bool:
    """True when an x86-vintage reward tier reaches /epoch/enroll uncorroborated.

    Single test shared by both resolve_enroll_weight_device branches (stored
    verified device and unsigned body fallback) so neither can drift apart from
    the _derive_enroll_weight_device gate that guards the attestation path.
    """
    return (
        str(family or "").strip().lower() in ("x86", "x86_64")
        and str(arch or "").strip().lower() in _X86_VINTAGE_REWARD_ARCHES
    )


def _claimed_family_and_arch(device: dict) -> tuple:
    """
    Extract the claimed device family and architecture from a device dict.
    
    Args:
        device: Device information dict with family/arch fields.
    
    Returns:
        tuple: (family, arch) strings. Defaults to ('x86', 'default') if not provided.
    """
    family = str(device.get("device_family") or device.get("family") or "x86")
    arch = str(device.get("device_arch") or device.get("arch") or "default")
    return family, arch


def _cpu_brand_string(device: dict) -> str:
    """
    Build a lowercase CPU brand string from available device fields.
    
    Args:
        device: Device information dict with cpu/model/brand fields.
    
    Returns:
        str: Concatenated brand string in lowercase, or empty string if no fields.
    """
    return " ".join(
        str(device.get(key) or "").strip()
        for key in ("cpu", "device_model", "model", "brand")
        if str(device.get(key) or "").strip()
    ).lower()


def _has_any_token(text: str, tokens: set) -> bool:
    return any(token in text for token in tokens)


def _claims_powerpc(device: dict) -> bool:
    family, arch = _claimed_family_and_arch(device)
    family_lower = family.lower()
    arch_lower = arch.lower()
    return "powerpc" in family_lower or "ppc" in family_lower or arch_lower in POWERPC_ARCHES


def _powerpc_cpu_brand_matches(device: dict) -> bool:
    cpu_brand = _cpu_brand_string(device)
    if not cpu_brand:
        return False
    if _has_any_token(cpu_brand, X86_CPU_BRANDS | ARM_CPU_BRANDS):
        return False
    return any(token in cpu_brand for token in ("powerpc", "ppc", "ibm power", "g3", "g4", "g5", "7447", "7450", "7455", "7448", "970", "power8", "power9"))


def _has_powerpc_simd_evidence(fingerprint: dict) -> bool:
    simd_data = _fingerprint_check_data(fingerprint, "simd_identity")
    x86_features = simd_data.get("x86_features", [])
    if not isinstance(x86_features, list):
        x86_features = []
    has_x86 = bool(x86_features) or bool(simd_data.get("has_sse")) or bool(simd_data.get("has_avx"))
    has_ppc = bool(
        simd_data.get("altivec")
        or simd_data.get("vsx")
        or simd_data.get("vec_perm")
        or simd_data.get("has_altivec")
    )
    return has_ppc and not has_x86


def _cache_measurement_is_degenerate(cache_data: dict) -> bool:
    """True when the cache timings are physically impossible, i.e. noise.

    L2 cannot be faster than L1 on real silicon. When the reported ratio says
    it is, the client did not measure a cache hierarchy, it measured its own
    interpreter. The deployed Mac client walks a Python bytearray at fixed
    x86-shaped sizes (8K/128K/4M); on a 2005 PowerPC 970 those accesses are
    interpreter-bound, and the live Power Mac G5 reports l2_l1=0.801.

    Distinct from "no cache evidence at all", which stays a failure. Here the
    client tried and the result is uninformative.
    """
    if not isinstance(cache_data, dict):
        return False
    try:
        l2_l1 = float(cache_data.get("l2_l1_ratio", 0.0) or 0.0)
    except (TypeError, ValueError):
        return False
    return 0.0 < l2_l1 < 1.0


def _has_powerpc_cache_profile(fingerprint: dict) -> bool:
    """Verify cache fingerprint is consistent with a PowerPC machine.

    Looks for an explicit PowerPC arch tag in EITHER `cache_timing.data.arch`
    (legacy fingerprint format) OR `simd_identity.data.arch` (v3 format —
    POWER8 reports `arch="ppc64le"` there, not in cache_timing). Falls back
    to a ratio-based heuristic for fingerprints that don't expose arch at all.

    POWER8 specifically reports very flat L1/L2/L3 timings (~445ns each — huge
    unified caches + PSE prefetch dominate latency) so the ratio thresholds
    designed for x86/ARM hierarchies reject genuine POWER8 silicon. The arch
    tag is a stronger signal than ratio in this case; if a miner claims and
    proves PowerPC (PowerPC SIMD evidence already passed upstream — see
    `_has_powerpc_simd_evidence`), trust the explicit arch label.
    """
    cache_data = _fingerprint_check_data(fingerprint, "cache_timing")
    arch_hint = str(cache_data.get("arch") or cache_data.get("architecture") or "").lower()
    if _is_powerpc_arch_label(arch_hint):
        return True

    # v3 fingerprint_checks.py places the arch label in simd_identity, not
    # cache_timing. Accept either source.
    simd_data = _fingerprint_check_data(fingerprint, "simd_identity")
    simd_arch = str(simd_data.get("arch") or simd_data.get("architecture") or "").lower()
    if _is_powerpc_arch_label(simd_arch):
        return True

    # Parse without trusting the client: a non-numeric value used to raise
    # out of float(), and Infinity satisfied every >= threshold. Anything that
    # is not a finite positive number is treated as no ratio at all.
    def _ratio(key):
        value = cache_data.get(key)
        return float(value) if _positive_finite_number(value) else None

    l2_l1_ratio = _ratio("l2_l1_ratio")
    hierarchy_ratio = _ratio("hierarchy_ratio")
    raw_l3_l2 = cache_data.get("l3_l2_ratio")
    l3_l2_ratio = _ratio("l3_l2_ratio")
    # Absent / null / 0 means "no L3" (the G5 case below). Negative,
    # non-finite or non-numeric is a malformed report, not a missing level.
    l3_absent = raw_l3_l2 in (None, "") or (
        l3_l2_ratio is None
        and _attest_metric_float(raw_l3_l2, default=None) == 0.0
    )
    if hierarchy_ratio is not None and hierarchy_ratio >= 1.2:
        return True
    if l2_l1_ratio is not None and l2_l1_ratio >= 1.05:
        # A PowerPC 970/970FX (Power Mac G5) has L1 and L2 and NO L3 AT ALL, so
        # l3_l2_ratio is absent or zero on genuine silicon. Requiring it
        # rejected every real G5 with "lacks PowerPC cache profile" — the
        # machine was failing for not having a cache level it was never built
        # with. An absent L3 is a fact about the hardware, not a missing
        # measurement, so it is not treated as a failure.
        #
        # Safe because this function only ever runs AFTER
        # _has_powerpc_simd_evidence has already passed: AltiVec/VSX is the
        # strong proof of PowerPC and the cache profile is corroboration. A
        # forger must already have produced convincing PowerPC SIMD evidence
        # to reach here, and a two-level hierarchy alone was never the barrier.
        if l3_absent or (l3_l2_ratio is not None and l3_l2_ratio >= 1.05):
            return True
    return False


def _detect_arm_evidence(device: dict, fingerprint: dict) -> bool:
    """Server-side ARM detection from all available evidence.

    ARM devices (NAS boxes, SBCs, phones) must not masquerade as x86.
    Checks: machine field, CPU brand, SIMD evidence, Unknown CPU fallback.
    """
    machine = str(device.get("machine") or "").lower()
    cpu_brand = _cpu_brand_string(device)
    simd_data = _fingerprint_check_data(fingerprint, "simd_identity")

    # Check 1: platform.machine() says ARM
    if machine in ("aarch64", "arm64", "armv7l", "armv6l", "armhf", "arm"):
        return True

    # Check 2: CPU brand contains ARM-specific identifiers
    arm_brands_extended = ARM_CPU_BRANDS | {
        "broadcom", "allwinner", "rockchip", "amlogic",
        "qualcomm", "snapdragon", "mediatek", "exynos",
        "apple m", "apple m4", "graviton", "a64fx", "thunderx", "cavium",
        "kunpeng", "phytium", "ampere", "neoverse",
    }
    if _has_any_token(cpu_brand, arm_brands_extended):
        return True

    # Check 3: NEON SIMD = ARM
    if bool(simd_data.get("has_neon")):
        return True

    # Check 4: Reverse x86 check — if machine is missing and CPU brand doesn't
    # match any known x86/PPC/SPARC/MIPS pattern, it's probably ARM lying about being x86.
    # Real x86 hardware ALWAYS reports CPU brand via lscpu/cpuinfo/wmic.
    family, _ = _claimed_family_and_arch(device)
    if not machine and family.lower() in ("x86", "x86_64"):
        is_known_x86 = _has_any_token(cpu_brand, X86_CPU_BRANDS)
        ppc_markers = {"powerpc", "ppc", "ibm power", "g3", "g4", "g5", "970", "7450", "power8"}
        sparc_markers = {"sparc", "ultrasparc", "sun4", "fujitsu sparc"}
        mips_markers = {"mips", "r2000", "r3000", "r4000", "r4400", "r5000", "r8000", "r10000", "r12000", "r14000", "r16000", "vr4300", "loongson", "ingenic", "emotion engine", "allegrex"}
        riscv_markers = {"riscv", "risc-v", "sifive", "thead", "starfive", "kendryte", "xuantie"}
        exotic_markers = {"sh-", "sh1", "sh2", "sh4", "superh", "renesas",  # Hitachi SH
                         "68000", "68020", "68030", "68040", "mc68", "m68k",  # Motorola 68K
                         "cell", "spursengine",                                # Cell BE
                         "itanium", "ia-64", "ia64",                          # Itanium
                         "vax", "transputer", "i860", "i960", "clipper",      # Ultra-rare
                         "ns32", "88000", "mc88", "am29", "romp",             # Dead RISC
                         "s/390", "z/arch"}                                    # IBM mainframe
        is_known_ppc = _has_any_token(cpu_brand, ppc_markers)
        is_known_sparc = _has_any_token(cpu_brand, sparc_markers)
        is_known_mips = _has_any_token(cpu_brand, mips_markers)
        is_known_riscv = _has_any_token(cpu_brand, riscv_markers)
        is_known_exotic = _has_any_token(cpu_brand, exotic_markers)
        if not is_known_x86 and not is_known_ppc and not is_known_sparc and not is_known_mips and not is_known_riscv and not is_known_exotic:
            # CPU is unknown/empty/unrecognized AND claimed x86 = suspicious
            print(f"[ARM_DETECT] REVERSE: cpu='{cpu_brand}' not x86/PPC/SPARC/MIPS, claimed_family={family} -> aarch64")
            return True

    return False


def _detect_exotic_arch(device: dict) -> Optional[dict]:
    """Detect exotic/vintage architectures from machine field and CPU brand.
    Returns {"device_family": ..., "device_arch": ...} or None if not exotic.
    Covers: SPARC, MIPS, RISC-V, Hitachi SH, Motorola 68K, Cell BE,
    Itanium, VAX, Transputer, and other rare/dead architectures.
    """
    machine = str(device.get("machine") or "").lower()
    cpu_brand = _cpu_brand_string(device)
    family, arch = _claimed_family_and_arch(device)
    family_lower = family.lower()
    arch_lower = arch.lower()

    # SPARC detection
    sparc_machines = ("sparc", "sparc64", "sun4u", "sun4v")
    sparc_brands = {"sparc", "ultrasparc", "sun4", "fujitsu sparc"}
    if machine in sparc_machines or _has_any_token(cpu_brand, sparc_brands) or family_lower == "sparc":
        detected_arch = arch if arch_lower.startswith("sparc") or arch_lower.startswith("ultra") else "sparc"
        return {"device_family": "SPARC", "device_arch": detected_arch}

    # MIPS detection (includes PS1 R3000A, PS2 Emotion Engine, PSP Allegrex, N64, SGI)
    mips_machines = ("mips", "mips64", "mipsel", "mips64el")
    mips_brands = {"mips", "r2000", "r3000", "r4000", "r4400", "r5000", "r8000", "r10000",
                   "r12000", "r14000", "r16000", "vr4300", "loongson", "ingenic",
                   "emotion engine", "allegrex", "r5900"}
    if machine in mips_machines or _has_any_token(cpu_brand, mips_brands) or family_lower == "mips":
        detected_arch = arch if arch_lower.startswith(("mips", "r", "ps", "emotion", "allegrex")) else "mips"
        return {"device_family": "MIPS", "device_arch": detected_arch}

    # RISC-V detection
    riscv_machines = ("riscv64", "riscv32", "riscv")
    riscv_brands = {"riscv", "risc-v", "sifive", "thead", "starfive", "kendryte", "allwinner d1", "xuantie"}
    if machine in riscv_machines or _has_any_token(cpu_brand, riscv_brands) or family_lower in ("risc-v", "riscv"):
        detected_arch = arch if arch_lower.startswith("riscv") else "riscv"
        return {"device_family": "RISC-V", "device_arch": detected_arch}

    # Hitachi/Renesas SuperH detection (SH-1 through SH-4, Dreamcast, Saturn)
    sh_brands = {"sh-1", "sh-2", "sh-4", "sh4", "sh2", "sh1", "sh4a", "superh", "renesas sh"}
    if _has_any_token(cpu_brand, sh_brands) or arch_lower.startswith("sh") and arch_lower in ("sh1", "sh2", "sh4", "sh4a"):
        detected_arch = arch_lower if arch_lower in ("sh1", "sh2", "sh4", "sh4a") else "sh4"
        return {"device_family": "SuperH", "device_arch": detected_arch}

    # Motorola 68K detection (Amiga, Atari ST, classic Mac, Sun-3)
    m68k_machines = ("m68k",)
    m68k_brands = {"68000", "68010", "68020", "68030", "68040", "68060", "mc68", "m68k", "motorola 68"}
    if machine in m68k_machines or _has_any_token(cpu_brand, m68k_brands) or family_lower in ("m68k", "68k", "motorola"):
        detected_arch = arch if arch_lower.startswith("68") or arch_lower.startswith("mc68") else "68000"
        return {"device_family": "M68K", "device_arch": detected_arch}

    # Cell Broadband Engine (PS3) — PowerPC PPE + 7 SPE
    cell_brands = {"cell broadband", "cell be", "cell b.e", "ps3", "spursengine"}
    if _has_any_token(cpu_brand, cell_brands) or arch_lower in ("cell_be", "ps3_cell", "cell"):
        return {"device_family": "Cell", "device_arch": arch_lower if arch_lower.startswith("cell") or arch_lower.startswith("ps3") else "cell_be"}

    # Itanium / IA-64
    ia64_machines = ("ia64",)
    ia64_brands = {"itanium", "ia-64", "ia64", "montecito", "poulson", "tukwila"}
    if machine in ia64_machines or _has_any_token(cpu_brand, ia64_brands) or family_lower in ("ia64", "itanium"):
        return {"device_family": "IA-64", "device_arch": arch_lower if "itanium" in arch_lower or "ia64" in arch_lower else "itanium"}

    # IBM S/390 / z/Architecture (mainframes)
    s390_machines = ("s390", "s390x")
    s390_brands = {"s/390", "z/architecture", "z900", "z990", "z9", "z10", "z13", "z14", "z15"}
    if machine in s390_machines or _has_any_token(cpu_brand, s390_brands) or family_lower in ("s390", "s390x", "zarchitecture"):
        return {"device_family": "S390", "device_arch": arch_lower if arch_lower.startswith(("s390", "z")) else "s390"}

    # Ultra-rare / dead architectures — trust claimed family if it matches
    rare_families = {
        "vax": "VAX", "transputer": "Transputer", "i860": "i860", "i960": "i960",
        "clipper": "Clipper", "ns32k": "NS32K", "88k": "M88K", "mc88100": "M88K",
        "am29k": "Am29K", "romp": "ROMP",
    }
    if family_lower in rare_families:
        return {"device_family": rare_families[family_lower], "device_arch": arch}
    if arch_lower in rare_families:
        return {"device_family": rare_families[arch_lower], "device_arch": arch}

    return None


def _detect_x86_vintage(cpu_brand: str, machine: str, simd_data: dict):
    """Identify vintage x86 (Pentium M and earlier) from CPU brand string.

    The Linux/Windows miner sets device['arch']='modern' as a hardcoded x86
    default (see miners/linux/rustchain_linux_miner.py:_get_hw_info), so without
    this lookup vintage Pentium M (2003) lands in the 'modern' bucket (0.8x)
    instead of its proper antiquity tier. The CPU brand string in the device
    payload is also load-bearing for hardware-id binding, so a spoofer can't
    lie about it without burning their other identity claims.

    Pentium M is split by clock speed: Banias (130nm, max 1.7GHz, 1MB L2)
    vs Dothan (90nm, up to 2.26GHz, 2MB L2). Yonah (2006, first dual-core
    Core Duo) reports as 64-bit-capable.

    Verified against IBM ThinkPad T40 (2373-7CU) Pentium M Banias 1.5GHz
    on 2026-05-27: all 7 hardware fingerprint checks PASS, anti-emulation
    0 indicators, SSE+SSE2 only (no SSE3), i686.

    Returns dict with device_family/device_arch on match, else None.
    """
    if not cpu_brand:
        return None

    cpu_lower = cpu_brand.lower()
    machine_lower = (machine or "").lower()

    # Pentium M family — \b boundary + (?!\d) avoids false-matching "Pentium M4".
    if re.search(r"\bpentium(?:\(r\))?\s+m\b(?!\d)", cpu_lower):
        # Parse clock speed from brand string ("1500MHz" or "1.5GHz" form).
        speed_mhz = None
        mhz = re.search(r"(\d+)\s*mhz", cpu_lower)
        if mhz:
            speed_mhz = int(mhz.group(1))
        else:
            ghz = re.search(r"(\d+(?:\.\d+)?)\s*ghz", cpu_lower)
            if ghz:
                speed_mhz = int(float(ghz.group(1)) * 1000)

        if machine_lower in ("i686", "i386", "x86", ""):
            # 32-bit-only Pentium M = Banias or Dothan. Banias max clock was 1.7GHz.
            pm_arch = "pentium_m_banias" if (speed_mhz and speed_mhz <= 1700) else "pentium_m_dothan"
        else:
            # 64-bit-capable Pentium M brand = Yonah (first Core/Core Duo).
            pm_arch = "pentium_m_yonah"

        print(f"[X86_VINTAGE] Pentium M: brand={cpu_brand[:50]!r} "
              f"machine={machine_lower} speed={speed_mhz}MHz -> x86/{pm_arch}")
        return {"device_family": "x86", "device_arch": pm_arch}

    # Pentium III — \biii\b guards against matching "Pentium II" prefix.
    if re.search(r"\bpentium(?:\(r\))?\s+iii\b", cpu_lower):
        return {"device_family": "x86", "device_arch": "pentium_iii"}

    # Pentium II — \bii\b with negative lookahead for "iii".
    if re.search(r"\bpentium(?:\(r\))?\s+ii\b(?!i)", cpu_lower):
        return {"device_family": "x86", "device_arch": "pentium_ii"}

    if re.search(r"\bpentium(?:\(r\))?\s+pro\b", cpu_lower):
        return {"device_family": "x86", "device_arch": "pentium_pro"}

    if re.search(r"\bpentium(?:\(r\))?\s+mmx\b", cpu_lower):
        return {"device_family": "x86", "device_arch": "pentium_mmx"}

    return None


_X86_VINTAGE_REWARD_ARCHES = {
    "386", "486", "pentium", "pentium_mmx", "pentium_pro",
    "pentium_ii", "pentium_iii", "pentium_m_banias",
    "pentium_m_dothan", "pentium_m_yonah",
}


def _passed_fingerprint_check_data(fingerprint: dict, check_name: str) -> dict:
    """Return measurement data only for an explicitly passed check."""
    item = _fingerprint_checks_map(fingerprint).get(check_name, {})
    if not isinstance(item, dict) or item.get("passed") is not True:
        return {}
    data = item.get("data")
    return data if isinstance(data, dict) and data else {}


def _fingerprint_check_data(fingerprint: dict, check_name: str) -> dict:
    """Return raw check data regardless of the client-reported result.

    Failed checks are not positive evidence, but their observations can still
    disprove a vintage claim (for example a failed SIMD check that saw AVX).
    """
    item = _fingerprint_checks_map(fingerprint).get(check_name, {})
    if not isinstance(item, dict):
        return {}
    data = item.get("data")
    return data if isinstance(data, dict) and data else {}


def _is_positive_measurement(value) -> bool:
    """Return true only for a concrete, finite, positive measurement."""
    return (
        value is not None
        and value != ""
        and not isinstance(value, bool)
        and _attest_metric_is_valid(value)
        and float(value) > 0
    )


def _measurement_close(actual, expected, relative_tolerance: float = 0.02) -> bool:
    """Compare a reported derived metric to values recomputed by the node."""
    if not _is_positive_measurement(actual) or not _is_positive_measurement(expected):
        return False
    actual_f = float(actual)
    expected_f = float(expected)
    return abs(actual_f - expected_f) <= max(0.001, abs(expected_f) * relative_tolerance)


def _canonical_attestation_signer_owns_miner(pubkey_hex: str, miner: str) -> bool:
    """Require canonical measurement evidence to be signed by its RTC owner.

    A valid Ed25519 signature proves only that *some* key signed the payload.
    Reward evidence must additionally bind that key to the credited identity;
    otherwise an arbitrary key can authenticate fabricated measurements for a
    caller-chosen RTC address.  Named/legacy miners remain valid attestations,
    but cannot use that unrelated signature as vintage-reward evidence.
    """
    if not isinstance(pubkey_hex, str) or not isinstance(miner, str):
        return False
    pubkey_hex = pubkey_hex.strip().lower()
    miner = miner.strip()
    if not pubkey_hex or not miner:
        return False
    try:
        return miner.lower() == pubkey_hex or address_from_pubkey(pubkey_hex) == miner
    except Exception:
        return False


def _has_validated_x86_measurement(check_name: str, data: dict) -> bool:
    """Recompute pass invariants for measurement-bearing producer output.

    A client-provided ``passed`` bit and correctly named fields are insufficient.
    Require the complete current producer schema and independently verify the
    same relationships used by ``fingerprint_checks.py``.
    """
    if check_name == "cache_timing":
        l1, l2, l3 = data.get("l1_ns"), data.get("l2_ns"), data.get("l3_ns")
        l2_l1 = data.get("l2_l1_ratio")
        l3_l2 = data.get("l3_l2_ratio")
        if not all(_is_positive_measurement(v) for v in (l1, l2, l3, l2_l1, l3_l2)):
            return False
        return (
            _measurement_close(l2_l1, float(l2) / float(l1))
            and _measurement_close(l3_l2, float(l3) / float(l2))
            and (float(l2_l1) >= 1.01 or float(l3_l2) >= 1.01)
        )

    if check_name in ("simd_identity", "simd_bias"):
        flags = data.get("sample_flags")
        count = data.get("simd_flags_count")
        if not isinstance(flags, list) or not flags or not _is_positive_measurement(count):
            return False
        normalized = [flag.strip().lower() for flag in flags if isinstance(flag, str) and flag.strip()]
        if len(normalized) != len(flags) or float(count) < len(normalized):
            return False
        observed = {
            "sse": any("sse" in flag for flag in normalized),
            "avx": any("avx" in flag for flag in normalized),
            "altivec": any("altivec" in flag for flag in normalized),
            "neon": any("neon" in flag for flag in normalized),
        }
        return all(data.get(f"has_{feature}") is value for feature, value in observed.items())

    if check_name == "thermal_drift":
        cold, hot = data.get("cold_avg_ns"), data.get("hot_avg_ns")
        cold_sd, hot_sd = data.get("cold_stdev"), data.get("hot_stdev")
        ratio = data.get("drift_ratio")
        if not all(_is_positive_measurement(v) for v in (cold, hot, ratio)):
            return False
        if not all(v is not None and not isinstance(v, bool) and _attest_metric_is_valid(v)
                   and float(v) >= 0 for v in (cold_sd, hot_sd)):
            return False
        return (
            (float(cold_sd) > 0 or float(hot_sd) > 0)
            and _measurement_close(ratio, float(hot) / float(cold))
        )

    if check_name == "instruction_jitter":
        averages = (data.get("int_avg_ns"), data.get("fp_avg_ns"), data.get("branch_avg_ns"))
        deviations = (data.get("int_stdev"), data.get("fp_stdev"), data.get("branch_stdev"))
        if not all(_is_positive_measurement(v) for v in averages):
            return False
        if not all(v is not None and not isinstance(v, bool) and _attest_metric_is_valid(v)
                   and float(v) >= 0 for v in deviations):
            return False
        return any(float(v) > 0 for v in deviations)

    return False


def _simd_measurement_has_feature(data: dict, feature: str) -> bool:
    """Read SIMD contradictions from booleans and the measured flag sample."""
    if data.get(f"has_{feature}") is True:
        return True
    flags = data.get("sample_flags")
    if not isinstance(flags, list):
        return False
    normalized = {
        flag.strip().lower() for flag in flags
        if isinstance(flag, str) and flag.strip()
    }
    if feature == "sse":
        # SSE2/SSSE3 are not evidence that the original SSE bit was observed.
        return "sse" in normalized
    return any(flag.startswith(feature) for flag in normalized)


def _has_complete_x86_simd_observation(data: dict) -> bool:
    """Require the current producer's full-count and boolean SIMD schema.

    The dedicated producer computes feature booleans from the complete CPU flag
    list even though ``sample_flags`` is bounded. Requiring this observation
    prevents a caller from omitting SIMD entirely and using another measurement
    to hide modern flags beyond the age oracle's truncated sample.
    """
    flags = data.get("sample_flags")
    count = data.get("simd_flags_count")
    feature_values = tuple(
        data.get(f"has_{feature}") for feature in ("sse", "avx", "altivec", "neon")
    )
    if not isinstance(flags, list) or not _is_positive_measurement(count):
        return False
    normalized = [
        flag.strip().lower() for flag in flags
        if isinstance(flag, str) and flag.strip()
    ]
    return (
        bool(normalized)
        and len(normalized) == len(flags)
        and len(normalized) <= float(count)
        and all(isinstance(value, bool) for value in feature_values)
    )


def _simd_measurement_exceeds_vintage_arch(data: dict, claimed_arch: str) -> bool:
    """Reject sampled x86 SIMD generations newer than the claimed CPU.

    ``has_sse`` is intentionally broad in the current producer (SSE2 and
    SSSE3 also set it), so it cannot distinguish the original SSE bit from a
    later generation.  Use the measured flag names for that distinction and
    fail closed when they exceed the vintage architecture's real ceiling.
    """
    flags = data.get("sample_flags")
    if not isinstance(flags, list):
        return False
    normalized = {
        flag.strip().lower().replace(".", "_") for flag in flags
        if isinstance(flag, str) and flag.strip()
    }
    # Linux exposes SSE3 as ``pni`` on many x86 CPUs; AMD exposes its later
    # non-Intel generation as ``sse4a``. Both must participate in the same
    # ceiling as the more obvious SSE spellings.
    sse_generations = {
        "sse3" if flag == "pni" else flag
        for flag in normalized
        if re.fullmatch(r"(?:sse(?:[2-4](?:_[12])?|4a)?|ssse3|pni)", flag)
    }
    allowed = {
        "pentium_iii": {"sse"},
        "pentium_m_banias": {"sse", "sse2"},
        "pentium_m_dothan": {"sse", "sse2"},
        "pentium_m_yonah": {"sse", "sse2", "sse3"},
    }.get(claimed_arch, set())
    return bool(sse_generations - allowed)


def _classify_validated_x86_brand(cpu_brand: str):
    """Map an anchored CPU brand to (reward arch, CPUID family)."""
    brand = " ".join(str(cpu_brand or "").strip().split()).lower()
    vendor = r"(?:(?:genuineintel|authenticamd|intel(?:\(r\))?|amd)\s+)?"
    speed = r"\d+(?:\.\d+)?(?:\s*[-/]\s*\d+(?:\.\d+)?)?\s*(?:mhz|ghz)?"
    patterns = (
        ("386", 3, rf"^{vendor}(?:i?80386|i?386|am386)(?:[\s/-]?[a-z0-9]+)*$"),
        (
            "486",
            4,
            rf"^{vendor}(?:(?:i?80486|i?486|am486)(?:[\s/-]?[a-z0-9]+)*|"
            rf"am5x86(?:-[a-z0-9]+)?|cyrix\s+cx486(?:[a-z0-9/-]+)?)$",
        ),
        ("pentium_mmx", 5, rf"^{vendor}pentium(?:\(r\))?\s+mmx(?:\s+processor)?(?:\s+\d+(?:\.\d+)?\s*(?:mhz|ghz)?)?$"),
        ("pentium_pro", 6, rf"^{vendor}pentium(?:\(r\))?\s+pro(?:\s+processor)?(?:\s+\d+(?:\.\d+)?\s*(?:mhz|ghz)?)?$"),
        (
            "pentium_iii",
            6,
            rf"^{vendor}pentium(?:\(r\))?\s+iii"
            rf"(?:\s+\((?:katmai|coppermine|tualatin)\)|"
            rf"(?:\s+(?:cpu|processor))?(?:\s+family)?(?:\s+{speed})?)$",
        ),
        (
            "pentium_ii",
            6,
            rf"^{vendor}(?:mobile\s+)?pentium(?:\(r\))?\s+ii"
            rf"(?:\s+\((?:klamath|deschutes|dixon)\)|"
            rf"(?:\s+(?:cpu|processor))?(?:\s+{speed})?)$",
        ),
        ("pentium_m", 6, rf"^{vendor}pentium(?:\(r\))?\s+m(?:\s+(?:cpu|processor))?(?:\s+\d+(?:\.\d+)?\s*(?:mhz|ghz)?)?$"),
        ("pentium", 5, rf"^{vendor}pentium(?:\(r\))?(?:\s+(?:cpu|processor))?(?:\s+{speed})?$"),
    )
    for arch, cpu_family, pattern in patterns:
        if re.fullmatch(pattern, brand, flags=re.IGNORECASE):
            return arch, cpu_family
    return None


# === RIP-201: server-side vouching for claimed reward tiers ===
#
# derive_verified_device() used to end by handing the miner's own
# device_family/device_arch straight back. Both reward tables are keyed off
# whatever it returns. HARDWARE_WEIGHTS on the enrolment path, and
# ANTIQUITY_MULTIPLIERS (via get_time_aged_multiplier on the stored
# miner_attest_recent.device_arch) on the settlement path, so a claim that
# reached the tail collected its tier for free. family="ARM"/arch="arm2" paid
# 4.0 and family="console"/arch="nes_6502" paid 2.8 against an honest modern
# x86_64 at 0.8, on plain bare-metal, with no corroborating evidence at all.
#
# The rule below is deliberately not an enumeration of good arch strings,
# because that list rots the moment somebody adds a tier. It is: if the claim
# would pay MORE than the modern rate and no detection branch above vouched
# for it, cap it at the modern rate. Being unable to prove you are vintage
# costs you the bonus, never your participation. An unvouched miner keeps
# attesting, keeps enrolling and keeps earning, just at 0.8 like any other
# modern box.
UNVOUCHED_DEVICE = {"device_family": "x86_64", "device_arch": "modern"}

# The neutral rate both reward tables agree on for a modern machine.
# HARDWARE_WEIGHTS["x86_64"]["modern"] == 0.8 and
# get_time_aged_multiplier("modern") == 0.8.
_NEUTRAL_DEVICE_WEIGHT = 0.8


def _console_bridge_evidence(device: dict, fingerprint: dict) -> bool:
    """True when the payload carries the RIP-304 Pico bridge shape.

    A real console miner cannot run a Python agent on the console itself; it
    attests through a Pi Pico wired to the controller port, and
    miners/pico_bridge/pico_bridge_miner.py always stamps bridge_type on both
    the device and the fingerprint and always emits a ctrl_port_timing check
    (see check_pico_bridge_attestation in node/fingerprint_checks.py). Asking
    for that shape is asking for what the honest client already sends.

    This does not make the console tier unforgeable. A determined spoofer can
    synthesise the bridge fields too, and check_pico_bridge_attestation still
    has to do the real work of judging cv/samples and ROM timing. It does stop
    the two-string version, where an ordinary x86 box types "console" and
    "nes_6502" into its payload and walks off with 2.8.
    """
    if not isinstance(device, dict):
        device = {}
    if str(device.get("bridge_type") or "").strip().lower() == "pico_serial":
        return True
    if isinstance(fingerprint, dict):
        if str(fingerprint.get("bridge_type") or "").strip().lower() == "pico_serial":
            return True
        entry = _fingerprint_checks_map(fingerprint).get("ctrl_port_timing")
        if isinstance(entry, dict) and entry.get("data"):
            return True
        if entry is True:
            return True
    return False


def _claim_pays_above_neutral(family: str, arch: str) -> bool:
    """Would honouring this family/arch pay more than a modern machine?

    Checks both reward tables, because they disagree and both are live.
    HARDWARE_WEIGHTS decides the enrolment weight snapshot; ANTIQUITY_MULTIPLIERS
    decides the settlement multiplier when calculate_epoch_rewards_time_aged
    falls back to miner_attest_recent. x86 arch="486" is 2.0 in the first and
    2.9 in the second, so consulting only one of them would miss half the money.
    """
    bucket = HARDWARE_WEIGHTS.get(family, {})
    if isinstance(bucket, dict):
        weight = bucket.get(arch)
        if weight is None:
            weight = bucket.get("default")
        if weight is not None and float(weight) > _NEUTRAL_DEVICE_WEIGHT:
            return True
    try:
        from rip_200_round_robin_1cpu1vote import get_time_aged_multiplier
        if float(get_time_aged_multiplier(arch, 0.0)) > _NEUTRAL_DEVICE_WEIGHT:
            return True
    except Exception:
        # If the antiquity table cannot be consulted, fall back to the
        # HARDWARE_WEIGHTS answer above rather than failing the attestation.
        pass
    return False


def _vouch_claimed_device(family: str, arch: str, device: dict, fingerprint: dict) -> dict:
    """Decide whether the server is willing to stand behind a claimed tier.

    Only reached from the tail of derive_verified_device, i.e. only for claims
    that no detection branch above recognised. Everything the server derived
    itself has already returned by this point and never gets here.
    """
    family_lower = str(family or "").strip().lower()
    arch_lower = str(arch or "").strip().lower().replace("-", "_").replace(" ", "_")

    # x86 keeps the path it already has: _detect_x86_vintage above, plus the
    # _derive_enroll_weight_device clamp added by #8022. Left alone on purpose
    # so this change stays complementary to PR #8087 instead of colliding with
    # it in the same function. See the PR body for the gap that leaves.
    if family_lower in ("x86", "x86_64", "windows", ""):
        return {"device_family": family, "device_arch": arch}

    # Console: honour the retro tier only with the Pico bridge shape behind it.
    if family_lower == "console":
        if arch_lower in CONSOLE_ARCHES and _console_bridge_evidence(device, fingerprint):
            return {"device_family": "console", "device_arch": arch_lower}
        print(f"[VOUCH] REJECT console claim {arch!r}: no pico bridge evidence -> x86_64/modern")
        return dict(UNVOUCHED_DEVICE)

    # ARM reaching the tail means _detect_arm_evidence found nothing ARM about
    # this machine while the payload insists it is ARM. Honest vintage ARM goes
    # through the vintage_arm_arches branch above and never lands here.
    if family_lower == "arm":
        print(f"[VOUCH] REJECT ARM claim {arch!r}: no ARM evidence in payload -> x86_64/modern")
        return dict(UNVOUCHED_DEVICE)

    if _claim_pays_above_neutral(family, arch_lower):
        print(f"[VOUCH] REJECT unvouched tier {family}/{arch} -> x86_64/modern")
        return dict(UNVOUCHED_DEVICE)

    # Pays neutral or less. Nothing to steal, so keep the miner's own label.
    return {"device_family": family, "device_arch": arch}


def _derive_enroll_weight_device(
    verified_device: dict, fingerprint: dict, fingerprint_passed: bool = True,
    measurement_report_verified: bool = False,
) -> dict:
    """Fail closed for vintage-x86 reward tiers without rewriting identity.

    The general device classifier remains useful to APIs and inventory.  Only
    the epoch-enrollment reward lookup calls this helper, so a rejected reward
    claim cannot mutate the stored device family or architecture.
    """
    family = str(verified_device.get("device_family") or "")
    claimed_arch = str(verified_device.get("device_arch") or "").lower()
    if family.lower() not in ("x86", "x86_64") or claimed_arch not in _X86_VINTAGE_REWARD_ARCHES:
        return verified_device

    if not fingerprint_passed or not measurement_report_verified:
        return {"device_family": "x86", "device_arch": "default"}

    oracle = _passed_fingerprint_check_data(fingerprint, "device_age_oracle")
    oracle_arch = str(oracle.get("arch") or "").lower()
    oracle_mismatches = oracle.get("mismatch_reasons")
    oracle_confidence = oracle.get("confidence")
    oracle_flags = oracle.get("flags_sample")
    oracle_complete = (
        oracle_arch in ("i386", "i486", "i586", "i686", "x86", "x86_64", "amd64")
        and oracle_mismatches == []
        and isinstance(oracle_flags, list)
        and all(isinstance(flag, str) and flag.strip() for flag in oracle_flags)
        and _attest_metric_is_valid(oracle_confidence)
        and float(oracle_confidence) >= 0.6
    )
    brand_result = _classify_validated_x86_brand(oracle.get("cpu_model"))
    try:
        observed_family = int(str(oracle.get("cpu_family", "")).strip())
    except (TypeError, ValueError):
        observed_family = None

    measurement_names = (
        "cache_timing", "simd_identity", "simd_bias",
        "thermal_drift", "instruction_jitter",
    )
    measurements = {
        name: _passed_fingerprint_check_data(fingerprint, name)
        for name in measurement_names
    }
    has_measurement = any(
        _has_validated_x86_measurement(name, data)
        for name, data in measurements.items()
    )
    # Contradictions are authoritative even when their check failed. A failed
    # check cannot earn a tier, but it must not erase a modern feature it saw.
    simd_observations = (
        _fingerprint_check_data(fingerprint, "simd_identity"),
        _fingerprint_check_data(fingerprint, "simd_bias"),
    )
    simd_observation_complete = any(
        _has_complete_x86_simd_observation(data)
        for data in simd_observations
    )
    # SSE is legitimate positive evidence on Pentium III and Pentium M, but is
    # a contradiction for older tiers. AVX contradicts every vintage tier.
    has_avx = any(_simd_measurement_has_feature(data, "avx") for data in simd_observations)
    has_sse = any(_simd_measurement_has_feature(data, "sse") for data in simd_observations)
    unsupported_sse = any(
        _simd_measurement_exceeds_vintage_arch(data, claimed_arch)
        for data in simd_observations
    )
    # The age oracle independently samples /proc/cpuinfo flags. It is not
    # positive measurement evidence, but impossible generations remain
    # authoritative contradictions even when the dedicated SIMD check is
    # missing or its observation was truncated differently.
    oracle_simd = {"sample_flags": oracle_flags} if isinstance(oracle_flags, list) else {}
    oracle_has_avx = _simd_measurement_has_feature(oracle_simd, "avx")
    oracle_unsupported_sse = _simd_measurement_exceeds_vintage_arch(oracle_simd, claimed_arch)
    modern_simd = has_avx or oracle_has_avx or unsupported_sse or oracle_unsupported_sse or (
        has_sse
        and claimed_arch not in {"pentium_iii", "pentium_m_banias", "pentium_m_dothan", "pentium_m_yonah"}
    )

    if (
        not oracle_complete
        or not brand_result
        or not has_measurement
        or not simd_observation_complete
        or modern_simd
    ):
        return {"device_family": "x86", "device_arch": "default"}

    observed_arch, expected_family = brand_result
    if observed_family != expected_family:
        return {"device_family": "x86", "device_arch": "default"}

    if observed_arch == "pentium_m":
        model = str(oracle.get("cpu_model") or "").lower()
        mhz_match = re.search(r"(\d+)\s*mhz", model)
        ghz_match = re.search(r"(\d+(?:\.\d+)?)\s*ghz", model)
        speed_mhz = int(mhz_match.group(1)) if mhz_match else (
            int(float(ghz_match.group(1)) * 1000) if ghz_match else None
        )
        if oracle_arch in ("x86_64", "amd64"):
            observed_arch = "pentium_m_yonah"
        elif speed_mhz is not None and speed_mhz <= 1700:
            observed_arch = "pentium_m_banias"
        elif speed_mhz is not None:
            observed_arch = "pentium_m_dothan"
        else:
            # An undifferentiated Pentium M cannot justify the highest subtype.
            observed_arch = "pentium_m_yonah"

        if claimed_arch.startswith("pentium_m_"):
            chosen = min(
                (claimed_arch, observed_arch),
                key=lambda arch: HARDWARE_WEIGHTS["x86"].get(arch, 1.0),
            )
            return {"device_family": "x86", "device_arch": chosen}
        return {"device_family": "x86", "device_arch": "default"}

    # A plain Pentium observation can only downgrade an MMX claim. Conversely,
    # an MMX observation never upgrades a plain Pentium claim.
    if {claimed_arch, observed_arch} <= {"pentium", "pentium_mmx"}:
        chosen = min(
            (claimed_arch, observed_arch),
            key=lambda arch: HARDWARE_WEIGHTS["x86"].get(arch, 1.0),
        )
        return {"device_family": "x86", "device_arch": chosen}

    if claimed_arch != observed_arch:
        return {"device_family": "x86", "device_arch": "default"}
    return {"device_family": "x86", "device_arch": claimed_arch}


def derive_verified_device(device: dict, fingerprint: dict, fingerprint_passed: bool) -> dict:
    family, arch = _claimed_family_and_arch(device)
    cpu_brand = _cpu_brand_string(device)
    machine = str(device.get("machine") or "").lower()
    print(f"[DERIVE_DEBUG] family={family}, arch={arch}, machine={machine}, cpu_brand={cpu_brand[:50]}, platform={device.get('platform_system','?')}")
    simd_data = _fingerprint_check_data(fingerprint, "simd_identity")

    # Exotic arch detection — SPARC, MIPS, RISC-V, SH, 68K, Cell, Itanium, etc.
    # Must run BEFORE ARM detection so vintage chips don't get misclassified.
    exotic = _detect_exotic_arch(device)
    if exotic:
        return exotic

    # ARM detection runs for ALL miners — not just PowerPC claims.
    # ARM NAS/SBC devices claiming x86 get overridden to ARM (0.0005x multiplier).
    # BUT vintage ARM (ARM2, ARM7TDMI, StrongARM, etc.) keeps its specific arch
    # for proper LEGENDARY/ANCIENT multipliers.
    if _detect_arm_evidence(device, fingerprint):
        # === APPLE SILICON DETECTION ===
        # Apple M-series chips are ARM but deserve their own family/multiplier.
        # Detect via CPU brand, machine type, or platform info.
        machine = str(device.get("machine") or "").lower()
        cpu_brand_lower = cpu_brand.lower()
        is_apple_silicon = (
            "apple m" in cpu_brand_lower or "apple_silicon" in arch.lower()
            or any(f"m{n}" in cpu_brand_lower for n in ("1", "2", "3", "4"))
            or str(device.get("platform_system") or "").lower() == "darwin"
            or "mac" in str(device.get("model") or device.get("device_model") or "").lower()
        )
        if is_apple_silicon:
            # Determine which M-chip
            m_arch = "default"
            for chip in ["M4", "M3", "M2", "M1"]:
                if chip.lower() in cpu_brand_lower or chip.lower() in arch.lower():
                    m_arch = chip
                    break
            print(f"[APPLE_DETECT] Apple Silicon: {cpu_brand} -> Apple Silicon/{m_arch}")
            return {"device_family": "Apple Silicon", "device_arch": m_arch}

        # Vintage ARM architectures that deserve high multipliers
        vintage_arm_arches = {
            "arm2", "arm3", "arm6", "arm7", "arm7tdmi",
            "strongarm", "sa1100", "sa1110", "xscale",
            "arm9", "arm926ej", "arm11", "arm1176",
            "cortex_a8", "cortex_a9",
        }
        arch_lower = arch.lower().replace("-", "_").replace(" ", "_")
        if arch_lower in vintage_arm_arches:
            # Vintage ARM — preserve the specific arch for multiplier lookup
            print(f"[ARM_DETECT] VINTAGE: {arch_lower} -> ARM/{arch_lower} (LEGENDARY/ANCIENT)")
            return {"device_family": "ARM", "device_arch": arch_lower}

        # Modern ARM — generic penalty
        arm_arch = "armv7" if machine in ("armv7l", "armv6l", "armhf") else "aarch64"
        if family.lower() in ("x86", "x86_64"):
            print(f"[ARM_DETECT] OVERRIDE: claimed={family}/{arch} -> ARM/{arm_arch}")
        return {"device_family": "ARM", "device_arch": arm_arch}

    # PowerPC / POWER detection
    # Check machine field first — ppc64le/ppc64 is suggestive, not definitive.
    # A spoofer can set machine='ppc' trivially; the cpu brand and SIMD fingerprint
    # cannot be faked cheaply. Require corroborating evidence before trusting the claim.
    # RIP-201: spoofed claims must be downgraded to x86_64/default in public APIs,
    # not just reward-throttled.
    machine_field = str(device.get("machine") or "").lower()
    if machine_field in ("ppc64le", "ppc64", "ppc", "powerpc", "powerpc64"):
        cpu_brand_lower = cpu_brand.lower()
        has_x86_tokens = _has_any_token(cpu_brand, X86_CPU_BRANDS)
        has_ppc_tokens = any(
            token in cpu_brand_lower
            for token in ("powerpc", "ppc", "ibm power", "g3", "g4", "g5",
                          "7447", "7450", "7455", "7448", "970", "power8", "power9", "altivec")
        )
        has_ppc_fp = fingerprint_passed and _has_powerpc_simd_evidence(fingerprint)

        # Hard reject: cpu brand is clearly x86 — downgrade regardless of machine claim.
        if has_x86_tokens and not has_ppc_tokens:
            print(f"[PPC_DETECT] REJECT spoof: machine={machine_field} but cpu_brand has x86 tokens ({cpu_brand[:40]}) -> x86_64/default")
            return {"device_family": "x86_64", "device_arch": "default"}

        # Soft reject: no corroborating evidence at all (empty brand + failed fingerprint).
        # Real PowerPC miners will have either a brand token or a passing SIMD fingerprint.
        if not has_ppc_tokens and not has_ppc_fp:
            print(f"[PPC_DETECT] REJECT unverified: machine={machine_field} no brand/fp evidence (brand={cpu_brand[:40]!r}) -> x86_64/default")
            return {"device_family": "x86_64", "device_arch": "default"}

        ppc_arch = arch.upper() if arch.lower() in ("g3", "g4", "g5", "power8", "power9") else "default"
        if "power8" in cpu_brand_lower or "8286" in cpu_brand_lower:
            ppc_arch = "POWER8"
        elif "power9" in cpu_brand_lower:
            ppc_arch = "POWER9"
        print(f"[PPC_DETECT] VERIFIED: machine={machine_field}, brand={cpu_brand[:30]} -> PowerPC/{ppc_arch}")
        return {"device_family": "PowerPC", "device_arch": ppc_arch}

    if _claims_powerpc(device):
        # If CPU brand contains PowerPC/IBM/POWER identifiers, trust the claim
        ppc_brands = {"powerpc", "power8", "power9", "ibm power", "altivec", "970", "7450", "g3", "g4", "g5"}
        brand_has_ppc = _has_any_token(cpu_brand, ppc_brands)

        # T3.2: a PowerPC brand token ALONE is forgeable — a spoofer stuffs "g4" into
        # cpu_brand on an x86 box to grab the 2.5x antiquity tier (observed live:
        # clockspoof/bypass miners recorded device_arch=g4). Veto this brand fast-path
        # on POSITIVE x86 contradiction, mirroring the machine_field path above (2554):
        #   - x86/ARM brand tokens present, OR
        #   - the SIMD fingerprint reports SSE/AVX / x86 features.
        # We reject ONLY on contradiction, never on the mere ABSENCE of PowerPC
        # evidence, so genuine PowerPC silicon (AltiVec, no SSE/AVX, no x86/ARM brand
        # tokens) is unaffected — the live G4/G5 fleet all carry no x86 evidence.
        # Contradicting claims fall through to the strict-validation path below, which
        # downgrades them to x86_64/default.
        brand_foreign_contaminated = _has_any_token(cpu_brand, X86_CPU_BRANDS | ARM_CPU_BRANDS)
        simd_shows_x86 = bool(
            simd_data.get("has_sse")
            or simd_data.get("has_avx")
            or simd_data.get("x86_features")
        )
        brand_matches = brand_has_ppc and not brand_foreign_contaminated and not simd_shows_x86
        if brand_has_ppc and not brand_matches:
            print(f"[PPC_DETECT] brand_match VETOED (x86/arm contradiction): brand={cpu_brand[:40]} "
                  f"foreign_brand={brand_foreign_contaminated} simd_x86={simd_shows_x86} -> strict validation")

        if brand_matches:
            # CPU brand confirms PowerPC — determine specific arch
            ppc_arch = arch.upper() if arch.lower() in ("g3", "g4", "g5", "power8", "power9") else "default"
            if "power8" in cpu_brand.lower():
                ppc_arch = "POWER8"
            elif "power9" in cpu_brand.lower():
                ppc_arch = "POWER9"
            elif "970" in cpu_brand.lower() or "g5" in cpu_brand.lower():
                ppc_arch = "G5"
            elif "7450" in cpu_brand.lower() or "7447" in cpu_brand.lower() or "g4" in cpu_brand.lower():
                ppc_arch = "G4"
            print(f"[PPC_DETECT] brand_match: {cpu_brand[:40]} -> PowerPC/{ppc_arch}")
            return {"device_family": "PowerPC", "device_arch": ppc_arch}
        
        # Claims PowerPC but brand doesn't confirm — strict validation
        if fingerprint_passed and _powerpc_cpu_brand_matches(device) and _has_powerpc_simd_evidence(fingerprint) and _has_powerpc_cache_profile(fingerprint):
            return {"device_family": "PowerPC", "device_arch": arch.upper()}
        # Failed all validation — fall through to x86
        if _has_any_token(cpu_brand, X86_CPU_BRANDS) or bool(simd_data.get("has_sse")) or bool(simd_data.get("has_avx")):
            return {"device_family": "x86_64", "device_arch": "default"}
        return {"device_family": "x86", "device_arch": "default"}

    # x86 vintage detection — Pentium M, PIII, etc. fall through here because
    # the miner sets arch='modern' as a default for all x86. Re-derive from the
    # CPU brand string so genuine vintage silicon gets its proper multiplier.
    if family.lower() in ("x86", "x86_64") or arch.lower() in ("modern", "default", "unknown", ""):
        x86_vintage = _detect_x86_vintage(cpu_brand, machine, simd_data)
        if x86_vintage:
            return x86_vintage

    # Nothing above recognised this device, so family/arch are still the
    # miner's own words. Vouch for the claim or cap it at the modern rate;
    # see _vouch_claimed_device. Returning the claim verbatim here is what
    # handed out ARM/arm2 at 4.0 and console/nes_6502 at 2.8 for free.
    return _vouch_claimed_device(family, arch, device, fingerprint)

# RIP-0146b: Enrollment enforcement config
ENROLL_REQUIRE_TICKET = os.getenv("ENROLL_REQUIRE_TICKET", "1") == "1"
ENROLL_TICKET_TTL_S = int(os.getenv("ENROLL_TICKET_TTL_S", "600"))
ENROLL_REQUIRE_MAC = os.getenv("ENROLL_REQUIRE_MAC", "1") == "1"
ENROLL_ALLOW_UNSIGNED_LEGACY = os.getenv("ENROLL_ALLOW_UNSIGNED_LEGACY", "0") == "1"
MAC_MAX_UNIQUE_PER_DAY = int(os.getenv("MAC_MAX_UNIQUE_PER_DAY", "3"))
PRIVACY_PEPPER = os.getenv("PRIVACY_PEPPER", "rustchain_poa_v2")

def _epoch_salt_for_mac() -> bytes:
    """Get epoch-scoped salt for MAC hashing"""
    try:
        with closing(sqlite3.connect(DB_PATH)) as conn:
            row = conn.execute("SELECT epoch FROM epoch_enroll ORDER BY epoch DESC LIMIT 1").fetchone()
            epoch = row[0] if row else 0
    except Exception:
        epoch = 0
    return f"epoch:{epoch}|{PRIVACY_PEPPER}".encode()

def _norm_mac(mac: str) -> str:
    return ''.join(ch for ch in mac.lower() if ch in "0123456789abcdef")

def _mac_hash(mac: str) -> str:
    norm = _norm_mac(mac)
    if len(norm) < 12: return ""
    salt = _epoch_salt_for_mac()
    digest = hmac.new(salt, norm.encode(), hashlib.sha256).hexdigest()
    return digest[:12]

def record_macs(miner: str, macs: list):
    now = int(time.time())
    with closing(sqlite3.connect(DB_PATH)) as conn:
        for mac in (macs or []):
            h = _mac_hash(str(mac))
            if not h: continue
            conn.execute("""
                INSERT INTO miner_macs (miner, mac_hash, first_ts, last_ts, count)
                VALUES (?, ?, ?, ?, 1)
                ON CONFLICT(miner, mac_hash) DO UPDATE SET last_ts=excluded.last_ts, count=count+1
            """, (miner, h, now, now))
        conn.commit()


def _current_utc_year():
    """Return the current UTC year for age-based scoring."""
    return time.gmtime().tm_year


def calculate_rust_score_inline(mfg_year, arch, attestations, machine_id, current_year=None):
    """Calculate rust score for a machine.

    `current_year` is injectable for deterministic testing. Defaults to the
    current UTC year via `_current_utc_year()`. The age bonus is clamped to
    a non-negative value so that a future-dated `mfg_year` (sensor error,
    misconfigured firmware) cannot reduce the score below the no-age baseline.
    """
    score = 0
    current_year = current_year if current_year is not None else _current_utc_year()
    if mfg_year:
        score += max(0, current_year - int(mfg_year)) * 10  # age bonus
    score += attestations * 0.001  # attestation bonus
    if machine_id <= 100:
        score += 50  # early adopter
    arch_bonus = {"g3": 80, "g4": 70, "g5": 60, "power8": 50, "486": 150, "pentium": 100, "retro": 40, "apple_silicon": 5}
    arch_lower = arch.lower()
    for key, bonus in arch_bonus.items():
        if key in arch_lower:
            score += bonus
            break
    return round(score, 2)

def auto_induct_to_hall(miner: str, device: dict):
    """Automatically induct machine into Hall of Rust after successful attestation."""
    hw_serial = device.get("cpu_serial", device.get("hardware_id", "unknown"))
    model = device.get("device_model", device.get("model", "Unknown"))
    arch = device.get("device_arch", device.get("arch", "modern"))
    family = device.get("device_family", device.get("family", "unknown"))
    
    fp_data = f"{model}{arch}{hw_serial}"
    fingerprint_hash = hashlib.sha256(fp_data.encode()).hexdigest()[:32]
    
    try:
        with closing(sqlite3.connect(DB_PATH)) as conn:
            c = conn.cursor()
            c.execute("SELECT id, total_attestations FROM hall_of_rust WHERE fingerprint_hash = ?", 
                      (fingerprint_hash,))
            existing = c.fetchone()
            
            now = int(time.time())
            
            if existing:
                # Update attestation count and recalculate rust_score
                new_attest = existing[1] + 1
                c.execute("UPDATE hall_of_rust SET total_attestations = ?, last_attestation = ? WHERE fingerprint_hash = ?", (new_attest, now, fingerprint_hash))
                # Recalculate rust score periodically (every 10 attestations)
                if new_attest % 10 == 0:
                    c.execute("SELECT manufacture_year, device_arch FROM hall_of_rust WHERE fingerprint_hash = ?", (fingerprint_hash,))
                    row = c.fetchone()
                    if row:
                        new_score = calculate_rust_score_inline(row[0], row[1], new_attest, existing[0])
                        c.execute("UPDATE hall_of_rust SET rust_score = ? WHERE fingerprint_hash = ?", (new_score, fingerprint_hash))
            else:
                # Estimate manufacture year
                mfg_year = 2022
                arch_lower = arch.lower()
                if "g4" in arch_lower: mfg_year = 2001
                elif "g5" in arch_lower: mfg_year = 2004
                elif "g3" in arch_lower: mfg_year = 1998
                elif "power8" in arch_lower: mfg_year = 2014
                elif "power9" in arch_lower: mfg_year = 2017
                elif "power10" in arch_lower: mfg_year = 2021
                elif "apple_silicon" in arch_lower: mfg_year = 2020
                elif "retro" in arch_lower: mfg_year = 2010
                
                c.execute("INSERT INTO hall_of_rust (fingerprint_hash, miner_id, device_family, device_arch, device_model, manufacture_year, first_attestation, last_attestation, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (fingerprint_hash, miner, family, arch, model, mfg_year, now, now, now))
                
                # Calculate initial rust_score
                machine_id = c.lastrowid
                rust_score = calculate_rust_score_inline(mfg_year, arch, 1, machine_id)
                c.execute("UPDATE hall_of_rust SET rust_score = ? WHERE id = ?", (rust_score, machine_id))
                print(f"[HALL] New induction: {miner} ({arch}) - Year: {mfg_year} - Score: {rust_score}")
            conn.commit()
    except Exception as e:
        print(f"[HALL] Auto-induct error: {e}")

def _table_columns(conn: sqlite3.Connection, table_name: str) -> set:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()}


def _welcome_bonus_epoch() -> int:
    try:
        return slot_to_epoch(current_slot())
    except Exception:
        return 0


def _welcome_bonus_already_paid(conn: sqlite3.Connection, miner: str, ledger_cols: set) -> bool:
    if {"to_miner", "memo"}.issubset(ledger_cols):
        row = conn.execute(
            "SELECT COUNT(*) FROM ledger WHERE to_miner = ? AND memo LIKE '%welcome%'",
            (miner,),
        ).fetchone()
        return bool(row and row[0])

    if {"miner_id", "delta_i64", "reason"}.issubset(ledger_cols):
        row = conn.execute(
            """
            SELECT COUNT(*)
            FROM ledger
            WHERE miner_id = ?
              AND delta_i64 > 0
              AND reason LIKE 'welcome_bonus:%'
            """,
            (miner,),
        ).fetchone()
        return bool(row and row[0])

    raise RuntimeError("unsupported ledger schema for welcome bonus")


def _insert_account_balance_if_missing(conn: sqlite3.Connection, miner: str, balance_cols: set):
    if "balance_rtc" in balance_cols:
        conn.execute(
            "INSERT OR IGNORE INTO balances (miner_id, amount_i64, balance_rtc) VALUES (?, 0, 0)",
            (miner,),
        )
    else:
        conn.execute(
            "INSERT OR IGNORE INTO balances (miner_id, amount_i64) VALUES (?, 0)",
            (miner,),
        )


def _update_account_balance(conn: sqlite3.Connection, miner: str, delta_i64: int, balance_cols: set):
    if "balance_rtc" in balance_cols:
        conn.execute(
            """
            UPDATE balances
            SET amount_i64 = amount_i64 + ?,
                balance_rtc = (amount_i64 + ?) / 1000000.0
            WHERE miner_id = ?
            """,
            (delta_i64, delta_i64, miner),
        )
    else:
        conn.execute(
            "UPDATE balances SET amount_i64 = amount_i64 + ? WHERE miner_id = ?",
            (delta_i64, miner),
        )


def _sync_welcome_bonus_utxo_mirror(conn, miner, bonus_i64, epoch, now):
    """Move the welcome bonus on the UTXO side too, not just in the account model.

    Ported verbatim in behaviour from Scottcjn/Rustchain PR #8491 (open, not
    merged as of 2026-09-24). The bonus debits WELCOME_BONUS_SOURCE and credits
    the miner directly in ``balances``; it is not a pending transfer, so it never
    reached ``_settle_account_transfer_in_utxo`` the way /pending/confirm does.
    Under dual-write that left the payer's mirrored boxes untouched while its
    balance dropped (mirror > balance, the bounty #2819 double-spend condition).
    Node1 2026-09-20: founder_community excess == exactly 0.5 RTC; the
    2026-09-24 Sybil wave widened it by ~60 RTC and /pending/confirm has failed
    its mirror_exceeds_balance check since.

    Reuses the transfer-confirm reconciler (consumes only mirror boxes,
    tolerates a non-migrated payer, asserts mirror <= balance afterwards). The
    tx id is derived from (miner, epoch) so a replay reconciles onto the same
    boxes. Failure RAISES (round-2 review): _write_welcome_bonus runs this
    inside a SAVEPOINT together with the account debit/credit and the ledger
    marker, so a mirror failure rolls the whole bonus back and it stays
    unpaid and retryable. Swallowing it would commit an account-only credit
    and the paid marker, recreating mirror drift permanently.

    Deploy precondition: while founder_community's mirror already exceeds its
    balance (~61.5 RTC on node1, 2026-09-24), the reconciler's invariant check
    raises mirror_exceeds_balance on EVERY bonus, so graduation bonuses fail
    (cleanly, retryably) until an operator repairs that gap.
    """
    if not HAVE_UTXO or bonus_i64 <= 0:
        return
    tx_hash = hashlib.sha256(
        f"welcome_bonus:{miner}:{int(epoch)}".encode()
    ).hexdigest()[:32]
    _settle_account_transfer_in_utxo(
        conn, WELCOME_BONUS_SOURCE, miner, int(bonus_i64), int(epoch), tx_hash, int(now)
    )


def _write_welcome_bonus(
    conn: sqlite3.Connection,
    miner: str,
    bonus_i64: int,
    ledger_cols: set,
    balance_cols: set,
):
    """Pay the bonus atomically: account debit + credit + ledger marker + UTXO
    mirror move all happen inside one SAVEPOINT. Any failure (including the
    mirror invariant) rolls back every write of this bonus and re-raises, so
    nothing half-applied can be committed by the caller and the bonus stays
    retryable (no paid marker is left behind)."""
    conn.execute("SAVEPOINT welcome_bonus")
    try:
        _write_welcome_bonus_unguarded(conn, miner, bonus_i64, ledger_cols, balance_cols)
        conn.execute("RELEASE welcome_bonus")
    except Exception:
        conn.execute("ROLLBACK TO welcome_bonus")
        conn.execute("RELEASE welcome_bonus")
        raise


def _write_welcome_bonus_unguarded(
    conn: sqlite3.Connection,
    miner: str,
    bonus_i64: int,
    ledger_cols: set,
    balance_cols: set,
):
    reason = f"welcome_bonus:{WELCOME_BONUS_RTC}_rtc"
    now = int(time.time())

    if (
        {"miner_id", "amount_i64"}.issubset(balance_cols)
        and {"miner_id", "delta_i64", "reason"}.issubset(ledger_cols)
    ):
        _insert_account_balance_if_missing(conn, miner, balance_cols)
        _update_account_balance(conn, WELCOME_BONUS_SOURCE, -bonus_i64, balance_cols)
        _update_account_balance(conn, miner, bonus_i64, balance_cols)
        epoch = _welcome_bonus_epoch()
        conn.execute(
            "INSERT INTO ledger (ts, epoch, miner_id, delta_i64, reason) VALUES (?, ?, ?, ?, ?)",
            (now, epoch, WELCOME_BONUS_SOURCE, -bonus_i64, reason),
        )
        conn.execute(
            "INSERT INTO ledger (ts, epoch, miner_id, delta_i64, reason) VALUES (?, ?, ?, ?, ?)",
            (now, epoch, miner, bonus_i64, reason),
        )
        _sync_welcome_bonus_utxo_mirror(conn, miner, bonus_i64, epoch, now)
        return

    if {"from_miner", "to_miner", "memo"}.issubset(ledger_cols):
        conn.execute(
            "UPDATE balances SET amount_i64 = amount_i64 - ? WHERE miner_id = ?",
            (bonus_i64, WELCOME_BONUS_SOURCE),
        )
        conn.execute(
            "INSERT OR IGNORE INTO balances (miner_id, amount_i64) VALUES (?, 0)",
            (miner,),
        )
        conn.execute(
            "UPDATE balances SET amount_i64 = amount_i64 + ? WHERE miner_id = ?",
            (bonus_i64, miner),
        )
        conn.execute(
            "INSERT INTO ledger (from_miner, to_miner, amount_i64, memo, ts) VALUES (?, ?, ?, ?, ?)",
            (WELCOME_BONUS_SOURCE, miner, bonus_i64, reason, now),
        )
        _sync_welcome_bonus_utxo_mirror(conn, miner, bonus_i64, _welcome_bonus_epoch(), now)
        return

    raise RuntimeError("unsupported welcome bonus balance/ledger schema")


def _ledger_reward_row(c, ledger_cols, epoch, miner_id, amount_i64, reason):
    """Append a single-sided reward credit to the canonical audit ledger.

    T3.1: finalize_epoch (the auto block-path settlement) credited balances with NO
    ledger row, while rewards_implementation_rip200.settle_epoch_rip200 and the
    transfer/bonus paths DO — so block-path rewards were invisible to audit/
    reconstruction and broke any ledger↔balance reconciliation.

    Mirrors settle_epoch_rip200's row EXACTLY — the canonical
    (ts, epoch, miner_id, delta_i64, reason) shape and the same `epoch_{n}_reward`
    reason — so the two reward-settlement paths are indistinguishable in the ledger.
    Only that shape is supported (matching settle_epoch_rip200, which has no fallback);
    a non-canonical ledger is handled by the caller's one-time `ledger_writable`
    pre-check, which logs and skips rather than aborting settlement. The guard checks
    EVERY column the INSERT references, so a drifted table is skipped cleanly rather
    than selected then failed. Returns True iff a row was written.
    """
    if not {"ts", "epoch", "miner_id", "delta_i64", "reason"}.issubset(ledger_cols):
        return False
    c.execute(
        "INSERT INTO ledger (ts, epoch, miner_id, delta_i64, reason) VALUES (?, ?, ?, ?, ?)",
        (int(time.time()), epoch, miner_id, amount_i64, reason),
    )
    return True


def _welcome_bonus_source_balance_i64(conn: sqlite3.Connection) -> Optional[int]:
    """Current balance of the fund that pays welcome bonuses, or None if absent."""
    row = conn.execute(
        "SELECT amount_i64 FROM balances WHERE miner_id = ?", (WELCOME_BONUS_SOURCE,)
    ).fetchone()
    if row is None or row[0] is None:
        return None
    return int(row[0])


def _check_welcome_bonus(miner: str, probation_status: dict = None):
    """Award the one-time welcome bonus. Funded from founder_community.

    SYBIL-GUARD: the bonus used to be paid on the very first attestation, which
    made "one fabricated POST = 0.5 RTC" the cheapest reward on the chain (the
    2026-09-24 wave took 60 RTC across 120 wallets). Now:

      * new miners are paid when they EXIT probation (state == trusted), which
        already enforces the per-/32 admission and per-/24 + global exit caps;
      * grandfathered miners keep the legacy first-attestation rule unchanged
        (in practice all are long past it, so none are paid);
      * a missing/unknown status or a needs_review flag fails closed.

    The paid-check and the write run under one BEGIN IMMEDIATE so two gunicorn
    workers cannot both pay the same miner. Returns True iff a bonus was paid.
    """
    if not isinstance(probation_status, dict):
        print(f"[WELCOME] {miner}: no probation status -- bonus withheld (fail closed)")
        return False
    state = probation_status.get("state")
    if state not in (sybil_guard.STATE_TRUSTED, sybil_guard.STATE_GRANDFATHERED):
        return False
    if sybil_guard.needs_review(probation_status):
        return False
    try:
        with closing(sqlite3.connect(DB_PATH, timeout=10, isolation_level=None)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                # Round 3: re-authorise under the write lock from the PERSISTED
                # probation row + CURRENT cohort membership. A hold or cohort
                # insert committed after this attestation's observation (another
                # worker, an operator) is seen here. Undeterminable -> withhold
                # (retryable), never pay.
                _eligible, _pstate, _why = sybil_guard.bonus_eligibility_in_txn(conn, miner)
                if not _eligible:
                    conn.execute("ROLLBACK")
                    print(f"[WELCOME] {miner}: bonus withheld at payment time ({_why})")
                    return False
                state = _pstate
                if state == sybil_guard.STATE_GRANDFATHERED:
                    history_count = conn.execute(
                        "SELECT COUNT(*) FROM miner_attest_history WHERE miner = ?", (miner,)
                    ).fetchone()[0]
                    if history_count > 1:  # legacy rule: first attestation only
                        conn.execute("ROLLBACK")
                        return False
                ledger_cols = _table_columns(conn, "ledger")
                balance_cols = _table_columns(conn, "balances")
                if _welcome_bonus_already_paid(conn, miner, ledger_cols):
                    conn.execute("ROLLBACK")
                    return False
                bonus_i64 = int(WELCOME_BONUS_RTC * 1_000_000)
                _write_welcome_bonus(conn, miner, bonus_i64, ledger_cols, balance_cols)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        print(f"[WELCOME] {miner} received {WELCOME_BONUS_RTC} RTC welcome bonus (state={state})")
        return True
    except Exception as e:
        # Nothing was committed (savepoint + transaction rolled back), so the
        # bonus is still unpaid and will be retried on the next attestation.
        logging.critical(
            "[WELCOME] bonus NOT paid for %s (rolled back, will retry): %s", miner, e)
        print(f"[WELCOME] Error for {miner}: {e} -- NOT paid, retryable")
        return False


def _get_streak_bonus(miner: str) -> float:
    """Calculate streak bonus based on consecutive days of attestation."""
    try:
        with sqlite3.connect(DB_PATH) as conn:
            # Get attestation timestamps from history, ordered newest first
            rows = conn.execute(
                "SELECT ts_ok FROM miner_attest_history WHERE miner = ? ORDER BY ts_ok DESC LIMIT 1000",
                (miner,)
            ).fetchall()
            
            if not rows:
                return 0.0
            
            # Count consecutive days with at least one attestation
            from datetime import datetime, timedelta
            attest_dates = set()
            for row in rows:
                dt = datetime.utcfromtimestamp(row[0])
                attest_dates.add(dt.date())
            
            if not attest_dates:
                return 0.0
            
            # Walk backwards from today counting consecutive days
            today = datetime.utcnow().date()
            streak = 0
            check_date = today
            
            while check_date in attest_dates and streak < STREAK_MAX_DAYS:
                streak += 1
                check_date -= timedelta(days=1)
            
            # Also check if yesterday was the last day (grace period)
            if streak == 0:
                yesterday = today - timedelta(days=1)
                if yesterday in attest_dates:
                    streak = 1
                    check_date = yesterday - timedelta(days=1)
                    while check_date in attest_dates and streak < STREAK_MAX_DAYS:
                        streak += 1
                        check_date -= timedelta(days=1)
            
            bonus = min(streak * STREAK_BONUS_PER_DAY, STREAK_MAX_DAYS * STREAK_BONUS_PER_DAY)
            return round(bonus, 4)
    except Exception as e:
        print(f"[STREAK] Error for {miner}: {e}")
        return 0.0


def _projected_multiplier_growth(current_mult: float, device_arch: str) -> dict:
    """Show miners how their multiplier will grow as hardware ages."""
    # All hardware eventually becomes vintage
    years_ahead = [1, 2, 5, 10]
    projections = {}
    
    # Base multiplier stays the same (hardware doesn't change)
    # But streak bonus grows, and eventually the hardware tier may upgrade
    for y in years_ahead:
        # Streak at max (30 days) = +0.60x bonus
        streak_at_max = STREAK_MAX_DAYS * STREAK_BONUS_PER_DAY
        # Future multiplier = current hardware mult + streak bonus
        future = current_mult + streak_at_max
        projections[f"{y}y"] = round(future, 2)
    
    return {
        "current": current_mult,
        "with_max_streak": round(current_mult + STREAK_MAX_DAYS * STREAK_BONUS_PER_DAY, 2),
        "streak_days_needed": STREAK_MAX_DAYS,
        "message": f"Mine {STREAK_MAX_DAYS} consecutive days to reach {round(current_mult + STREAK_MAX_DAYS * STREAK_BONUS_PER_DAY, 2)}x"
    }


def record_attestation_success(miner: str, device: dict, fingerprint_passed: bool = False, source_ip: str = None, signals: dict = None, fingerprint: dict = None, signing_pubkey: str = None, entropy_score: float = 0.0):
    now = int(time.time())
    # Miner-name platform hints — helps detect Apple Silicon / POWER8 when client doesn't send rich device info
    _device = dict(device or {})
    _miner_lower = miner.lower() if miner else ""
    if any(tag in _miner_lower for tag in ["mac-mini", "macbook", "imac", "-m1-", "-m2-", "-m3-", "-m4-", "apple"]):
        _device.setdefault("platform_system", "Darwin")
    if any(tag in _miner_lower for tag in ["power8", "ppc", "powerpc", "g4-", "g5-", "dual-g4"]):
        if not _device.get("machine"):
            _device["machine"] = "ppc64le" if "power8" in _miner_lower else "ppc"
    verified_device = derive_verified_device(_device, fingerprint if isinstance(fingerprint, dict) else {}, fingerprint_passed)
    with closing(sqlite3.connect(DB_PATH)) as conn:
        # Ensure signing_pubkey and fingerprint_checks_json columns exist (idempotent migrations)
        for col_stmt in [
            "ALTER TABLE miner_attest_recent ADD COLUMN signing_pubkey TEXT",
            "ALTER TABLE miner_attest_recent ADD COLUMN fingerprint_checks_json TEXT",
            "ALTER TABLE miner_attest_history ADD COLUMN fingerprint_checks_json TEXT",
        ]:
            try:
                conn.execute(col_stmt)
            except Exception:
                pass  # Column already exists or table doesn't exist yet

        # Extract per-check results from fingerprint dict for RIP-309 rotation.
        fp_checks_map = {}
        if isinstance(fingerprint, dict) and "checks" in fingerprint:
            for k, v in fingerprint["checks"].items():
                fp_checks_map[k] = bool(v.get("passed", False)) if isinstance(v, dict) else bool(v)
        # Also handle top-level flattened results if present
        for k in ["clock_drift", "cache_timing", "simd_identity", "thermal_drift", "instruction_jitter", "anti_emulation"]:
            if k in fingerprint:
                fp_checks_map[k] = bool(fingerprint[k])
        fingerprint_checks_json = json.dumps(fp_checks_map) if fp_checks_map else '{}'

        # FIX: Prevent attestation overwrite from degrading prior fingerprint status.
        # If the miner already has fingerprint_passed=1, a later failed attestation
        # should not downgrade it. We still update ts_ok to keep the attestation fresh.
        new_fp = 1 if fingerprint_passed else 0
        conn.execute("""
            INSERT INTO miner_attest_recent (miner, ts_ok, device_family, device_arch, entropy_score, fingerprint_passed, source_ip, signing_pubkey, fingerprint_checks_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(miner) DO UPDATE SET
                ts_ok = excluded.ts_ok,
                device_family = excluded.device_family,
                device_arch = excluded.device_arch,
                source_ip = excluded.source_ip,
                fingerprint_passed = MAX(miner_attest_recent.fingerprint_passed, excluded.fingerprint_passed),
                signing_pubkey = COALESCE(excluded.signing_pubkey, miner_attest_recent.signing_pubkey),
                fingerprint_checks_json = excluded.fingerprint_checks_json
        """, (miner, now, verified_device["device_family"], verified_device["device_arch"], entropy_score, new_fp, source_ip, signing_pubkey, fingerprint_checks_json))
        _ = append_fingerprint_snapshot(conn, miner, fingerprint if isinstance(fingerprint, dict) else {}, now)
        # C3 fix: Record attestation history for first_attest tracking
        conn.execute("""
            INSERT INTO miner_attest_history (miner, ts_ok, device_family, device_arch, entropy_score, fingerprint_passed, fingerprint_checks_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (miner, now, verified_device["device_family"], verified_device["device_arch"], entropy_score, new_fp, fingerprint_checks_json))
        conn.commit()

        # RIP-201: Record fleet immune system signals
        if HAVE_FLEET_IMMUNE:
            try:
                record_fleet_signals(conn, miner, device, signals or {},
                                     fingerprint, now, ip_address=source_ip)
            except Exception as _fe:
                print(f"[RIP-201] Fleet signal recording warning: {_fe}")
    # Auto-induct to Hall of Rust
    auto_induct_to_hall(miner, verified_device)


TEMPORAL_HISTORY_LIMIT = 10
TEMPORAL_DRIFT_BANDS = {
    "clock_drift_cv": (0.0005, 0.35),
    "thermal_variance": (0.05, 25.0),
    "jitter_cv": (0.0001, 0.50),
    "cache_hierarchy_ratio": (1.10, 20.0),
}


def ensure_fingerprint_history_table(conn):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS miner_fingerprint_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            miner TEXT NOT NULL,
            ts INTEGER NOT NULL,
            profile_json TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mfh_miner_ts ON miner_fingerprint_history(miner, ts DESC)")


def extract_temporal_profile(fingerprint: dict) -> dict:
    checks = (fingerprint or {}).get("checks", {}) if isinstance(fingerprint, dict) else {}

    def _check_data(name):
        item = checks.get(name, {})
        if isinstance(item, dict):
            data = item.get("data", {})
            return data if isinstance(data, dict) else {}
        return {}

    clock = _check_data("clock_drift")
    thermal = _check_data("thermal_entropy") or _check_data("thermal_drift")
    jitter = _check_data("instruction_jitter")
    cache = _check_data("cache_timing")

    # Prefer the keys the fingerprint producers (fingerprint_checks.py) actually
    # emit; keep the legacy names as fallbacks so older payloads still populate.
    # check_thermal_drift emits `drift_ratio` (not `variance`),
    # check_instruction_jitter emits `int_stdev`/`int_avg_ns` (not `cv`/`stddev_ns`),
    # check_cache_timing emits `l2_l1_ratio` (not `hierarchy_ratio`). Without this
    # three of the four TEMPORAL_DRIFT_BANDS read 0.0 for every real miner and are
    # silently skipped (validate_temporal_consistency scores <3-sample metrics 1.0),
    # collapsing the anti-spoofing detector onto clock_drift_cv alone. Mirrors the
    # primary/legacy handling already used for cache ratios at _detect_x86_evidence.
    int_avg = _attest_metric_float(jitter.get("int_avg_ns", 0.0))
    int_stdev = _attest_metric_float(jitter.get("int_stdev", 0.0))
    jitter_cv = jitter.get("cv", jitter.get("stddev_ns"))
    jitter_sent = jitter_cv
    if jitter_cv is None:
        jitter_cv = (int_stdev / int_avg) if int_avg > 0 else 0.0
        # Classify the derived ratio by its inputs. A bad int_avg_ns, or a
        # negative / non-finite int_stdev, is a bad measurement. A zero stdev
        # on a valid average is "unmeasured" like any other zero (coarse
        # timers can quantise it to 0).
        raw_avg = jitter.get("int_avg_ns")
        raw_sd = jitter.get("int_stdev")
        if raw_avg not in (None, "") and not _positive_finite_number(raw_avg):
            jitter_sent = raw_avg
        elif raw_sd not in (None, ""):
            sd = _attest_metric_float(raw_sd, default=None)
            jitter_sent = raw_sd if (sd is None or sd <= 0) else jitter_cv

    sent = {
        "clock_drift_cv": clock.get("cv"),
        "thermal_variance": thermal.get("drift_ratio", thermal.get("variance")),
        "jitter_cv": jitter_sent,
        "cache_hierarchy_ratio": cache.get("l2_l1_ratio", cache.get("hierarchy_ratio")),
    }
    profile = {
        "clock_drift_cv": _attest_metric_float(sent["clock_drift_cv"]),
        "thermal_variance": _attest_metric_float(sent["thermal_variance"]),
        "jitter_cv": _attest_metric_float(jitter_cv),
        "cache_hierarchy_ratio": _attest_metric_float(sent["cache_hierarchy_ratio"]),
    }
    # The stored values above collapse "not sent", "sent as 0" and "sent as
    # NaN / negative / garbage" into 0.0, so validate_temporal_consistency
    # could not tell them apart. Record the last two explicitly:
    #   invalid_metrics  NaN, inf, negative, non-numeric: no real producer
    #                    emits these, so they count against the miner.
    #   zero_metrics     an explicit 0. The shipped producers use 0 as their
    #                    own "could not compute" value and lab G4/G5 clients
    #                    send it today, so it is surfaced, not penalised.
    # A metric never sent appears in neither list. Keys are only present when
    # non-empty, so a fully measured honest profile is unchanged.
    invalid, zero = [], []
    for metric, raw in sorted(sent.items()):
        if raw in (None, ""):
            continue
        n = _attest_metric_float(raw, default=None)
        if n is None or n < 0:
            invalid.append(metric)
        elif n == 0:
            zero.append(metric)
    if invalid:
        profile["invalid_metrics"] = invalid
    if zero:
        profile["zero_metrics"] = zero
    return profile


def append_fingerprint_snapshot(conn, miner: str, fingerprint: dict, now: int) -> list:
    ensure_fingerprint_history_table(conn)
    profile = extract_temporal_profile(fingerprint)
    conn.execute(
        "INSERT INTO miner_fingerprint_history (miner, ts, profile_json) VALUES (?, ?, ?)",
        (miner, now, json.dumps(profile, separators=(",", ":"))),
    )
    conn.execute(
        """
        DELETE FROM miner_fingerprint_history
        WHERE miner = ? AND id NOT IN (
            SELECT id FROM miner_fingerprint_history
            WHERE miner = ?
            ORDER BY ts DESC, id DESC
            LIMIT ?
        )
        """,
        (miner, miner, TEMPORAL_HISTORY_LIMIT),
    )
    rows = conn.execute(
        "SELECT ts, profile_json FROM miner_fingerprint_history WHERE miner = ? ORDER BY ts ASC, id ASC",
        (miner,),
    ).fetchall()
    seq = []
    for ts, profile_json in rows:
        try:
            seq.append({"ts": int(ts), "profile": json.loads(profile_json or "{}")})
        except Exception:
            continue
    return seq


def fetch_miner_fingerprint_sequence(conn, miner: str) -> list:
    ensure_fingerprint_history_table(conn)
    rows = conn.execute(
        "SELECT ts, profile_json FROM miner_fingerprint_history WHERE miner = ? ORDER BY ts ASC, id ASC",
        (miner,),
    ).fetchall()
    out = []
    for ts, profile_json in rows:
        try:
            out.append({"ts": int(ts), "profile": json.loads(profile_json or "{}")})
        except Exception:
            continue
    return out


# === RIP-309d: operator clustering (observe only) ===
# Every other defence on this chain is per-miner, so a farm of N identities is
# N independent, individually cheap trust-building exercises. Clustering makes
# the OPERATOR the unit, which is the constraint the contributor-tenure panel
# insisted on: per-cluster, not per-account.
#
# Co-location is NOT evidence of fraud, and on this chain the largest cluster
# is an honest lab: seven machines behind one WAN address, a Cobalt Qube 3, a
# G5, a POWER8 and a Victus among them. Clustering alone would penalise the
# most genuine vintage fleet on the network first. So clustering is only half
# the mechanism. The half that discriminates is whether the members'
# measurement histories are INDEPENDENT.
#
# Real hardware of different vintages is wildly separated. Measured on that
# lab: Qube 0.0021, sophiacore 0.0762, Victus 0.1102, G5 0.1227 — a ~58x
# spread. A farm running one generator across many identities lands its
# members close together. Independence is what a forger cannot cheaply
# manufacture, because escaping it means modelling every fake machine
# separately while each one still has to stay self-consistent over time.
CLUSTER_INDEPENDENCE_METRIC = "clock_drift_cv"
CLUSTER_MIN_MEMBERS_TO_JUDGE = 3
CLUSTER_INDEPENDENT_SPREAD = 0.35
# Row cap per link query. Generous relative to the current fleet, and every
# truncation is logged, because a silently partial graph would make a farm
# look like several small unrelated operators.
CLUSTER_LINK_ROW_CAP = 200_000


def _union_find_groups(pairs, singletons=()):
    """Group ids transitively linked by any observed shared signal."""
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for a, b in pairs:
        union(a, b)
    for s in singletons:
        find(s)

    groups = {}
    for node in list(parent):
        groups.setdefault(find(node), set()).add(node)
    return [sorted(v) for v in groups.values()]


def build_operator_clusters(conn) -> list:
    """Cluster miners by SERVER-OBSERVED shared signals.

    Deliberately excludes anything the miner asserts about itself. `client_ip`
    is observed at request time by the node; hardware_id and mac_hash are
    payload-derived but are already load-bearing for hardware binding, so
    reusing them adds no new trust assumption.
    """
    pairs, seen = [], set()

    def _link_by(sql):
        groups = {}
        try:
            # Bounded read. Clustering wants the whole graph, but an
            # unbounded fetchall in the node is the UTXO-OOM class (#6627),
            # and these tables grow with every miner and every address they
            # have ever attested from. Truncation is logged rather than
            # silent: a partial graph splits one operator into several
            # clusters, which reads as MORE independent than reality, so a
            # caller must know the view was cut.
            rows = conn.execute(
                sql + " LIMIT ?", (CLUSTER_LINK_ROW_CAP + 1,)
            ).fetchall()  # fetchall-ok: already-paginated (LIMIT CLUSTER_LINK_ROW_CAP)
            if len(rows) > CLUSTER_LINK_ROW_CAP:
                rows = rows[:CLUSTER_LINK_ROW_CAP]
                app.logger.warning(
                    "[CLUSTER] link query truncated at %d rows; clustering is "
                    "incomplete and will understate operator size: %s",
                    CLUSTER_LINK_ROW_CAP, sql,
                )
        except sqlite3.Error:
            return
        for key, miner in rows:
            if key is None or miner is None:
                continue
            groups.setdefault(str(key), []).append(str(miner))
            seen.add(str(miner))
        for members in groups.values():
            first = members[0]
            for other in members[1:]:
                pairs.append((first, other))

    _link_by("SELECT client_ip, miner_id FROM ip_rate_limit")
    _link_by("SELECT hardware_id, bound_miner FROM hardware_bindings")
    _link_by("SELECT mac_hash, miner FROM miner_macs")
    return _union_find_groups(pairs, singletons=seen)


def cluster_independence(conn, members) -> dict:
    """Do these miners look like different machines, or one generator?

    Returns a verdict, never a penalty. `spread` is the coefficient of
    variation of the members' median measurement, so it asks whether the
    group's hardware differs from itself, not whether any member is genuine.

    KNOWN FALSE POSITIVE, and the reason this stays observe-only: an operator
    honestly running several IDENTICAL machines — five of the same SBC — looks
    correlated by construction. Low independence is a reason to look, never a
    reason to dock a reward on its own.
    """
    members = [m for m in (members or []) if m]
    verdict = {"members": len(members), "spread": None, "state": "unjudged",
               "medians": {}}
    if len(members) < CLUSTER_MIN_MEMBERS_TO_JUDGE:
        verdict["state"] = "too_small_to_judge"
        return verdict

    medians = {}
    for miner in members:
        values = []
        for sample in fetch_miner_fingerprint_sequence(conn, miner):
            try:
                v = float((sample.get("profile") or {}).get(
                    CLUSTER_INDEPENDENCE_METRIC, 0.0) or 0.0)
            except (TypeError, ValueError):
                continue
            if v > 0:
                values.append(v)
        if values:
            medians[miner] = statistics.median(values)

    verdict["medians"] = medians
    if len(medians) < CLUSTER_MIN_MEMBERS_TO_JUDGE:
        verdict["state"] = "insufficient_history"
        return verdict

    vals = list(medians.values())
    mean = sum(vals) / len(vals)
    spread = statistics.pstdev(vals) / mean if mean > 0 else 0.0
    verdict["spread"] = round(spread, 4)
    verdict["state"] = (
        "independent" if spread >= CLUSTER_INDEPENDENT_SPREAD else "correlated"
    )
    return verdict


# === RIP-309c: measurement freshness binding ===
# The attestation ENVELOPE is already fresh: /attest/submit requires a live
# server-issued challenge from /attest/challenge, single-use, 300s expiry. What
# is not bound is the measurement CONTENT. Nothing stops a client wrapping
# values measured once, long ago, in a nonce fetched a second ago — and the
# reference client does exactly that, measuring at startup and caching for the
# life of the process (miners/linux/rustchain_linux_miner.py: the re-measure is
# guarded by `not self.fingerprint_data`).
#
# The fix is to make the measurement DEPEND on the challenge. The client
# already holds the nonce before it would measure, so no protocol reordering is
# needed: derive the size of the timing workload from the nonce, and report
# what was run. A binding computed for a different nonce carries the wrong
# iteration count and is detectable by recomputation alone.
MEASUREMENT_WORKLOAD_MIN = 1000
MEASUREMENT_WORKLOAD_SPAN = 1000


def derive_measurement_workload(nonce: str) -> int:
    """Iterations the client must run this round, derived from the challenge.

    Deterministic and cheap on both sides: a 6502 or a 386 can take four hex
    digits and loop. The server recomputes it rather than trusting the client's
    claim, so a replayed binding built for last round's nonce does not match.
    """
    text = str(nonce or "")
    if len(text) < 4:
        return MEASUREMENT_WORKLOAD_MIN
    try:
        seed = int(text[:4], 16)
    except ValueError:
        seed = sum(ord(c) for c in text[:4])
    return MEASUREMENT_WORKLOAD_MIN + (seed % MEASUREMENT_WORKLOAD_SPAN)


def verify_measurement_binding(nonce: str, binding, expected_rate_ns=None,
                               rate_tolerance: float = 4.0) -> dict:
    """Check a measurement was produced for THIS challenge.

    Two independent checks:

    1. `iterations` must equal what this nonce implies. Exact, needs no
       hardware model, and is what kills replay: a binding built for another
       nonce carries another iteration count.
    2. If a per-iteration cost is known for this miner from its own history,
       the reported duration must be within `rate_tolerance` of it. This is
       what makes fabricating a duration expensive rather than free, and it is
       the same self-consistency argument as the temporal gate: the forger has
       to keep reproducing its own claimed hardware's speed.

    Returns a verdict dict; never raises on malformed input. `state` is
    "absent" when the client sent nothing, which during rollout is normal and
    must not be treated as failure.
    """
    if binding is None:
        return {"state": "absent", "ok": False, "reason": "no_binding"}
    if not isinstance(binding, dict):
        return {"state": "malformed", "ok": False, "reason": "binding_not_dict"}

    claimed_nonce = str(binding.get("nonce") or "")
    if claimed_nonce and claimed_nonce != str(nonce or ""):
        return {"state": "mismatch", "ok": False, "reason": "binding_nonce_mismatch"}

    expected_iterations = derive_measurement_workload(nonce)
    try:
        iterations = int(binding.get("iterations"))
    except (TypeError, ValueError):
        return {"state": "malformed", "ok": False, "reason": "iterations_not_int"}
    if iterations != expected_iterations:
        return {
            "state": "stale",
            "ok": False,
            "reason": f"workload_mismatch:expected={expected_iterations}:got={iterations}",
        }

    try:
        duration_ns = float(binding.get("duration_ns"))
    except (TypeError, ValueError, OverflowError):
        return {"state": "malformed", "ok": False, "reason": "duration_not_numeric"}
    # SYBIL-GUARD: NaN compares False with everything and inf divides to inf,
    # so both used to come back "bound".
    if not math.isfinite(duration_ns):
        return {"state": "malformed", "ok": False, "reason": "duration_not_finite"}
    if duration_ns <= 0:
        return {"state": "malformed", "ok": False, "reason": "duration_not_positive"}

    rate_ns = duration_ns / max(iterations, 1)
    verdict = {
        "state": "bound",
        "ok": True,
        "reason": "binding_ok",
        "iterations": iterations,
        "rate_ns": rate_ns,
    }
    if expected_rate_ns:
        try:
            expected = float(expected_rate_ns)
        except (TypeError, ValueError, OverflowError):
            expected = 0.0
        if not math.isfinite(expected):
            expected = 0.0
        if expected > 0:
            ratio = rate_ns / expected
            verdict["rate_ratio"] = ratio
            if ratio > rate_tolerance or ratio < (1.0 / rate_tolerance):
                verdict.update({
                    "state": "rate_implausible",
                    "ok": False,
                    "reason": f"rate_deviates:ratio={ratio:.3f}",
                })
    return verdict


# An identity with too little history to check is not trusted with the full
# antiquity premium, and is not punished either. Zero would re-implement a
# tenure gate at full strength and penalise honest newcomers; one would make a
# freshly minted identity the cheapest possible way to claim the premium, which
# is the exact behaviour the premium attracts. Half is a deliberate middle.
# NOTE: this fraction is a tokenomics knob, not a purely technical constant.
TEMPORAL_UNVERIFIED_BONUS_FRACTION = 0.5


_NO_PROBATION = object()


def apply_temporal_consistency_to_weight(
    hw_weight: float, temporal_review: dict, probation_status=_NO_PROBATION,
) -> float:
    """Gate the ANTIQUITY BONUS on the miner's consistency with its own history.

    Antiquity multipliers above 1.0 are the only thing worth forging on this
    chain, so they are the only thing this gates. Weight at or below baseline
    is returned untouched: a modern miner at 0.8x is unaffected, and no miner
    is ever pushed below the baseline every participant already earns. A false
    positive therefore costs a miner its bonus, never its participation.

        effective = 1.0 + (hw_weight - 1.0) * score

    `score` comes from validate_temporal_consistency, which measures a miner
    against ITS OWN past measurements rather than a population band. That is
    the point: a global band is satisfied forever by one in-range constant,
    while a self-history has to keep being reproduced. The two failure modes it
    already detects are exactly the two a forger falls into — `frozen_profile`
    (the same value replayed, rel_var < 0.01) and `noisy_profile` (an RNG with
    no physical model behind it, rel_var > 0.8).

    Not a tenure multiplier. Nothing here pays for age. History length only
    determines whether we have enough observations to CHECK a claim; the
    reward is for staying consistent, which a farm cannot mass-produce, because
    each identity must be self-consistent AND independent of the others at the
    same time. See finding-contributor-tenure-multiplier-rejected.

    SYBIL-GUARD (2026-09-24): the self-history check cannot judge a miner that
    HAS no history, and "insufficient_history" still paid half the premium (a
    fabricated G4 enrolled at 1.75x on its first POST). When the caller passes
    `probation_status`, the temporal-adjusted weight is run through
    sybil_guard.enrollment_weight: probation -> capped at PROBATION_WEIGHT_CAP
    (1.0, the floor this function already guarantees), needs_review -> 0 (the
    caller escrows it), graduated without a bound measurement -> capped,
    grandfathered -> unchanged. Omitting the argument keeps the old behaviour.
    """
    if probation_status is not _NO_PROBATION:
        adjusted = apply_temporal_consistency_to_weight(hw_weight, temporal_review)
        return sybil_guard.enrollment_weight(adjusted, probation_status)
    try:
        weight = float(hw_weight)
    except (TypeError, ValueError, OverflowError):
        return 0.0  # #8619: garbage weight fails closed, never passes through raw
    if not math.isfinite(weight) or weight < 0.0:
        return 0.0  # #8619: NaN / +-inf / negative are not weights
    if weight <= 1.0:
        return weight

    review = temporal_review if isinstance(temporal_review, dict) else {}
    if review.get("reason") == "insufficient_history":
        score = TEMPORAL_UNVERIFIED_BONUS_FRACTION
    else:
        try:
            score = float(review.get("score", 1.0))
        except (TypeError, ValueError):
            score = 1.0
    score = max(0.0, min(1.0, score))
    return 1.0 + (weight - 1.0) * score


def validate_temporal_consistency(sequence: list, current_profile: dict = None) -> dict:
    samples = list(sequence or [])
    if current_profile is not None:
        samples.append({"ts": int(time.time()), "profile": current_profile})

    # A metric SENT as NaN, inf, negative or garbage is not "could not
    # measure"; it is a bad measurement, and the `v > 0` filter below used to
    # drop it silently, letting a client pick which metrics it is judged on.
    # Any such sample in the retained history zeroes the antiquity bonus
    # (apply_temporal_consistency_to_weight never goes below baseline) and
    # raises review, regardless of history length. Metrics not sent are still
    # excluded, as before; explicit zeros are excluded too but now flagged.
    invalid_metrics, zero_metrics = set(), set()
    for s in samples:
        p = s.get("profile", {}) if isinstance(s, dict) else {}
        if not isinstance(p, dict):
            continue
        for key, bucket in (("invalid_metrics", invalid_metrics), ("zero_metrics", zero_metrics)):
            listed = p.get(key)
            if isinstance(listed, (list, tuple)):
                bucket.update(m for m in listed if m in TEMPORAL_DRIFT_BANDS)
    # Explicit zeros are surfaced as informational flags. They do not change
    # the score or raise review (see extract_temporal_profile for why).
    zero_flags = [f"zero_metric:{m}" for m in sorted(zero_metrics)]
    if invalid_metrics:
        return {
            "score": 0.0,
            "review_flag": True,
            "reason": "temporal_review_required",
            "flags": [f"invalid_metric:{m}" for m in sorted(invalid_metrics)] + zero_flags,
            "check_scores": {m: 0.0 for m in sorted(invalid_metrics)},
        }

    if len(samples) < 3:
        return {
            "score": 1.0,
            "review_flag": False,
            "reason": "insufficient_history",
            "flags": list(zero_flags),
            "check_scores": {},
        }

    flags = list(zero_flags)
    check_scores = {}
    for metric, (low, high) in TEMPORAL_DRIFT_BANDS.items():
        values = []
        for s in samples:
            p = s.get("profile", {}) if isinstance(s, dict) else {}
            if isinstance(p, dict):
                v = float(p.get(metric, 0.0) or 0.0)
                if v > 0:
                    values.append(v)

        if len(values) < 3:
            # Not enough samples to judge this metric. Excluded from the
            # average rather than scored 1.0.
            #
            # Scoring it a pass was the same mistake the rotating checks made:
            # "could not measure" is not "passed". It matters more here because
            # most miners populate only clock_drift, so three metrics returned
            # a free 1.0 and diluted the one real verdict. A fully replayed
            # constant profile scored 0.8 and a 2.5x miner kept 2.2 of it. With
            # the absent metrics excluded the same profile scores 0.2.
            #
            # It is also required for the vintage fleet to be judged honestly:
            # a 6502 genuinely cannot produce thermal_variance, and awarding it
            # a pass for that would hand every capability-limited miner three
            # free credits toward a premium.
            continue

        avg = sum(values) / len(values)
        spread = statistics.pstdev(values)
        rel_var = spread / max(abs(avg), 1e-9)

        score = 1.0
        if rel_var < 0.01:
            flags.append(f"frozen_profile:{metric}")
            score = min(score, 0.2)
        if rel_var > 0.8:
            flags.append(f"noisy_profile:{metric}")
            score = min(score, 0.3)
        if avg < low or avg > high:
            flags.append(f"drift_out_of_band:{metric}")
            score = min(score, 0.4)

        check_scores[metric] = score

    if not check_scores:
        # Nothing could be judged at all. Treat as unverified rather than
        # perfect, matching the rotating-check denominator: proving nothing is
        # not the same as passing everything.
        return {
            "score": 1.0,
            "review_flag": False,
            "reason": "insufficient_history",
            "flags": flags,
            "check_scores": {},
        }
    score = sum(check_scores.values()) / len(check_scores)
    review_flag = any(f.startswith("frozen_profile") or f.startswith("noisy_profile") or f.startswith("drift_out_of_band") for f in flags)
    return {
        "score": round(score, 4),
        "review_flag": review_flag,
        "reason": "temporal_review_required" if review_flag else "temporal_consistent",
        "flags": flags,
        "check_scores": check_scores,
    }
# =============================================================================
# FINGERPRINT VALIDATION (RIP-PoA Anti-Emulation)
# =============================================================================

KNOWN_VM_SIGNATURES = {
    # VMware
    "vmware", "vmw", "esxi", "vsphere",
    # VirtualBox
    "virtualbox", "vbox", "oracle vm",
    # QEMU/KVM/Proxmox
    "qemu", "kvm", "bochs", "proxmox", "pve",
    # Xen/Citrix
    "xen", "xenserver", "citrix",
    # Hyper-V
    "hyperv", "hyper-v", "microsoft virtual",
    # Parallels
    "parallels",
    # Virtual PC
    "virtual pc", "vpc",
    # Cloud providers
    "amazon ec2", "aws", "google compute", "gce", "azure", "digitalocean", "linode", "vultr",
    # IBM
    "ibm systemz", "ibm z", "pr/sm", "z/vm", "powervm", "ibm lpar",
    # Dell
    "dell emc", "vxrail",
    # Mac emulators
    "sheepshaver", "basilisk", "pearpc", "qemu-system-ppc", "mini vmac",
    # Amiga/Atari emulators
    "fs-uae", "winuae", "uae", "hatari", "steem",
    # Containers
    "docker", "podman", "lxc", "lxd", "containerd", "crio",
    # Other
    "bhyve", "openvz", "virtuozzo", "systemd-nspawn",
}

def validate_fingerprint_data(
    fingerprint: dict, claimed_device: dict = None,
) -> tuple:
    """
    Server-side validation of miner fingerprint check results.
    Returns: (passed: bool, reason: str)

    HARDENED 2026-02-02: No longer trusts client-reported pass/fail alone.
    Requires raw data for critical checks and cross-validates device claims.

    Handles BOTH formats:
    - New Python format: {"checks": {"clock_drift": {"passed": true, "data": {...}}}}
    - C miner format: {"checks": {"clock_drift": true}}
    
    FIX #1147: Added defensive type checking for all nested access to prevent crashes
    from malformed payloads.
    """
    if not fingerprint:
        # FIX #305: Missing fingerprint data is a validation failure
        return False, "no_fingerprint_data"
    if not isinstance(fingerprint, dict):
        return False, "fingerprint_not_dict"

    checks = _fingerprint_checks_map(fingerprint)
    claimed_device = claimed_device if isinstance(claimed_device, dict) else {}

    # RIP-309b: classify the device BEFORE bailing on an empty checks map.
    # The flat vintage C miners (miners/apple2, miners/i386) send device-native
    # measurements at top level and no `checks` map at all, so an early return
    # here scored the honest Apple II and 386 fleet at zero. A limited claim is
    # only honoured when nothing in the payload contradicts it.
    _claimed_arch_early = (claimed_device.get("device_arch")
                           or claimed_device.get("arch", "")) if claimed_device else ""
    _claimed_arch_early = str(_claimed_arch_early).lower()
    _is_limited_claim = (
        _claimed_arch_early in MICRO_LIMITED_ARCHES
        or _claimed_arch_early in CONSOLE_BRIDGE_ARCHES
        or (isinstance(fingerprint, dict)
            and fingerprint.get("bridge_type") == "pico_serial")
    )
    if _is_limited_claim:
        _veto = _capability_contradiction(claimed_device, fingerprint)
        if _veto:
            return False, f"capability_claim_contradicted:{_veto}"

    # FIX #305: Reject empty fingerprint payloads (e.g. fingerprint={} or checks={})
    if not checks:
        # A standalone micro with no checks map may still attest on at least
        # two device-native measurements. Fewer than two is not evidence.
        if _is_limited_claim:
            _native = _micro_native_evidence_count(fingerprint)
            if _native >= 2:
                return True, f"micro_native_evidence:{_native}"
            return False, "micro_insufficient_native_evidence"
        return False, "empty_fingerprint_checks"

    # FIX #305: Require at least anti_emulation and clock_drift evidence
    # FIX 2026-02-28: PowerPC/legacy miners may not support clock_drift
    # (time.perf_counter_ns requires Python 3.7+, old Macs run Python 2.x)
    # For known vintage architectures, relax clock_drift if anti_emulation passes.
    # FIX #1147: Defensive type checking for claimed_arch_lower
    claimed_arch = (claimed_device.get("device_arch") or
                   claimed_device.get("arch", "modern"))
    if not isinstance(claimed_arch, str):
        claimed_arch = "modern"
    claimed_arch_lower = claimed_arch.lower()
    vintage_relaxed_archs = {"g4", "g5", "g3", "powerpc", "power macintosh",
                             "powerpc g4", "powerpc g5", "powerpc g3",
                             "power8", "power9", "68k", "m68k"}
    # RIP-304: Console miners via Pico bridge have their own fingerprint checks
    console_archs = {"nes_6502", "snes_65c816", "n64_mips", "gba_arm7",
                     "genesis_68000", "sms_z80", "saturn_sh2",
                     "gameboy_z80", "gameboy_color_z80", "ps1_mips",
                     "6502", "65c816", "z80", "sh2"}
    # 386/486 predate RDTSC, so they cannot measure clock drift at all. That
    # is a structural property of the silicon, not a per-call-site policy, so
    # it is handled here for every consumer rather than behind a flag one
    # caller happened to set. RIP-309b replaced the old
    # allow_tscless_x86_reward parameter, which relaxed the same rule for the
    # reward path only and left the other validator consumers disagreeing
    # about the same hardware.
    is_vintage = claimed_arch_lower in vintage_relaxed_archs or (
        claimed_arch_lower in {"386", "486"}
    )
    # The console relaxation drops clock_drift from the required set, so keying
    # it off the claimed arch string alone meant one word in the request body
    # skipped a required hardware check: the same payload with no clock_drift
    # at all returned missing_required_check:clock_drift as "modern" and valid
    # as "nes_6502". Require the RIP-304 bridge shape the honest Pico client
    # actually sends before relaxing anything.
    is_console = (
        claimed_arch_lower in console_archs
        and _console_bridge_evidence(claimed_device, fingerprint)
    )

    # RIP-304: Console miners use Pico bridge fingerprinting (ctrl_port_timing
    # replaces clock_drift; anti_emulation still required via timing CV)
    # FIX #1147: Ensure bridge_type is a string
    bridge_type = fingerprint.get("bridge_type", "")
    if not isinstance(bridge_type, str):
        bridge_type = ""
    if is_console or bridge_type == "pico_serial":
        # Console: accept ctrl_port_timing OR anti_emulation
        # Pico bridge provides its own set of checks
        has_ctrl_timing = "ctrl_port_timing" in checks
        has_anti_emu = "anti_emulation" in checks
        if has_ctrl_timing or has_anti_emu:
            required_checks = [k for k in ["ctrl_port_timing", "anti_emulation"] if k in checks]
            print(f"[FINGERPRINT] Console arch {claimed_arch_lower} (bridge={bridge_type}) - using Pico bridge checks")
        else:
            return False, "console_no_bridge_checks"
    elif is_vintage:
        # Vintage: only anti_emulation is strictly required
        required_checks = ["anti_emulation"]
        print(f"[FINGERPRINT] Vintage arch {claimed_arch_lower} - relaxed clock_drift requirement")
    else:
        required_checks = ["anti_emulation", "clock_drift"]

    for check_name in required_checks:
        if check_name not in checks:
            return False, f"missing_required_check:{check_name}"
        check_entry = checks[check_name]
        # Bool-only checks (C miner compat) are OK - validated in phase checks below
        # But dict checks MUST have a "data" field with actual content
        if isinstance(check_entry, dict) and not check_entry.get("data"):
            return False, f"empty_check_data:{check_name}"
        # SECURITY(#8078): a bare-bool `True` check (no `data` object at all)
        # is treated as UNMEASURED rather than as a pass. A VM that simply
        # asserts `True` for every check has zero measurements; letting that
        # pass makes the anti-emulation gate decorative. The phase checks
        # below (L4778+, L4816+) keep the bool-false path that rejects
        # obvious failures — this block only catches the missing-data case.
        # Limited-arch claims (Apple II, 386, console/Pico bridge) are
        # exempt because they structurally cannot produce measurements.
        if (
            isinstance(check_entry, bool)
            and check_entry is True
            and not _is_limited_claim
        ):
            return False, f"check_unmeasured:{check_name}"

    # If vintage and clock_drift IS present, its raw metrics are still
    # validated. A plain unavailable/failed result is soft only for the
    # pre-RDTSC 386/486 reward path.

    def get_check_status(check_data):
        """Handle both bool and dict formats for check results"""
        if check_data is None:
            return True, {}
        if isinstance(check_data, bool):
            return check_data, {}
        if isinstance(check_data, dict):
            return check_data.get("passed", True), check_data.get("data", {})
        return True, {}

    # ── PHASE 1: Require raw data, not just booleans ──
    # If fingerprint has checks, at least anti_emulation and clock_drift
    # must include raw data fields. A simple {"passed": true} is insufficient.

    anti_emu_check = checks.get("anti_emulation")
    clock_check = checks.get("clock_drift")

    # Anti-emulation: MUST have raw data if present
    if isinstance(anti_emu_check, dict):
        anti_emu_data = anti_emu_check.get("data", {})
        if not isinstance(anti_emu_data, dict):
            anti_emu_data = {}
        # Require evidence of actual checks being performed
        # `emulator_indicators` is what the Pico console bridge emits, and its
        # absence from this list rejected the entire console fleet with
        # anti_emulation_no_evidence: they were supplying evidence, under a
        # name nobody had whitelisted. Same shape as the flat micro clients
        # dying on an empty checks map.
        has_evidence = (
            "vm_indicators" in anti_emu_data or
            "emulator_indicators" in anti_emu_data or
            "dmesg_scanned" in anti_emu_data or
            "paths_checked" in anti_emu_data or
            "cpuinfo_flags" in anti_emu_data or
            isinstance(anti_emu_data.get("vm_indicators"), list)
        )
        if not has_evidence and anti_emu_check.get("passed") == True:
            print(f"[FINGERPRINT] REJECT: anti_emulation claims pass but has no raw evidence")
            return False, "anti_emulation_no_evidence"

        # Read the EVIDENCE, not the client's verdict.
        #
        # This branch used to fire only when the client volunteered
        # `passed == False`, so the server held the string "qemu" in
        # vm_indicators and never looked at it unless the VM had already
        # confessed. Three payloads were accepted:
        #
        #   {"passed": true,  "data": {"vm_indicators": ["qemu"]}}   accepted
        #   {"passed": true,  "data": {"is_likely_vm": true}}        accepted
        #   {                 "data": {"vm_indicators": ["qemu"]}}   accepted
        #
        # and the only one rejected was the honest VM that reported
        # `passed: false`. The control fired exclusively on truthful clients.
        #
        # Safe for real hardware: fingerprint_checks.py emits
        # `vm_indicators: []` on a clean machine, so an empty list, a missing
        # key and a false is_likely_vm all still pass.
        vm_indicators = anti_emu_data.get("vm_indicators")
        if not isinstance(vm_indicators, (list, tuple)):
            vm_indicators = None
        # Consoles report under their own key; read it here too, or accepting
        # emulator_indicators as evidence above would hand the console fleet
        # the exact free pass this block exists to close.
        emu_indicators = anti_emu_data.get("emulator_indicators")
        if not isinstance(emu_indicators, (list, tuple)):
            emu_indicators = None
        reported = list(vm_indicators or []) + list(emu_indicators or [])
        if reported:
            return False, f"vm_detected:{reported}"
        if anti_emu_data.get("is_likely_vm") is True:
            return False, "vm_detected:is_likely_vm"

        # `is not True` rather than `== False`: omitting the key entirely used
        # to skip both branches and sail through.
        if anti_emu_check.get("passed") is not True:
            return False, f"vm_detected:no_pass_verdict:{anti_emu_data.get('vm_indicators', [])}"
    elif isinstance(anti_emu_check, bool):
        # C miner simple bool - accept for now but flag for reduced weight
        if not anti_emu_check:
            return False, "anti_emulation_failed_bool"

    # Clock drift: MUST have statistical data if present
    if isinstance(clock_check, dict):
        clock_data = clock_check.get("data", {})
        if not isinstance(clock_data, dict):
            clock_data = {}
        if "cv" in clock_data and not _attest_metric_is_valid(clock_data.get("cv")):
            return False, "clock_drift_invalid_metric:cv"
        if "samples" in clock_data and not _attest_metric_is_valid(clock_data.get("samples")):
            return False, "clock_drift_invalid_metric:samples"
        cv = _attest_metric_float(clock_data.get("cv", 0))
        samples = _attest_metric_float(clock_data.get("samples", 0))

        # Require meaningful sample count
        if clock_check.get("passed") == True and samples == 0 and cv == 0:
            print(f"[FINGERPRINT] REJECT: clock_drift claims pass but no samples/cv")
            return False, "clock_drift_no_evidence"

        # cv == 0 is perfectly uniform timing, the strongest VM/emulator
        # signal, so it must not be exempt from the floor. A missing, null or
        # empty cv is treated the same way: no measured variance is not
        # evidence of real hardware. Only the pre-RDTSC 386/486 path, which
        # declares clock_drift as not passed, is allowed to omit it.
        tscless_unmeasured = (
            claimed_arch_lower in {"386", "486"}
            and clock_check.get("passed") is not True
        )
        if not tscless_unmeasured:
            problem = _timing_evidence_problem(clock_data)
            if problem == "cv":
                return False, "timing_too_uniform"
            if problem == "samples":
                return False, "clock_drift_insufficient_samples"

        if (
            clock_check.get("passed") == False
            and claimed_arch_lower not in {"386", "486"}
        ):
            return False, f"clock_drift_failed:{clock_data.get('fail_reason', 'unknown')}"

        # Cross-validate: vintage hardware should have MORE drift
        claimed_arch = (claimed_device.get("device_arch") or
                       claimed_device.get("arch", "modern")).lower()
        vintage_archs = {"g4", "g5", "g3", "powerpc", "power macintosh", "68k", "m68k"}
        if claimed_arch in vintage_archs and 0 < cv < 0.005:
            print(f"[FINGERPRINT] SUSPICIOUS: claims {claimed_arch} but cv={cv:.6f} is too stable for vintage")
            return False, f"vintage_timing_too_stable:cv={cv}"
    elif isinstance(clock_check, bool):
        if not clock_check and claimed_arch_lower not in {"386", "486"}:
            return False, "clock_drift_failed_bool"

    # Console/Pico controller-port timing is the console path's clock_drift.
    # It used to be required only to exist, so cv 0, NaN or -1 with zero
    # samples was accepted. Hold it to the same floor. A bare bool carries no
    # measurement; the Pico bridge client always sends a data object.
    if "ctrl_port_timing" in checks:
        ctrl_check = checks.get("ctrl_port_timing")
        if not isinstance(ctrl_check, dict) or not isinstance(ctrl_check.get("data"), dict):
            return False, "ctrl_port_timing_unmeasured"
        problem = _timing_evidence_problem(ctrl_check["data"])
        if problem == "cv":
            return False, "ctrl_port_timing_too_uniform"
        if problem == "samples":
            return False, "ctrl_port_timing_insufficient_samples"
        if ctrl_check.get("passed") is False:
            return False, "ctrl_port_timing_failed"

    # ── PHASE 2: Cross-validate device claims against fingerprint ──
    # FIX #1147: Defensive type checking for claimed_arch
    claimed_arch = claimed_device.get("device_arch") or claimed_device.get("arch", "modern")
    if not isinstance(claimed_arch, str):
        claimed_arch = "modern"
    claimed_arch = claimed_arch.lower()

    # If claiming PowerPC, check for x86-specific signals in fingerprint
    if claimed_arch in POWERPC_ARCHES:
        # FIX #1147: Check for x86 SIMD features on PowerPC claims (defensive type checking)
        simd_check = checks.get("simd_identity")
        if isinstance(simd_check, dict):
            simd_data = simd_check.get("data", {})
            if not isinstance(simd_data, dict):
                simd_data = {}
            x86_features = simd_data.get("x86_features", [])
            if not isinstance(x86_features, list):
                x86_features = []
            if x86_features:
                print(f"[FINGERPRINT] REJECT: claims {claimed_arch} but has x86 SIMD: {x86_features}")
                return False, f"arch_mismatch:claims_{claimed_arch}_has_x86_simd"
        if not _powerpc_cpu_brand_matches(claimed_device):
            print(f"[FINGERPRINT] REJECT: claims {claimed_arch} but CPU brand does not match PowerPC")
            return False, f"cpu_brand_mismatch:claims_{claimed_arch}"

        if not _has_powerpc_simd_evidence(fingerprint):
            print(f"[FINGERPRINT] REJECT: claims {claimed_arch} but lacks PowerPC SIMD evidence")
            return False, f"missing_powerpc_simd:{claimed_arch}"

        if not _has_powerpc_cache_profile(fingerprint):
            _cd = _fingerprint_check_data(fingerprint, "cache_timing")

            # An uninformative measurement is not evidence of a lie. Reaching
            # this line means _has_powerpc_simd_evidence already passed, so
            # AltiVec/VSX has proven the architecture and the cache profile is
            # corroboration. When the reported hierarchy is physically
            # impossible (L2 faster than L1) the client measured interpreter
            # overhead rather than cache. The live Power Mac G5 reports
            # l2_l1=0.801 and was rejected on EVERY attestation for it.
            if _cache_measurement_is_degenerate(_cd):
                print(f"[FINGERPRINT] {claimed_arch}: cache hierarchy unmeasurable "
                      f"(l2_l1={_cd.get('l2_l1_ratio')!r}, L2 cannot outrun L1) - "
                      f"treating as unmeasured, PowerPC SIMD already verified")
            else:
                print(f"[FINGERPRINT] REJECT: claims {claimed_arch} but lacks PowerPC cache profile "
                      f"(l2_l1={_cd.get('l2_l1_ratio')!r} l3_l2={_cd.get('l3_l2_ratio')!r} "
                      f"hierarchy={_cd.get('hierarchy_ratio')!r} arch={_cd.get('arch')!r} "
                      f"keys={sorted(_cd)[:8]})")
                return False, f"missing_powerpc_cache_profile:{claimed_arch}"

    # ── PHASE 3: ROM fingerprint (retro platforms) ──
    rom_passed, rom_data = get_check_status(checks.get("rom_fingerprint"))
    if not isinstance(rom_data, dict):
        rom_data = {}
    if rom_passed == False:
        return False, f"rom_check_failed:{rom_data.get('fail_reason', 'unknown')}"
    if rom_data.get("emulator_detected"):
        return False, f"known_emulator_rom:{rom_data.get('detection_details', [])}"

    # ── PHASE 4: Overall check with hard/soft distinction ──
    if fingerprint.get("all_passed") == False:
        SOFT_CHECKS = {"cache_timing"}
        # FIX 2026-02-28: For vintage archs, clock_drift is soft (may not be available)
        if is_vintage:
            SOFT_CHECKS = SOFT_CHECKS | {"clock_drift"}
        failed_checks = []
        for k, v in checks.items():
            passed, _ = get_check_status(v)
            if not passed:
                failed_checks.append(k)
        hard_failures = [c for c in failed_checks if c not in SOFT_CHECKS]
        if hard_failures:
            return False, f"checks_failed:{hard_failures}"
        print(f"[FINGERPRINT] Soft check failures only (OK): {failed_checks}")
        return True, f"soft_checks_warn:{failed_checks}"

    return True, "valid"



# ── IP Rate Limiting for Attestations (Security Hardening 2026-02-02) ──
# -- IP Rate Limiting for Attestations (SQLite-backed, gunicorn-safe) --
ATTEST_IP_LIMIT = 15      # Max unique miners per IP per hour
ATTEST_IP_WINDOW = 3600  # 1 hour window
ATTEST_CHALLENGE_IP_LIMIT = int(os.environ.get("ATTEST_CHALLENGE_IP_LIMIT", "10"))
ATTEST_CHALLENGE_IP_WINDOW = int(os.environ.get("ATTEST_CHALLENGE_IP_WINDOW", "60"))
API_MINERS_RATE_LIMIT = 100
API_MINERS_RATE_WINDOW = 60


def check_challenge_rate_limit(client_ip):
    """Rate limit challenge issuance before allocating a nonce row."""
    now = int(time.time())
    window = max(1, int(ATTEST_CHALLENGE_IP_WINDOW))
    limit = max(1, int(ATTEST_CHALLENGE_IP_LIMIT))
    window_start = now - (now % window)
    cutoff = now - window

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("BEGIN IMMEDIATE")
        attest_ensure_tables(conn)
        conn.execute(
            "DELETE FROM attest_challenge_rate_limit WHERE window_start < ?",
            (cutoff,),
        )
        row = conn.execute(
            """
            SELECT window_start, request_count
            FROM attest_challenge_rate_limit
            WHERE client_ip = ?
            """,
            (client_ip,),
        ).fetchone()
        if row and int(row[0]) == window_start:
            count = int(row[1]) + 1
            conn.execute(
                """
                UPDATE attest_challenge_rate_limit
                SET request_count = ?
                WHERE client_ip = ?
                """,
                (count, client_ip),
            )
        else:
            count = 1
            conn.execute(
                """
                INSERT OR REPLACE INTO attest_challenge_rate_limit
                    (client_ip, window_start, request_count)
                VALUES (?, ?, ?)
                """,
                (client_ip, window_start, count),
            )
        conn.commit()

    if count > limit:
        print(f"[RATE_LIMIT] challenge IP {client_ip} has {count} requests in {window}s (limit {limit})")
        return False, f"challenge_rate_limit:{count}_requests_from_same_ip"
    return True, "ok"


def check_ip_rate_limit(client_ip, miner_id):
    """Rate limit attestations per source IP using SQLite (shared across workers)."""
    now = int(time.time())
    cutoff = now - ATTEST_IP_WINDOW
    
    with closing(sqlite3.connect(DB_PATH)) as conn:
        conn.execute("DELETE FROM ip_rate_limit WHERE ts < ?", (cutoff,))
        conn.execute(
            "INSERT OR REPLACE INTO ip_rate_limit (client_ip, miner_id, ts) VALUES (?, ?, ?)",
            (client_ip, miner_id, now)
        )
        row = conn.execute(
            "SELECT COUNT(DISTINCT miner_id) FROM ip_rate_limit WHERE client_ip = ? AND ts >= ?",
            (client_ip, cutoff)
        ).fetchone()
        unique_count = row[0] if row else 0
        
        if unique_count > ATTEST_IP_LIMIT:
            print(f"[RATE_LIMIT] IP {client_ip} has {unique_count} unique miners (limit {ATTEST_IP_LIMIT})")
            return False, f"ip_rate_limit:{unique_count}_miners_from_same_ip"
        conn.commit()
    
    return True, "ok"


def check_api_miners_rate_limit(client_ip, now_ts=None):
    """Rate limit public miner enumeration by source IP using SQLite."""
    now = int(time.time()) if now_ts is None else int(now_ts)
    cutoff = now - API_MINERS_RATE_WINDOW

    with sqlite3.connect(DB_PATH, timeout=3) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS api_miners_rate_limit (
                client_ip TEXT NOT NULL,
                ts INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_api_miners_rate_limit_ip_ts "
            "ON api_miners_rate_limit(client_ip, ts)"
        )
        conn.execute("DELETE FROM api_miners_rate_limit WHERE ts < ?", (cutoff,))

        current_count = conn.execute(
            "SELECT COUNT(*) FROM api_miners_rate_limit WHERE client_ip = ? AND ts >= ?",
            (client_ip, cutoff),
        ).fetchone()[0]

        if current_count >= API_MINERS_RATE_LIMIT:
            oldest = conn.execute(
                "SELECT MIN(ts) FROM api_miners_rate_limit WHERE client_ip = ? AND ts >= ?",
                (client_ip, cutoff),
            ).fetchone()[0]
            retry_after = max(1, (oldest + API_MINERS_RATE_WINDOW) - now) if oldest else API_MINERS_RATE_WINDOW
            return False, {
                "limit": API_MINERS_RATE_LIMIT,
                "remaining": 0,
                "reset": now + retry_after,
                "retry_after": retry_after,
            }

        conn.execute(
            "INSERT INTO api_miners_rate_limit (client_ip, ts) VALUES (?, ?)",
            (client_ip, now),
        )
        conn.commit()

    remaining = max(0, API_MINERS_RATE_LIMIT - current_count - 1)
    return True, {
        "limit": API_MINERS_RATE_LIMIT,
        "remaining": remaining,
        "reset": now + API_MINERS_RATE_WINDOW,
        "retry_after": 0,
    }


def add_rate_limit_headers(response, info):
    """Attach standard rate-limit metadata to a Flask response."""
    response.headers["X-RateLimit-Limit"] = str(info["limit"])
    response.headers["X-RateLimit-Remaining"] = str(info["remaining"])
    response.headers["X-RateLimit-Reset"] = str(info["reset"])
    if info.get("retry_after"):
        response.headers["Retry-After"] = str(info["retry_after"])
    return response


def check_vm_signatures_server_side(device: dict, signals: dict) -> tuple:
    """Server-side VM detection from device/signal data."""
    indicators = []

    raw_hostname = signals.get("hostname")
    hostname = (raw_hostname if isinstance(raw_hostname, str) else "").lower()
    for sig in KNOWN_VM_SIGNATURES:
        if sig in hostname:
            indicators.append(f"hostname:{sig}")

    raw_cpu = device.get("cpu")
    cpu = (raw_cpu if isinstance(raw_cpu, str) else "").lower()
    for sig in KNOWN_VM_SIGNATURES:
        if sig in cpu:
            indicators.append(f"cpu:{sig}")

    # Cross-validate machine vs claimed arch — catch arch spoofing
    machine = str(device.get("machine") or "").lower()
    claimed_arch = str(device.get("arch") or device.get("device_arch") or "").lower()
    if machine in ("aarch64", "arm64", "armv7l", "armv6l") and claimed_arch in ("modern", "x86_64", "x86", "core2", "nehalem", "sandybridge"):
        # ARM spoofing is handled by derive_verified_device() — log but don't zero rewards
        print(f"[VM_CHECK] arch_spoof: machine={machine}, claimed={claimed_arch} (ARM rate applied via derive_verified_device)")

    if indicators:
        return False, f"server_vm_check:{indicators}"
    return True, "clean"


def check_enrollment_requirements(miner: str) -> tuple:
    """Check if miner meets enrollment requirements including fingerprint validation."""
    with sqlite3.connect(DB_PATH) as conn:
        if ENROLL_REQUIRE_TICKET:
            # RIP-PoA: Also fetch fingerprint_passed status
            row = conn.execute("SELECT ts_ok, fingerprint_passed FROM miner_attest_recent WHERE miner = ?", (miner,)).fetchone()
            if not row:
                return False, {"error": "no_recent_attestation", "ttl_s": ENROLL_TICKET_TTL_S}
            if (int(time.time()) - row[0]) > ENROLL_TICKET_TTL_S:
                return False, {"error": "attestation_expired", "ttl_s": ENROLL_TICKET_TTL_S}
            
            # RIP-PoA Phase 2: Check fingerprint passed (returns status for weight calculation)
            fingerprint_passed = row[1] if len(row) > 1 else 1  # Default to passed for legacy
            if not fingerprint_passed:
                # Don't reject - but flag for zero weight
                return True, {"ok": True, "fingerprint_failed": True, "reason": "vm_or_emulator_detected"}
        if ENROLL_REQUIRE_MAC:
            row = conn.execute(
                "SELECT COUNT(*) as c FROM miner_macs WHERE miner = ? AND last_ts >= ?",
                (miner, int(time.time()) - 86400)
            ).fetchone()
            unique_count = row[0] if row else 0
            if unique_count == 0:
                return False, {"error": "mac_required", "hint": "Submit attestation with signals.macs"}
            if unique_count > MAC_MAX_UNIQUE_PER_DAY:
                return False, {"error": "mac_churn", "unique_24h": unique_count, "limit": MAC_MAX_UNIQUE_PER_DAY}
    return True, {"ok": True}

# RIP-0147a: VM-OUI Denylist (warn mode)
# Process-local counters
MET_MAC_OUI_SEEN = {}
MET_MAC_OUI_DENIED = {}

# RIP-0149: Enrollment counters
ENROLL_OK = 0
ENROLL_REJ = {}

def _mac_oui(mac: str) -> str:
    """Extract first 6 hex chars (OUI) from MAC"""
    norm = _norm_mac(mac)
    if len(norm) < 6: return ""
    return norm[:6]

def _oui_vendor(oui: str) -> Optional[str]:
    """Check if OUI is denied (VM vendor)"""
    with closing(sqlite3.connect(DB_PATH)) as conn:
        row = conn.execute("SELECT vendor, enforce FROM oui_deny WHERE oui = ?", (oui,)).fetchone()
        if row:
            return row[0], row[1]
    return None

def _check_oui_gate(macs: list) -> Tuple[bool, dict]:
    """Check MACs against VM-OUI denylist"""
    for mac in (macs or []):
        oui = _mac_oui(str(mac))
        if not oui: continue

        # Track seen
        MET_MAC_OUI_SEEN[oui] = MET_MAC_OUI_SEEN.get(oui, 0) + 1

        vendor_info = _oui_vendor(oui)
        if vendor_info:
            vendor, enforce = vendor_info
            MET_MAC_OUI_DENIED[oui] = MET_MAC_OUI_DENIED.get(oui, 0) + 1

            if enforce == 1:
                return False, {"error": "vm_oui_denied", "oui": oui, "vendor": vendor}
            else:
                # Warn mode only
                logging.warning(json.dumps({
                    "ts": int(time.time()),
                    "lvl": "WARN",
                    "msg": "VM OUI detected (warn mode)",
                    "oui": oui,
                    "vendor": vendor,
                    "mac": mac
                }, separators=(",", ":")))

    return True, {}

# sr25519 signature verification
try:
    from py_sr25519 import verify as sr25519_verify
    SR25519_AVAILABLE = True
except ImportError:
    SR25519_AVAILABLE = False

def verify_sr25519_signature(message: bytes, signature: bytes, pubkey: bytes) -> bool:
    """Verify sr25519 signature - PRODUCTION ONLY (no mock fallback)"""
    if not SR25519_AVAILABLE:
        raise RuntimeError("SR25519 library not available - cannot verify signatures in production")
    try:
        return sr25519_verify(signature, message, pubkey)
    except Exception as e:
        logging.warning(f"Signature verification failed: {e}")
        return False

def hex_to_bytes(h):
    """Convert hex string to bytes"""
    return binascii.unhexlify(h.encode("ascii") if isinstance(h, str) else h)

def bytes_to_hex(b):
    """Convert bytes to hex string"""
    return binascii.hexlify(b).decode("ascii")

def canonical_header_bytes(header_obj):
    """Deterministic canonicalization of header for signing.
    IMPORTANT: This must match client-side preimage rules."""
    s = json.dumps(header_obj, sort_keys=True, separators=(",",":")).encode("utf-8")
    # Sign/verify over BLAKE2b-256(header_json)
    return blake2b(s, digest_size=32).digest()

def slot_to_epoch(slot):
    """Convert slot number to epoch"""
    return int(slot) // max(EPOCH_SLOTS, 1)

def current_slot():
    """Get current slot number"""
    return (int(time.time()) - GENESIS_TIMESTAMP) // BLOCK_TIME

# Canonical /api/v1/* read API — binds the explorer/client read paths that
# previously fell through to nginx 404 (#7251/#7252/#7297-#7307).
#
# This MUST sit below current_slot()/slot_to_epoch(): the register call passes
# them by value. It used to live near the other blueprint registrations
# (~line 1600), where both names were still undefined at import time, so the
# call raised NameError, the bare except printed one line to stdout, and the
# node came up with no /api/v1 at all — under gunicorn (wsgi.py imports this
# module; nothing below `if __name__ == "__main__"` ever runs there) as much as
# under direct execution. Failure here is now logged with a traceback so it
# cannot hide again.
try:
    from api_v1 import register_api_v1
    register_api_v1(
        app,
        db_path=DB_PATH,
        current_slot=current_slot,
        slot_to_epoch=slot_to_epoch,
        app_version=APP_VERSION,
        app_start_ts=APP_START_TS,
        per_epoch_rtc=PER_EPOCH_RTC,
        epoch_slots=EPOCH_SLOTS,
        total_supply_rtc=TOTAL_SUPPLY_RTC,
    )
    print("[api/v1] Canonical read API registered")
except Exception as e:
    import logging as _api_v1_logging
    import traceback as _api_v1_traceback
    _api_v1_logging.getLogger("rustchain.api_v1").exception(
        "[api/v1] FAILED to register canonical read API; every /api/v1/* "
        "path will 404 until this is fixed: %s", e)
    print(f"[api/v1] FAILED to register canonical read API: {e!r}", file=sys.stderr)
    _api_v1_traceback.print_exc()
    # Fail closed: a swallowed registration error is how /api/v1 404'd
    # silently in prod. The failure is deterministic, so it surfaces on the
    # first restart after a deploy instead of hiding indefinitely.
    raise

def _record_unsettled_epoch(cursor, conn, epoch, reason):
    """Leave a trace when an epoch is processed but pays nobody.

    Both no-payout paths below used to `return` silently, writing nothing.
    That is how epochs 91-174 came to have no `epoch_state` row *at all* -
    not `settled = 0`, absent - and why an 84-day settlement outage
    (2026-03-03 to 2026-05-27) was invisible to every dashboard while 183
    miners kept enrolling for nothing.  An epoch that pays nobody is a fact
    worth recording, not a no-op.

    Writing `settled = 0` is safe: the authoritative replay guard inserts the
    same row and then atomically claims `0 -> 1`, so a pre-existing unsettled
    row does not block a later real settlement, and nothing was credited here
    to be credited twice.
    """
    try:
        cursor.execute(
            "INSERT INTO epoch_state (epoch, settled) VALUES (?, 0) "
            "ON CONFLICT(epoch) DO NOTHING",
            (epoch,)
        )
        conn.commit()
    except Exception as exc:
        # Never let bookkeeping abort settlement, but do not swallow it either.
        print(f"[SETTLE] epoch {epoch}: could not record unsettled state: {exc}")
    print(f"[SETTLE] Epoch {epoch} paid nobody (reason={reason}). "
          f"Recorded as unsettled; settlement_lag_epochs will report this.")


def finalize_epoch(epoch, per_block_rtc, prev_block_hash: bytes = b""):
    """Finalize epoch and distribute rewards with security hardening"""
    from contextlib import closing
    from decimal import Decimal, ROUND_DOWN

    with closing(sqlite3.connect(DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        c = conn.cursor()

        # REPLAY PROTECTION: Check if epoch already settled
        settled = c.execute(
            "SELECT settled FROM epoch_state WHERE epoch = ?", (epoch,)
        ).fetchone()
        if settled and settled[0] == 1:
            print(f"[SECURITY] Epoch {epoch} already settled, skipping to prevent double-reward")
            return

        # Get all enrolled miners
        raw_miners = c.execute(
            "SELECT miner_pk, weight FROM epoch_enroll WHERE epoch = ?",
            (epoch,)
        ).fetchall()
        miners = [(pk, normalize_epoch_weight_units(weight)) for pk, weight in raw_miners]

        if not miners:
            _record_unsettled_epoch(c, conn, epoch, "no_enrolled_miners")
            return

        # Calculate total weight
        total_weight = sum(w for _, w in miners)

        # DIVISION BY ZERO PROTECTION
        if total_weight == 0:
            print(f"[SECURITY] Total weight is 0 for epoch {epoch}, skipping reward distribution")
            _record_unsettled_epoch(c, conn, epoch, "total_weight_zero")
            return

        # PRECISION: Use Decimal for exact financial calculations
        total_reward = Decimal(str(per_block_rtc)) * Decimal(EPOCH_SLOTS)

        # RIP-0004 supply cap: clamp emission to remaining supply headroom so total
        # balances can never exceed TOTAL_SUPPLY_URTC (inert ~14,000y; fails open).
        _headroom_urtc = max(0, TOTAL_SUPPLY_URTC - total_balances(c))
        _budget_urtc = min(int(total_reward * UNIT), _headroom_urtc)
        if _budget_urtc <= 0:
            _record_unsettled_epoch(c, conn, epoch, "supply_cap_reached")
            return
        total_reward = Decimal(_budget_urtc) / Decimal(UNIT)

        # Filter out miners with 0 weight (VM/emulator detected)
        valid_miners = [(pk, w) for pk, w in miners if w > 0]
        zero_weight_miners = [pk for pk, w in miners if w == 0]
        if zero_weight_miners:
            print(f"[SECURITY] Excluding {len(zero_weight_miners)} miners with 0 weight (VM/emulator)")
        
        # Recalculate total weight with valid miners only
        miners = valid_miners
        total_weight = sum(w for _, w in miners)
        
        if total_weight == 0:
            print(f"[SECURITY] No valid miners for epoch {epoch} after filtering")
            return
        
        # RIP-309: Determine active fingerprint checks for this epoch
        fp_checks = ['clock_drift', 'cache_timing', 'simd_identity',
                     'thermal_drift', 'instruction_jitter', 'anti_emulation']
        if prev_block_hash:
            nonce = hashlib.sha256(prev_block_hash + b"measurement_nonce").digest()
            seed = int.from_bytes(nonce[:4], 'big')
            active_checks = set(__import__('random').Random(seed).sample(fp_checks, 4))
        else:
            active_checks = set(fp_checks)
        print(f"[RIP-309] finalize_epoch {epoch} active checks: {sorted(active_checks)}")

        # Adjust weights based on active fingerprint checks
        adjusted_miners = []
        for pk, weight in miners:
            if weight > MAX_EPOCH_WEIGHT_UNITS:
                print(
                    f"[SECURITY] Capping weight {epoch_weight_units_to_display(weight)} "
                    f"for miner {pk} to {MAX_EPOCH_WEIGHT}"
                )
                weight = MAX_EPOCH_WEIGHT_UNITS

            # RIP-309: zero out weight if any active check failed
            if weight > 0:
                try:
                    fp_row = c.execute(
                        "SELECT fingerprint_checks_json FROM miner_attest_recent WHERE miner = ?",
                        (pk,)
                    ).fetchone()
                    checks_map = {}
                    if fp_row and fp_row[0]:
                        try:
                            checks_map = json.loads(fp_row[0])
                        except Exception:
                            pass
                    active_passed = all(checks_map.get(chk, True) for chk in active_checks)
                    if not active_passed:
                        print(f"[RIP-309] {pk[:20]}... failed active check(s) in finalize_epoch -> weight=0")
                        weight = 0
                except Exception:
                    pass
            adjusted_miners.append((pk, weight))

        # Recompute valid miners after RIP-309 zeroing
        miners = [(pk, w) for pk, w in adjusted_miners if w > 0]
        zero_weight_miners += [pk for pk, w in adjusted_miners if w == 0]
        total_weight = sum(w for _, w in miners)
        if total_weight == 0:
            print(f"[SECURITY] No valid miners for epoch {epoch} after RIP-309 filtering")
            return

        # Reward settlement must work with both balance schemas that the node
        # supports.  Fresh/legacy databases use (miner_pk, balance_rtc), while
        # migrated production databases use (miner_id, amount_i64) (optionally
        # retaining balance_rtc as a display column).  The old direct UPDATE
        # below assumed only the latter and made enabling UTXO dual-write fail
        # the whole epoch with "no such column: amount_i64" on a legacy DB.
        reward_balance_cols = _balance_columns(c)
        if not _supports_wallet_balance_updates(reward_balance_cols):
            raise RuntimeError(
                "unsupported balances schema for epoch reward settlement"
            )

        # ATOMIC TRANSACTION: claim the epoch first, then credit — all under an
        # IMMEDIATE write lock so two concurrent finalize_epoch calls cannot both
        # credit balances (double-settlement / reward inflation past the cap).
        try:
            c.execute("BEGIN IMMEDIATE")

            # Ensure the row exists, then atomically CLAIM settlement. If the
            # claim affects 0 rows another settlement already won this epoch, so
            # abort WITHOUT crediting. This (not the autocommit pre-check above)
            # is the authoritative replay guard.
            c.execute(
                "INSERT INTO epoch_state (epoch, settled) VALUES (?, 0) "
                "ON CONFLICT(epoch) DO NOTHING",
                (epoch,)
            )
            claim = c.execute(
                "UPDATE epoch_state SET settled = 1, settled_ts = ? WHERE epoch = ? AND settled = 0",
                (int(time.time()), epoch)
            )
            if claim.rowcount != 1:
                c.execute("ROLLBACK")
                print(f"[SECURITY] Epoch {epoch} already settled (claim lost) — skipping to prevent double-reward")
                return

            # SYBIL-GUARD settlement guard, read INSIDE this BEGIN IMMEDIATE
            # (round-2 review: reading before it let a hold committed in
            # between be missed). needs_review / cohort miners settle at 0;
            # their would-be weight is escrowed in this same transaction.
            # hold_for_settlement never raises, so it cannot halt settlement.
            _held = sybil_guard.hold_for_settlement(
                conn, epoch, [pk for pk, _ in miners], weights=dict(miners))
            if _held:
                miners = [(pk, w) for pk, w in miners if pk not in _held]
                total_weight = sum(w for _, w in miners)
                print(f"[SYBIL-GUARD] finalize_epoch {epoch}: {len(_held)} needs_review miner(s) held at 0")
                if total_weight == 0:
                    c.execute("ROLLBACK")
                    print(f"[SYBIL-GUARD] finalize_epoch {epoch}: every miner held -- epoch left unsettled")
                    _record_unsettled_epoch(c, conn, epoch, "all_miners_held")
                    return

            utxo_reward_outputs = []
            skipped_utxo_dust_nrtc = 0

            # T3.1: audit-ledger the block-path reward credits (settle_epoch_rip200 and
            # the transfer/bonus paths already ledger; finalize_epoch did not, leaving
            # block rewards invisible to reconstruction). The reward ledger row is a
            # best-effort AUDIT side effect — it must NEVER abort reward settlement
            # (liveness). Determine writability ONCE (a single log on a drifted schema,
            # not one per miner); the per-row insert below is wrapped so a constraint/IO
            # failure on the ledger table logs and continues rather than rolling back the
            # already-valid balance credits.
            ledger_cols = _table_columns(conn, "ledger")
            ledger_writable = {"ts", "epoch", "miner_id", "delta_i64", "reason"}.issubset(ledger_cols)
            if not ledger_writable:
                logging.error(
                    "[T3.1] ledger schema %s unrecognized — epoch %s reward audit rows "
                    "omitted (rewards still credited)", sorted(ledger_cols), epoch,
                )

            # Opt in only after the network adopts the social allocation.
            social_share = 0
            if os.environ.get("RC_SOCIAL_MINING") == "1":
                social_share = social_mining.reserve_epoch(c, epoch, _budget_urtc, prev_block_hash)
                if social_share:
                    total_reward -= Decimal(social_share) / UNIT
                    _ensure_wallet_balance_row(c, social_mining.POOL, reward_balance_cols)
                    miners.append((social_mining.POOL, 0))

            # Distribute rewards with precision
            for _led_i, (pk, weight) in enumerate(miners):
                # Use Decimal arithmetic to avoid float precision loss
                amount_decimal = Decimal(0) if Decimal(total_weight) == 0 else total_reward * Decimal(weight) / Decimal(total_weight)
                if social_share and pk == social_mining.POOL and weight == 0:
                    amount_decimal = Decimal(social_share) / UNIT
                amount_i64 = int(amount_decimal * Decimal(ACCOUNT_UNIT))
                # Derive the UTXO value FROM the truncated account credit, never by
                # truncating amount_decimal a second time at 8 decimals: that made
                # the minted box up to 99 nRTC larger than the account credit per
                # miner per epoch, so the two models disagreed after every
                # settlement with fractional shares (#2819, favoritegrandson-tech).
                amount_nrtc = amount_i64 * (UTXO_UNIT // ACCOUNT_UNIT)

                # OVERFLOW PROTECTION: Ensure stored reward units fit in signed 64-bit int
                if amount_i64 >= 2**63 or amount_nrtc >= 2**63:
                    raise ValueError(f"Reward overflow for miner {pk}: {amount_i64}")

                # Preserve the existing no-phantom invariant: finalize_epoch
                # must not create an account row for an enrolled miner that has
                # no balance record.  Once the row exists, use the
                # schema-tolerant helper so legacy (miner_pk, balance_rtc) and
                # modern integer-unit databases receive the same reward.
                if "miner_id" in reward_balance_cols:
                    balance_row = c.execute(
                        "SELECT 1 FROM balances WHERE miner_id = ?", (pk,)
                    ).fetchone()
                else:
                    balance_row = c.execute(
                        "SELECT 1 FROM balances WHERE miner_pk = ?", (pk,)
                    ).fetchone()
                if balance_row:
                    _apply_wallet_balance_delta(
                        c, pk, amount_i64, reward_balance_cols
                    )
                    updated = 1
                else:
                    updated = 0

                # Ledger an audit row ONLY for an actual credit: amount_i64 > 0 AND the
                # balance row existed (UPDATE mutated exactly one row — miner_id is the
                # balances PK so rowcount is 0 or 1). Without the rowcount gate, a miner
                # with no balance row (UPDATE hits 0 rows) would get a +X ledger row with
                # no matching balance change — the exact ledger≠balance mismatch this fix
                # exists to prevent. Integer truncation of tiny shares also yields
                # amount_i64 == 0 (no mutation → no row). Best-effort: a ledger failure
                # must not roll back the (valid) reward credit.
                if amount_i64 > 0 and updated == 1 and ledger_writable:
                    # Best-effort audit row, isolated in a SAVEPOINT: on success it
                    # commits together with the credit (reconciliation intact); on
                    # failure ROLLBACK TO removes ONLY the failed insert and clears any
                    # statement/transaction error state, so the outer transaction (this
                    # and other miners' credits + the settled claim) stays usable and
                    # commits. A bare try/except is NOT enough — a tx-poisoning error
                    # (SQLITE_FULL/IOERR) would otherwise corrupt the rest of the loop.
                    # Per-miner UNIQUE savepoint name so a (theoretical) leaked marker can
                    # never nest/collide with the next iteration's savepoint.
                    _sp = f"led_row_{_led_i}"
                    c.execute(f"SAVEPOINT {_sp}")
                    try:
                        _ledger_reward_row(c, ledger_cols, epoch, pk, amount_i64, f"epoch_{epoch}_reward")
                        c.execute(f"RELEASE {_sp}")
                    except Exception as _led_err:
                        try:
                            c.execute(f"ROLLBACK TO {_sp}")
                            c.execute(f"RELEASE {_sp}")
                        except Exception:
                            pass
                        logging.error(
                            "[T3.1] reward ledger row failed for %s epoch %s: %r "
                            "(reward still credited)", pk, epoch, _led_err,
                        )

                # Mirror only what the account model actually credited: a miner with
                # no balance row gets no account credit (no-phantom invariant above),
                # so minting them a UTXO box would create value in one model only.
                if UTXO_DUAL_WRITE and updated == 1:
                    if amount_nrtc >= UTXO_DUST_THRESHOLD:
                        utxo_reward_outputs.append({
                            "address": pk,
                            "value_nrtc": amount_nrtc,
                        })
                    else:
                        # The UTXO layer intentionally rejects sub-dust boxes.
                        # Keep the account-model reward settlement alive and
                        # skip the unspendable UTXO output until a carry-forward
                        # accumulator exists for tiny shares.
                        skipped_utxo_dust_nrtc += max(0, amount_nrtc)
                # Update metrics with decimal value for accuracy
                balance_gauge.labels(miner_pk=pk).set(float(amount_decimal))

            # Sync to UTXO layer only when the dual-write feature is enabled.
            # The UTXO layer permits one mining_reward transaction per block
            # height, so epoch rewards must be batched instead of written as one
            # mint transaction per miner at the same height.
            if UTXO_DUAL_WRITE and utxo_reward_outputs:
                max_outputs = max(1, int(UTXO_MAX_OUTPUTS))
                reward_batches = [
                    utxo_reward_outputs[i:i + max_outputs]
                    for i in range(0, len(utxo_reward_outputs), max_outputs)
                ]
                if len(reward_batches) > EPOCH_SLOTS:
                    raise RuntimeError(
                        "UTXO reward settlement exceeds epoch mint capacity"
                    )
                for batch_index, outputs in enumerate(reward_batches):
                    utxo_tx = {
                        "tx_type": "mining_reward",
                        "inputs": [],
                        "outputs": outputs,
                        "_allow_minting": True
                    }
                    batch_height = epoch * EPOCH_SLOTS + batch_index
                    utxo_ok = UtxoDB(DB_PATH).apply_transaction(
                        utxo_tx, batch_height, conn=conn
                    )
                    if not utxo_ok:
                        raise RuntimeError(
                            "UTXO reward settlement failed for "
                            f"batch {batch_index + 1}/{len(reward_batches)}"
                        )
                    # SECURITY(danaher-j / #2819 same class as the /utxo/transfer
                    # receiver residual): this batch credited each miner's ACCOUNT
                    # balance (above) AND just minted a UTXO reward box for them.
                    # Register those boxes as account-mirror provenance, or the same
                    # reward is spendable via BOTH models (UTXO box + account balance)
                    # = double spend. Select ONLY this batch's mint outputs: join on
                    # the mining_reward tx at batch_height. apply_transaction allows
                    # one mining_reward per height, but ordinary /utxo/transfer boxes
                    # use current_slot() heights in the same number space, so a
                    # height-only match could tag a user's own box as a mirror and
                    # lock it (409). Materialized first (bounded by UTXO_MAX_OUTPUTS)
                    # because the INSERTs below reuse cursor `c`. Pure INSERTs (table
                    # is canonical schema now, so no DDL in this settlement txn).
                    _reward_boxes = list(c.execute(
                        "SELECT b.box_id, b.owner_address, b.value_nrtc "
                        "FROM utxo_boxes AS b "
                        "JOIN utxo_transactions AS t ON t.tx_id = b.transaction_id "
                        "WHERE b.creation_height = ? AND t.tx_type = 'mining_reward'",
                        (batch_height,),
                    ))
                    for _bid, _owner, _val in _reward_boxes:
                        c.execute(
                            "INSERT OR IGNORE INTO account_mirror_boxes "
                            "(box_id, account_wallet, value_nrtc, created_epoch) "
                            "VALUES (?,?,?,?)",
                            (_bid, _owner, _val, epoch),
                        )
                if skipped_utxo_dust_nrtc:
                    print(
                        "[UTXO] Skipped sub-dust epoch reward outputs totaling "
                        f"{skipped_utxo_dust_nrtc} nRTC"
                    )

            # Settlement was already CLAIMED atomically at the top of this
            # transaction (settled=1). Commit the credits together with it.
            c.execute("COMMIT")
            print(f"[EPOCH] Finalized epoch {epoch} with {len(miners)} miners, total_weight={total_weight}")

        except Exception as e:
            # ROLLBACK on any error to maintain consistency
            c.execute("ROLLBACK")
            print(f"[ERROR] Epoch {epoch} finalization failed, rolled back: {e}")
            raise

# ============= OPENAPI AND EXPLORER ENDPOINTS =============

@app.route('/openapi.json', methods=['GET'])
def openapi_spec():
    """Return OpenAPI 3.0.3 specification"""
    return jsonify(OPENAPI)

@app.route('/explorer', methods=['GET'], strict_slashes=False)
def explorer():
    """Real-time block explorer dashboard (Tier 1 + Tier 2 views).
    Serves from tools/explorer/index.html if available, otherwise falls back to inline HTML."""
    explorer_file = os.path.join(EXPLORER_DIR, "index.html")
    if os.path.isfile(explorer_file):
        return send_from_directory(EXPLORER_DIR, "index.html")
    # Fallback: serve inline HTML if tools/explorer/ doesn't exist in deployment
    return "Explorer HTML file not found. Deploy tools/explorer/index.html alongside the server.", 404

# ============= MUSEUM STATIC UI (2D/3D) =============

@app.route("/museum", methods=["GET"])
def museum_2d():
    """2D hardware museum UI (static files served from repo)."""
    from flask import send_from_directory as _send_from_directory

    return _send_from_directory(MUSEUM_DIR, "museum.html")


@app.route("/museum/3d", methods=["GET"])
def museum_3d():
    """3D hardware museum UI (served as static file)."""
    from flask import send_from_directory as _send_from_directory

    return _send_from_directory(MUSEUM_DIR, "museum3d.html")


@app.route("/museum/assets/<path:filename>", methods=["GET"])
def museum_assets(filename: str):
    """Static assets for museum UI."""
    from flask import send_from_directory as _send_from_directory

    # SECURITY: Explicit path traversal protection (consistent with light-client endpoint)
    if ".." in filename or filename.startswith(("/", "\\")):
        abort(404)
    return _send_from_directory(MUSEUM_DIR, filename)


@app.route("/hall-of-fame/", methods=["GET"])
@app.route("/hall-of-fame", methods=["GET"])
def hall_of_fame_index_page():
    """Hall of Fame leaderboard index page."""
    from flask import send_from_directory as _send_from_directory

    return _send_from_directory(HOF_DIR, "index.html")


@app.route("/hall-of-fame/machine.html", methods=["GET"])
def hall_of_fame_machine_page():
    """Hall of Fame machine detail page."""
    from flask import send_from_directory as _send_from_directory

    return _send_from_directory(HOF_DIR, "machine.html")


@app.route("/dashboard", methods=["GET"])
def miner_dashboard_page():
    """Personal miner dashboard single-page UI."""
    from flask import send_from_directory as _send_from_directory
    return _send_from_directory(DASHBOARD_DIR, "index.html")

# ============= ATTESTATION ENDPOINTS =============

@app.route('/attest/challenge', methods=['POST'])
def get_challenge():
    """Issue challenge for hardware attestation.

    Deployments with multiple attestation backends should keep submit traffic
    sticky to the issuing node or share the nonce store across nodes.
    """
    client_ip = get_client_ip()
    rate_ok, rate_reason = check_challenge_rate_limit(client_ip)
    if not rate_ok:
        return jsonify({
            "ok": False,
            "error": "rate_limited",
            "message": "Too many attestation challenge requests from this IP address",
            "code": "CHALLENGE_RATE_LIMIT",
            "reason": rate_reason,
        }), 429

    nonce = secrets.token_hex(32)
    expires = int(time.time()) + 300  # 5 minutes

    # T2.1: optionally BIND the challenge to the requesting identity. A miner that
    # sends its miner_id gets a nonce only IT can consume at /attest/submit; legacy
    # miners that send no identity get an unbound nonce (backward compatible).
    # FIX #7168 v5: reject non-dict / explicit-null bodies as INVALID_JSON_OBJECT.
    # `request.get_json(silent=True)` returns None for BOTH "no body" and "JSON null",
    # so we inspect the raw body to distinguish the two cases. The DoS surface that
    # remained on main was: posting `null` / `*` / `42` / `[...]` would all silently
    # consume a nonce row without ever binding a miner. We now reject those.
    raw_body = request.get_data(cache=False, as_text=True)
    body = None
    raw_nonempty = bool(raw_body and raw_body.strip())
    if raw_nonempty:
        try:
            body = json.loads(raw_body)
        except (ValueError, TypeError):
            body = raw_body  # not JSON; mark as not-a-dict
    # A non-empty body that parsed to None is an explicit JSON `null` —
    # distinct from "no body at all". Reject it as INVALID_JSON_OBJECT.
    # A non-empty body that parsed to a non-dict (scalar, list) is also
    # rejected. The empty / missing body case stays backward compatible
    # (200 with an unbound nonce), matching the existing fuzz helper.
    if raw_nonempty and not isinstance(body, dict):
        return jsonify({
            "ok": False,
            "error": "invalid_json_object",
            "code": "INVALID_JSON_OBJECT",
            "message": "Body must be a JSON object (dict). null, scalars, arrays, and malformed bodies are rejected to prevent nonce-table pollution (Issue #7168).",
        }), 400
    requested_miner = None
    if isinstance(body, dict):
        for field_name in ("miner", "miner_id"):
            if _attest_looks_like_solana_wallet(body.get(field_name)):
                return jsonify({
                    "ok": False,
                    "error": "invalid_miner_wallet_format",
                    "code": "INVALID_MINER_WALLET_FORMAT",
                    "message": "Solana-format wallet addresses cannot request RustChain attestation challenges; create or use a native RTC wallet address",
                }), 400
        # Extract identity in the SAME order the submit path resolves `miner`
        # (_submit_attestation_impl: data.get('miner') or data.get('miner_id')) so a
        # client where miner != miner_id binds to exactly the identity that will be
        # enforced at consume time — otherwise binding would lock out the rightful owner.
        requested_miner = _attest_valid_miner(body.get('miner')) or _attest_valid_miner(body.get('miner_id'))

    with closing(sqlite3.connect(DB_PATH)) as c:
        attest_ensure_tables(c)  # guarantees the bound_miner column exists
        c.execute(
            "INSERT INTO nonces (nonce, expires_at, bound_miner) VALUES (?, ?, ?)",
            (nonce, expires, requested_miner),
        )
        c.commit()

    return jsonify({
        "nonce": nonce,
        "expires_at": expires,
        "bound_miner": requested_miner,
        "server_time": int(time.time())
    })


# ============= HARDWARE BINDING (Anti Multi-Wallet Attack) =============
def _compute_hardware_id(device: dict, signals: dict = None, source_ip: str = None) -> str:
    """Compute hardware ID from device info + network identity.
    
    HARDENED 2026-02-02: cpu_serial is NO LONGER trusted as primary key.
    Hardware ID now includes source IP to prevent multi-wallet from same machine.
    MACs included when available as secondary signal.
    """
    signals = signals or {}
    
    model = device.get('device_model') or device.get('model', 'unknown')
    arch = device.get('device_arch') or device.get('arch', 'modern')
    family = device.get('device_family') or device.get('family', 'unknown')
    cores = str(device.get('cores', 1))
    
    # cpu_serial/hardware_id are client-controlled in the legacy path. Do not let
    # them mint a distinct binding key; serial-bearing miners use binding v2.
    
    # Primary binding: IP + arch + model + cores (cannot be faked from same machine)
    # Note: This means miners behind same NAT share an IP binding pool.
    # That's acceptable - home networks rarely have 5+ mining rigs.
    ip_component = source_ip or 'unknown_ip'
    
    # MACs as additional entropy (when available)
    macs = signals.get('macs', [])
    mac_str = ','.join(sorted(macs)) if macs else ''
    
    hw_fields = [ip_component, model, arch, family, cores, mac_str]
    hw_id = hashlib.sha256('|'.join(str(f) for f in hw_fields).encode()).hexdigest()[:32]
    
    print(f"[HW_ID] {hw_id[:16]} = IP:{ip_component} arch:{arch} model:{model} cores:{cores} macs:{len(macs)}")
    
    return hw_id

def _compute_legacy_hardware_id_with_client_serial(
    device: dict, signals: dict = None, source_ip: str = None
) -> str:
    """Compute the pre-hardening legacy binding key for one deploy-window migration."""
    signals = signals or {}

    model = device.get('device_model') or device.get('model', 'unknown')
    arch = device.get('device_arch') or device.get('arch', 'modern')
    family = device.get('device_family') or device.get('family', 'unknown')
    cores = str(device.get('cores', 1))
    cpu_serial = device.get('cpu_serial') or device.get('hardware_id', '')
    ip_component = source_ip or 'unknown_ip'
    macs = signals.get('macs', [])
    mac_str = ','.join(sorted(macs)) if macs else ''

    hw_fields = [ip_component, model, arch, family, cores, mac_str, cpu_serial]
    return hashlib.sha256('|'.join(str(f) for f in hw_fields).encode()).hexdigest()[:32]

_HWB_STABLE_COL_READY_FOR = None


def _ensure_stable_hw_id_column():
    """Idempotently add hardware_bindings.stable_hw_id + its index, once per
    DB_PATH, OUTSIDE any BEGIN IMMEDIATE write lock.

    This must not depend on init_db(): init_db() only runs under
    `if __name__ == "__main__"`, so under gunicorn/WSGI it never fires and the
    column would be missing -> every bind would fail closed -> full attest
    outage. Calling this from the attest path makes the schema self-heal on any
    launcher. Readiness is keyed to DB_PATH (not a bare flag) so a runtime DB
    switch re-ensures. Concurrent workers racing the ALTER are tolerated."""
    global _HWB_STABLE_COL_READY_FOR
    if _HWB_STABLE_COL_READY_FOR == DB_PATH:
        return
    try:
        with closing(sqlite3.connect(DB_PATH, timeout=10)) as conn:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(hardware_bindings)").fetchall()]  # fetchall-ok: pragma-result
            if 'stable_hw_id' not in cols:
                try:
                    conn.execute("ALTER TABLE hardware_bindings ADD COLUMN stable_hw_id TEXT")
                except sqlite3.OperationalError:
                    pass  # another worker won the race; column now exists
            conn.execute("CREATE INDEX IF NOT EXISTS idx_hwb_stable ON hardware_bindings(stable_hw_id)")
            conn.commit()
        _HWB_STABLE_COL_READY_FOR = DB_PATH
    except sqlite3.Error:
        # Leave readiness unset so the next attest retries. Do NOT mark ready.
        pass


def _check_hardware_binding(miner_id: str, device: dict, signals: dict = None, source_ip: str = None):
    """Check if hardware is already bound to a different wallet. One machine = One wallet."""
    _ensure_stable_hw_id_column()
    hardware_id = _compute_hardware_id(device, signals, source_ip=source_ip)
    legacy_hardware_id = _compute_legacy_hardware_id_with_client_serial(
        device, signals, source_ip=source_ip
    )
    now = int(time.time())
    
    req_arch = device.get('device_arch')
    req_model = device.get('device_model')
    try:
        with closing(sqlite3.connect(DB_PATH, timeout=10, isolation_level=None)) as conn:
            c = conn.cursor()
            c.execute("BEGIN IMMEDIATE")

            # Check and mutate under the same write lock so a losing concurrent
            # first bind cannot be treated as successful for a different wallet.
            # (The stable_hw_id column/index are created in init_db, never here:
            # DDL under BEGIN IMMEDIATE would commit and reopen the race.)
            c.execute('SELECT bound_miner, attestation_count FROM hardware_bindings WHERE hardware_id = ?',
                      (hardware_id,))
            row = c.fetchone()

            if row is not None:
                bound_miner = row[0]
                if bound_miner == miner_id:
                    # Same wallet re-attesting. Backfill stable_hw_id on touch so
                    # this machine's serial-free identity is recorded for (a) below.
                    c.execute(
                        'UPDATE hardware_bindings '
                        'SET attestation_count = attestation_count + 1, '
                        '    stable_hw_id = COALESCE(stable_hw_id, ?) '
                        'WHERE hardware_id = ?',
                        (hardware_id, hardware_id),
                    )
                    conn.commit()
                    return True, 'Authorized', miner_id
                # DIFFERENT wallet on the same hardened hardware id.
                conn.rollback()
                return False, f'Hardware bound to {bound_miner[:16]}...', bound_miner

            # No hardened row yet. Resolve prior ownership of this machine
            # INDEPENDENTLY of the client-supplied serial before minting the key.

            # (a) A migrated or freshly-bound row already claims this serial-free
            #     machine identity. A different wallet must not take it over by
            #     presenting a different serial (this is the #71 fix). stable_hw_id
            #     equals the hardened id, so it is not forgeable from the serial.
            c.execute('SELECT bound_miner FROM hardware_bindings WHERE stable_hw_id = ?',
                      (hardware_id,))
            stable_row = c.fetchone()
            if stable_row is not None and stable_row[0] != miner_id:
                conn.rollback()
                return False, f'Hardware bound to {stable_row[0][:16]}...', stable_row[0]

            # (b) Same-wallet legacy continuity: a pre-hardening row keyed with
            #     THIS wallet's own serial is rewritten once to the hardened key
            #     and stamped with stable_hw_id so it is protected from then on.
            c.execute(
                'SELECT bound_miner FROM hardware_bindings WHERE hardware_id = ?',
                (legacy_hardware_id,),
            )
            legacy_row = c.fetchone()
            if legacy_row is not None:
                legacy_bound_miner = legacy_row[0]
                if legacy_bound_miner != miner_id:
                    conn.rollback()
                    return (False, f'Hardware bound to {legacy_bound_miner[:16]}...', legacy_bound_miner)
                c.execute(
                    """UPDATE hardware_bindings
                       SET hardware_id = ?, stable_hw_id = ?,
                           device_arch = ?, device_model = ?,
                           attestation_count = attestation_count + 1
                       WHERE hardware_id = ? AND bound_miner = ?""",
                    (hardware_id, hardware_id, req_arch, req_model, legacy_hardware_id, miner_id),
                )
                conn.commit()
                return True, 'Authorized', miner_id

            # (c) No prior owner resolvable without trusting the serial -> fresh
            #     hardened binding, stable_hw_id set so it is takeover-proof.
            #     NOTE: device_arch/device_model are NOT used as a machine
            #     identity here on purpose -- they are shared across thousands of
            #     unrelated miners and would reject honest first binds.
            c.execute("""INSERT INTO hardware_bindings
                (hardware_id, bound_miner, device_arch, device_model, bound_at, attestation_count, stable_hw_id)
                VALUES (?, ?, ?, ?, ?, 1, ?)""",
                (hardware_id, miner_id, req_arch, req_model, now, hardware_id))
            conn.commit()
            return True, 'Hardware bound', miner_id
    except sqlite3.Error as exc:
        app.logger.warning(
            "legacy hardware binding check failed closed for %s/%s: %s",
            miner_id,
            hardware_id[:16],
            exc,
        )
        return False, 'hardware_binding_unavailable', ''


def _sybil_guard_observe(miner, fingerprint, client_ip, fingerprint_passed,
                         nonce=None, measurement_binding=None):
    """SYBIL-GUARD: advance probation for this attestation. NEVER raises.

    Everything that can throw (profile extraction, binding verification, the
    probation write) is inside the boundary. Fallback chain on error:
      1. read-only get_probation_status (a grandfathered miner keeps its tier
         through a transient lock);
      2. sybil_guard.fallback_status: STATE_UNAVAILABLE plus whether the miner
         has pre-cutoff history. Established -> today's weight; new -> probation
         cap; unknown -> enrollment is DEFERRED (never a reduced weight written
         for an established miner because of an error).
    """
    try:
        binding_state = verify_measurement_binding(nonce, measurement_binding).get("state")
    except Exception as exc:
        print(f"[SYBIL-GUARD] binding verify failed for {str(miner)[:20]}: {exc}")
        binding_state = "error"
    try:
        profile = extract_temporal_profile(fingerprint if isinstance(fingerprint, dict) else {})
        with closing(sqlite3.connect(DB_PATH, timeout=10, isolation_level=None)) as pconn:
            status = sybil_guard.observe_attestation(
                pconn, miner, profile, client_ip,
                fingerprint_passed=bool(fingerprint_passed),
                binding_state=binding_state,
                # RIP-309d (implemented, previously never called): new
                # identities from one /24 must look like independent machines.
                cluster_check=cluster_independence,
            )
    except Exception as exc:
        print(f"[SYBIL-GUARD] observe failed for {str(miner)[:20]}: {exc}")
        status = None
        try:
            with closing(sqlite3.connect(DB_PATH, timeout=10)) as rconn:
                status = sybil_guard.get_probation_status(rconn, miner)
        except Exception as exc2:
            print(f"[SYBIL-GUARD] status read failed for {str(miner)[:20]}: {exc2}")
        if status is None:
            try:
                with closing(sqlite3.connect(DB_PATH, timeout=10)) as fconn:
                    status = sybil_guard.fallback_status(fconn, miner)
            except Exception as exc3:
                print(f"[SYBIL-GUARD] fallback classification failed for {str(miner)[:20]}: {exc3}")
                status = sybil_guard.fallback_status(None, miner)
    try:
        if status.get("anomalies") or status.get("incident_signature") or status.get("needs_review"):
            print(f"[SYBIL-GUARD] {str(miner)[:20]}... anomalies={status.get('anomalies')} "
                  f"incident_signature={status.get('incident_signature')} "
                  f"needs_review={status.get('review_reason')} "
                  f"state={status.get('state')} prefix={sybil_guard.source_prefix(client_ip)}")
        if status.get("just_exited"):
            print(f"[SYBIL-GUARD] {str(miner)[:20]}... exited probation")
        elif sybil_guard.is_in_probation(status):
            print(f"[SYBIL-GUARD] {str(miner)[:20]}... state={status.get('state')} "
                  f"blockers={list(status.get('blockers') or [])[:3]}")
    except Exception:
        pass
    return status


class _EnrollmentDeferred(Exception):
    """SYBIL-GUARD: classification unavailable and establishment unknown."""


def _sybil_guard_hold_enrollment(conn, epoch, miner, would_be_units, status):
    """SYBIL-GUARD needs_review: zero this epoch's enrollment, keep a record.

    Enrollment is INSERT OR IGNORE (first write wins), so a miner flagged after
    its first enrollment this epoch is downgraded explicitly. Only the CURRENT
    epoch row is touched. The would-be weight (baseline-capped, i.e. what
    probation would have paid) goes to sybil_review_escrow so an operator can
    restore it. The flag comes only from this miner's own attestation, so a
    third party cannot use this to zero someone else.
    """
    sybil_guard.record_review_escrow(
        conn, epoch, miner, would_be_units, status.get("review_reason") or "needs_review")
    conn.execute(
        "UPDATE epoch_enroll SET weight = 0 WHERE epoch = ? AND miner_pk = ?",
        (epoch, miner),
    )
    print(f"[SYBIL-GUARD] {str(miner)[:20]}... needs_review -> epoch {epoch} weight 0 "
          f"(escrowed {would_be_units} units)")


@app.route('/attest/submit', methods=['POST'])
def submit_attestation():
    """Submit hardware attestation with fingerprint validation"""
    try:
        return _submit_attestation_impl()
    except Exception as e:
        # FIX #1147: Catch all unhandled exceptions to prevent 500 crashes
        # Log the error for debugging but return a graceful error response
        import traceback
        app.logger.error(f"[ATTEST/submit] Unhandled exception: {e}")
        app.logger.error(f"[ATTEST/submit] Traceback: {traceback.format_exc()}")
        return jsonify({
            "ok": False,
            "error": "internal_error",
            "message": "Attestation submission failed due to an internal error",
            "code": "INTERNAL_ERROR"
        }), 500


def _submit_attestation_impl():
    """Internal implementation of attest/submit with proper error handling"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({
            "ok": False,
            "error": "invalid_json_object",
            "message": "Expected a JSON object request body",
            "code": "INVALID_JSON_OBJECT"
        }), 400
    payload_error = _validate_attestation_payload_shape(data)
    if payload_error is not None:
        return payload_error

    # Extract client IP (handle nginx proxy)
    client_ip = get_client_ip()

    # Extract attestation data
    miner = _attest_valid_miner(data.get('miner')) or _attest_valid_miner(data.get('miner_id'))
    report = _normalize_attestation_report(data.get('report'))
    nonce = report.get('nonce') or _attest_text(data.get('nonce'))
    device = _normalize_attestation_device(data.get('device'))

    # SECURITY: Verify Ed25519 signature on attestation report if present.
    # We accept TWO signing schemes for backward compatibility:
    #   1. v3 canonical-JSON (current rustchain-miner, GPT-5.4 audit finding #2):
    #      miner signs canonical_json(attestation_dict) BEFORE adding the
    #      signature/signature_type fields — covers the full payload including
    #      device, fingerprint, signals. signature_type is 'ed25519' or
    #      the more explicit 'canonical_json'.
    #   2. v2 legacy 4-field MAC: miner signs "miner_id|wallet|nonce|commitment".
    #      Narrower coverage — wallet hijack protection only.
    # The canonical-JSON scheme is verified first; legacy is the fallback.
    #
    # FIX #5697 (kept from main): validate that signature and public_key are
    # strings before .strip().lower(). Non-string values (int/list/bool) used to
    # crash with AttributeError → 500; now they return 400 with a clear code.
    raw_sig = data.get('signature')
    raw_pubkey = data.get('public_key')
    if raw_sig is not None and not isinstance(raw_sig, str):
        return jsonify({
            "ok": False,
            "error": "invalid_signature_type",
            "message": "signature must be a string if provided",
            "code": "INVALID_SIGNATURE_TYPE",
        }), 400
    if raw_pubkey is not None and not isinstance(raw_pubkey, str):
        return jsonify({
            "ok": False,
            "error": "invalid_public_key_type",
            "message": "public_key must be a string if provided",
            "code": "INVALID_PUBLIC_KEY_TYPE",
        }), 400

    sig_hex = (raw_sig or '').strip().lower()
    pubkey_hex = (raw_pubkey or '').strip().lower()
    canonical_payload_verified = False
    miner_id_raw = _attest_valid_miner(data.get('miner_id')) or miner
    commitment = report.get('commitment') or ''
    # ── Ed25519 identity binding & phased enforcement (#8016 hardened) ──────────
    # signing_pubkey is the authority /epoch/enroll verifies against, so this gate
    # decides (a) whether an UNSIGNED submission is allowed this phase and (b) later
    # which verified keys are safe to pin. See _is_rtc_hex_address / _attest_*.
    enforce_mode = _attest_enforce_mode()
    _enforcing = (enforce_mode != "log_only")
    # Rules for identities WITHOUT a key on file start at Phase 1.
    _enforcing_new = enforce_mode in ("enforce_new", "enforce_all")
    has_signature = bool(sig_hex and pubkey_hex)

    # Reject partial pairs — a lone signature or lone public_key is malformed and
    # must never fall through to the "unsigned" path (would strip auth silently).
    # ALWAYS-ON (input validation, not phase enforcement): identical in log_only.
    if bool(sig_hex) != bool(pubkey_hex):
        # One line per reject so a looping half-signed client can be identified
        # without a body capture. `miner` already passed the id charset check and
        # client_ip comes from the trusted-proxy helper (never raw X-Forwarded-For).
        print(f"[ATTEST/SIG] INCOMPLETE SIGNATURE: miner={str(miner)[:64]} "
              f"ip={client_ip} sent={'signature' if sig_hex else 'public_key'}_only")
        return jsonify({
            "ok": False,
            "error": "incomplete_signature",
            "message": (
                "Both signature and public_key are required together. "
                "Send both fields for a signed attestation, or neither for an "
                "unsigned one. If your miner sends only one of them, update it to "
                "the latest release (and install PyNaCl + miner_crypto.py to sign)."
            ),
            "code": "INCOMPLETE_SIGNATURE",
        }), 400

    # FAIL CLOSED on identity-state read errors while enforcing; a broken DB must
    # not be treated as 'no key on file' (which would be fail-open).
    try:
        stored_signing_pubkey, is_grandfathered, is_pin_frozen = _attest_identity_state(miner)
        seen_before, passed_before = _attest_prior_record(miner)
    except Exception as _id_err:
        if _enforcing:
            print(f"[ATTEST/ENFORCE:{enforce_mode}] IDENTITY STATE READ FAILED "
                  f"(fail-closed): miner={str(miner)[:32]} err={_id_err}")
            return jsonify({
                "ok": False,
                "error": "identity_state_unavailable",
                "message": "Unable to verify miner identity state; try again shortly",
                "code": "IDENTITY_STATE_UNAVAILABLE",
            }), 503
        stored_signing_pubkey, is_grandfathered, is_pin_frozen = None, False, False
        # Assume an established miner: pin nothing and never enroll it at zero.
        seen_before, passed_before = True, True
        print(f"[ATTEST/ENFORCE:log_only] identity state read failed "
              f"(fail-open in log_only): miner={str(miner)[:32]} err={_id_err}")

    allowlisted = miner in _attest_unsigned_allowlist()  # case-SENSITIVE
    is_rtc_hex = _is_rtc_hex_address(miner)

    if not has_signature:
        if allowlisted:
            pass  # operator-permitted structural-no-signature hardware
        elif enforce_mode == "log_only":
            if stored_signing_pubkey:
                print(f"[ATTEST/ENFORCE:log_only] UNSIGNED but key on file — would "
                      f"reject in enforce_new+: miner={str(miner)[:32]}")
            elif not is_grandfathered:
                print(f"[ATTEST/ENFORCE:log_only] UNSIGNED new identity — would "
                      f"reject in enforce_new+: miner={str(miner)[:32]}")
        else:
            # enforce_pinned / enforce_new / enforce_all
            must_sign = (
                bool(stored_signing_pubkey)        # key on file → must use it
                or enforce_mode == "enforce_all"   # Phase 2 → everyone signs
                or (_enforcing_new and not is_grandfathered)  # Phase 1 → new identities sign
            )
            if must_sign:
                if stored_signing_pubkey:
                    _why = "a signing key is already on file for this miner"
                elif enforce_mode == "enforce_all":
                    _why = "all miners must sign in the enforce_all phase"
                else:
                    _why = "new miners must sign from their first attestation"
                print(f"[ATTEST/ENFORCE:{enforce_mode}] REJECT unsigned: "
                      f"miner={str(miner)[:32]} ({_why})")
                return jsonify({
                    "ok": False,
                    "error": "missing_signature",
                    "message": f"Ed25519 signature required — {_why}",
                    "code": "MISSING_SIGNATURE",
                }), 400
            else:
                print(f"[ATTEST/ENFORCE:{enforce_mode}] keyless unsigned "
                      f"attestation allowed (add a signing key before Phase 2): "
                      f"miner={str(miner)[:32]}")

    if sig_hex and pubkey_hex:
        if HAVE_NACL:
            # Type-guard signature_type too — reject a non-string value with 400,
            # consistent with the signature/public_key checks above (#5697 class),
            # rather than silently coercing malformed input.
            raw_sig_type = data.get('signature_type')
            if raw_sig_type is not None and not isinstance(raw_sig_type, str):
                return jsonify({
                    "ok": False,
                    "error": "invalid_signature_type_field",
                    "message": "signature_type must be a string if provided",
                    "code": "INVALID_SIGNATURE_TYPE_FIELD",
                }), 400
            sig_type = (raw_sig_type or '').strip().lower()
            verified = False

            # Scheme 1: v3 canonical-JSON full-payload signature.
            # Try when signature_type is 'ed25519', 'canonical_json', or
            # unspecified (older callers may omit it).
            # IMPORTANT: the miner adds 'signature', 'public_key', AND
            # 'signature_type' to the dict AFTER signing (see miner lines
            # 515-517). All three must be stripped to reproduce the canonical
            # bytes the miner actually signed.
            if sig_type in ('ed25519', '', 'canonical_json'):
                payload_for_sig = {
                    k: v for k, v in data.items()
                    if k not in ('signature', 'signature_type', 'public_key')
                }
                canonical_msg = json.dumps(
                    payload_for_sig, sort_keys=True, separators=(',', ':')
                ).encode('utf-8')
                if verify_rtc_signature(pubkey_hex, canonical_msg, sig_hex):
                    verified = True
                    canonical_payload_verified = _canonical_attestation_signer_owns_miner(
                        pubkey_hex, miner
                    )

            # Scheme 2: v2 legacy 4-field MAC (backward compat) — but ONLY for
            # callers that did NOT explicitly claim the stronger v3 scheme. A
            # request typed 'ed25519'/'canonical_json' must verify against the
            # full canonical payload; allowing it to fall through to the narrower
            # legacy MAC would let a tampered device/fingerprint payload pass on
            # the weaker check, defeating v3's full-payload protection.
            if not verified and sig_type not in ('ed25519', 'canonical_json'):
                legacy_msg = '{}|{}|{}|{}'.format(
                    miner_id_raw, miner, nonce, commitment
                ).encode('utf-8')
                if verify_rtc_signature(pubkey_hex, legacy_msg, sig_hex):
                    verified = True

            if not verified:
                print(f"[ATTEST/SIG] INVALID SIGNATURE: miner={miner[:20]}... "
                      f"pubkey={pubkey_hex[:16]}... sig_type={sig_type!r} "
                      f"(tried canonical-JSON + legacy MAC)")
                return jsonify({
                    "ok": False,
                    "error": "invalid_attestation_signature",
                    "message": "Ed25519 signature verification failed — report may have been tampered",
                    "code": "INVALID_SIGNATURE",
                }), 400
        else:
            # pynacl is not available but the client provided a signature.
            # Fail-closed: reject the attestation rather than accepting an
            # unverified signature.  This matches the behaviour of
            # /block/submit (line 3238) which returns HTTP 500 when HAVE_NACL
            # is False.  Operators who intentionally run without pynacl can
            # still accept *unsigned* attestations via the backward-compat
            # path below (no signature fields → no verification attempted).
            print("[ATTEST/SIG] REJECTED: pynacl not installed — cannot verify "
                  "attestation signature (install pynacl or submit unsigned)")
            return jsonify({
                "ok": False,
                "error": "ed25519_unavailable",
                "message": (
                    "Ed25519 signature was provided but pynacl is not installed "
                    "on the node. Install pynacl or submit an unsigned attestation."
                ),
                "code": "ED25519_UNAVAILABLE",
            }), 503

    # ── Post-verification identity binding & pin decision (#8016 hardened) ──────
    # If has_signature, the signature is now cryptographically verified (else we
    # already returned 400/503). Decide which — if any — key is safe to PIN.
    # pin_pubkey is what we persist into miner_attest_recent.signing_pubkey; None
    # means 'do not add a key' (COALESCE keeps any existing pin).
    pin_pubkey = None
    if has_signature:
        derives_to_addr = False
        if is_rtc_hex:
            try:
                derives_to_addr = (address_from_pubkey(pubkey_hex) == miner)
            except Exception:
                derives_to_addr = False

        # RTC-hex identities MUST prove ownership by key derivation. A regex match
        # alone is insufficient — the key must hash to the claimed address.
        if is_rtc_hex and not derives_to_addr:
            if _enforcing_new:
                print(f"[ATTEST/SIG] PUBKEY-ADDRESS MISMATCH (reject): "
                      f"miner={miner[:24]}...")
                return jsonify({
                    "ok": False,
                    "error": "pubkey_address_mismatch",
                    "message": "The public key does not derive to this RTC address",
                    "code": "PUBKEY_ADDRESS_MISMATCH",
                }), 400
            print(f"[ATTEST/ENFORCE:{enforce_mode}] PUBKEY-ADDRESS MISMATCH — would "
                  f"reject in enforce_new+: miner={miner[:24]}...")

        # Rotation block: a pinned key cannot be swapped by re-signing with a new
        # key. Legitimate rotation goes through the admin path (freeze + set).
        if stored_signing_pubkey and pubkey_hex != stored_signing_pubkey:
            if _enforcing:
                print(f"[ATTEST/SIG] KEY ROTATION BLOCKED (reject): miner={miner[:24]}... "
                      f"provided={pubkey_hex[:12]}... pinned={stored_signing_pubkey[:12]}...")
                return jsonify({
                    "ok": False,
                    "error": "signing_key_mismatch",
                    "message": "The provided signing key does not match the pinned key; "
                               "use the admin rotate path to change keys",
                    "code": "SIGNING_KEY_MISMATCH",
                }), 400
            print(f"[ATTEST/ENFORCE:log_only] KEY ROTATION — would reject in "
                  f"enforcing phase: miner={miner[:24]}...")

        # Pin eligibility (first-signer-hijack protection). Persist a key ONLY when
        # trust-on-first-use cannot be used to capture someone else's identity:
        #   • already pinned         → keep existing (COALESCE); pin_pubkey None.
        #   • pin_frozen             → admin unpinned it; only admin 'set' may re-pin.
        #   • self-certifying RTC-hex→ pin iff the key derives to the address
        #                              (cryptographic proof of ownership).
        #   • brand-NEW identity     → TOFU-safe: no existing owner to hijack, and
        #                              Phase 1 forces new miners to sign, so the id
        #                              is key-bound from birth (kills cheap minting).
        #   • already attesting without a key → HELD: anyone could sign first and
        #                              lock the real owner out. Admin enrolls the key.
        #   • grandfathered + not derivable (existing symbolic/legacy name such as
        #     dual-g4-125) → HELD: never public-TOFU-pinned; key must be admin-
        #     enrolled via /admin/attest/key. This is the anti-hijack core.
        if stored_signing_pubkey:
            pin_pubkey = None
        elif is_pin_frozen:
            pin_pubkey = None
            print(f"[ATTEST/PIN] HELD (pin frozen — admin 'set' required): miner={miner[:32]}")
        elif is_rtc_hex:
            pin_pubkey = pubkey_hex if derives_to_addr else None
            if not derives_to_addr:
                print(f"[ATTEST/PIN] HELD (RTC-hex key does not derive): miner={miner[:32]}")
        elif not is_grandfathered and not seen_before:
            pin_pubkey = pubkey_hex
        else:
            pin_pubkey = None
            print(f"[ATTEST/PIN] HELD (existing identity — admin enrollment "
                  f"required to pin a key): miner={miner[:32]}")

    # True only when the signer provably owns this identity.
    identity_proven = has_signature and (
        pubkey_hex == stored_signing_pubkey or (is_rtc_hex and derives_to_addr)
    )

    # IP rate limiting (Security Hardening 2026-02-02)
    ip_ok, ip_reason = check_ip_rate_limit(client_ip, miner)
    if not ip_ok:
        print(f"[ATTEST] RATE LIMITED: {miner} from {client_ip}: {ip_reason}")
        return jsonify({
            "ok": False,
            "error": "rate_limited",
            "message": "Too many unique miners from this IP address",
            "code": "IP_RATE_LIMIT"
        }), 429

    if nonce is None:
        return jsonify({
            "ok": False,
            "error": "missing_nonce",
            "message": "Attestation nonce is required",
            "code": "MISSING_NONCE"
        }), 400

    with closing(sqlite3.connect(DB_PATH, timeout=10.0)) as nonce_conn:
        nonce_ok, nonce_err, _ = attest_validate_and_store_nonce(
            nonce_conn,
            miner=miner,
            nonce=nonce,
            now_ts=int(time.time()),
        )
    if not nonce_ok:
        nonce_messages = {
            "challenge_invalid": (
                "challenge_invalid",
                "Attestation challenge is missing, expired, or already used",
                "CHALLENGE_INVALID",
            ),
            "nonce_replay": (
                "nonce_replay",
                "Attestation nonce has already been used",
                "NONCE_REPLAY",
            ),
            "nonce_identity_mismatch": (
                "nonce_identity_mismatch",
                "Attestation challenge was issued to a different identity; request a "
                "challenge with this miner_id",
                "NONCE_IDENTITY_MISMATCH",
            ),
        }
        error_name, message, code = nonce_messages.get(
            nonce_err,
            ("invalid_nonce", "Attestation nonce is invalid", "INVALID_NONCE"),
        )
        # 403 for an identity mismatch (authorization), 409 for stale/replayed nonce.
        http_status = 403 if nonce_err == "nonce_identity_mismatch" else 409
        return jsonify({
            "ok": False,
            "error": error_name,
            "message": message,
            "code": code
        }), http_status
    signals = _normalize_attestation_signals(data.get('signals'))
    fingerprint = _attest_mapping(data.get('fingerprint'))  # NEW: Extract fingerprint

    # SECURITY: Check wallet review / block registry
    review_gate = wallet_review_gate_response(miner)
    if review_gate is not None:
        return review_gate

    # SECURITY: Hardware binding check v2.0 (serial + entropy validation)
    serial = device.get('serial_number') or device.get('serial') or signals.get('serial')
    cores = _attest_positive_int(device.get('cores'), default=1)
    arch = _attest_text(device.get('arch')) or _attest_text(device.get('device_arch')) or 'modern'
    macs = _attest_string_list(signals.get('macs'))
    
    if HW_BINDING_V2 and serial:
        hw_ok, hw_msg, hw_details = bind_hardware_v2(
            serial=serial,
            wallet=miner,
            arch=arch,
            cores=cores,
            fingerprint=fingerprint,
            macs=macs
        )
        if not hw_ok:
            print(f"[HW_BIND_V2] REJECTED: {miner} - {hw_msg}: {hw_details}")
            return jsonify({
                "ok": False,
                "error": hw_msg,
                "details": hw_details,
                "code": "HARDWARE_BINDING_FAILED"
            }), 409
        print(f"[HW_BIND_V2] OK: {miner} - {hw_msg}")
    else:
        # Legacy binding check (for miners not yet sending serial)
        hw_ok, hw_msg, bound_wallet = _check_hardware_binding(miner, device, signals, source_ip=client_ip)
        if not hw_ok:
            print(f"[HW_BINDING] REJECTED: {miner} trying to use hardware bound to {bound_wallet}")
            if hw_msg == 'hardware_binding_unavailable':
                return jsonify({
                    "ok": False,
                    "error": "hardware_binding_unavailable",
                    "message": "Hardware binding is temporarily unavailable; retry shortly",
                    "code": "HARDWARE_BINDING_UNAVAILABLE"
                }), 503
            return jsonify({
                "ok": False,
                "error": "hardware_already_bound",
                "message": f"This hardware is already registered to wallet {(bound_wallet or '')[:20]}...",
                "code": "DUPLICATE_HARDWARE"
            }), 409

    # RIP-0147a: Check OUI gate
    if macs:
        oui_ok, oui_info = _check_oui_gate(macs)
        if not oui_ok:
            return jsonify(oui_info), 412

    # Validate fingerprint data (RIP-PoA).
    # SYBIL-GUARD fix: this used to run AFTER the replay block below, which set
    # fingerprint_passed = False first. That made detect_fingerprint_anomalies
    # (guarded by `if fingerprint_passed`) dead code and stored
    # attestation_valid=False for every submission. validate_fingerprint_data
    # has no DB side effects, so running it first changes no outcome -- a replay
    # is still rejected with 409 below.
    # FIX #305: Default to False - must pass validation to earn rewards
    fingerprint_passed = False
    fingerprint_reason = "not_checked"

    # FIX #305: Always validate - pass None/empty to validator which rejects them
    if fingerprint is not None:
        fingerprint_passed, fingerprint_reason = validate_fingerprint_data(
            fingerprint, claimed_device=device,
        )
    else:
        fingerprint_reason = "no_fingerprint_submitted"

    # Issue #2276: Hardware Fingerprint Replay Attack Defense
    replay_blocked = False
    replay_reason = "not_checked"
    replay_details = None
    
    if HAVE_REPLAY_DEFENSE and fingerprint:
        # Compute fingerprint and entropy hashes
        fp_hash = compute_fingerprint_hash(fingerprint)
        entropy_hash = compute_entropy_profile_hash(fingerprint)
        hw_id = _compute_hardware_id(device, signals, source_ip=client_ip) if device and signals else None
        
        # Check 1: Fingerprint replay detection
        is_replay, replay_msg, replay_info = check_fingerprint_replay(
            fingerprint_hash=fp_hash,
            nonce=nonce,
            wallet_address=miner,
            miner_id=miner
        )
        
        if is_replay:
            replay_blocked = True
            replay_reason = replay_msg
            replay_details = replay_info
            print(f"[REPLAY_DEFENSE #2276] BLOCKED: {miner[:20]}... - {replay_msg}")
            if replay_info:
                print(f"[REPLAY_DEFENSE #2276] Details: {replay_info}")
        
        # Check 2: Entropy collision detection (if not already blocked)
        if not replay_blocked:
            is_collision, coll_msg, coll_info = check_entropy_collision(
                entropy_profile_hash=entropy_hash,
                wallet_address=miner,
                miner_id=miner
            )
            
            if is_collision:
                replay_blocked = True
                replay_reason = coll_msg
                replay_details = coll_info
                print(f"[REPLAY_DEFENSE #2276] BLOCKED: {miner[:20]}... - entropy collision detected")
                if coll_info:
                    print(f"[REPLAY_DEFENSE #2276] Collision: {coll_info}")
        
        # Check 3: Rate limiting (if not already blocked)
        if not replay_blocked:
            rate_ok, rate_msg, rate_info = check_fingerprint_rate_limit(
                hardware_id=hw_id,
                wallet_address=miner
            )
            
            if not rate_ok:
                replay_blocked = True
                replay_reason = rate_msg
                replay_details = rate_info
                print(f"[REPLAY_DEFENSE #2276] RATE LIMITED: {miner[:20]}... - {rate_msg}")
        
        # Check 4: Anomaly detection (logging only, doesn't block)
        if fingerprint_passed and not replay_blocked:
            has_anomalies, anomalies = detect_fingerprint_anomalies(
                miner_id=miner,
                wallet_address=miner,
                fingerprint_hash=fp_hash
            )
            
            if has_anomalies:
                print(f"[REPLAY_DEFENSE #2276] ANOMALY DETECTED: {miner[:20]}...")
                for anomaly in anomalies:
                    print(f"[REPLAY_DEFENSE #2276]   - {anomaly.get('type')}: {anomaly.get('description', '')}")
                # Record anomaly for monitoring (doesn't block attestation)
        
        # Record submission for future replay detection (if not blocked)
        if not replay_blocked:
            record_fingerprint_submission(
                fingerprint=fingerprint,
                nonce=nonce,
                wallet_address=miner,
                miner_id=miner,
                hardware_id=hw_id,
                attestation_valid=fingerprint_passed
            )
    
    # Return error if replay detected
    if replay_blocked:
        return jsonify({
            "ok": False,
            "error": replay_reason,
            "message": "Hardware fingerprint replay attack detected",
            "details": replay_details,
            "code": "REPLAY_ATTACK_BLOCKED"
        }), 409

    # (fingerprint_passed / fingerprint_reason are computed above, before the
    # replay block -- SYBIL-GUARD dead-code fix.)

    # DEBUG: dump fingerprint payload for diagnosis
    if miner and 'selena' in miner.lower():
        import json as _json
        try:
            print(f"[FINGERPRINT-DEBUG] g5-selena payload: {_json.dumps(fingerprint, default=str)[:2000]}")
        except: pass
    print(f"[FINGERPRINT] Miner: {miner}")
    print(f"[FINGERPRINT]   Passed: {fingerprint_passed}")
    print(f"[FINGERPRINT]   Reason: {fingerprint_reason}")

    if not fingerprint_passed:
        # VM/emulator or missing fingerprint - allow attestation but with zero weight
        print(f"[FINGERPRINT] FINGERPRINT FAILED - will receive ZERO rewards")

    # NEW: Server-side VM check (double-check device/signals)
    vm_ok, vm_reason = check_vm_signatures_server_side(device, signals)
    if not vm_ok:
        print(f"[VM_CHECK] Miner: {miner} - VM DETECTED (zero rewards): {vm_reason}")
        fingerprint_passed = False  # Mark as failed for zero weight

    # Warthog dual-mining proof verification
    # SECURITY: Warthog bonus requires passing hardware fingerprint.
    # Without this gate, VMs could fake/run Warthog and farm the bonus.
    warthog_proof = data.get('warthog')
    warthog_bonus = 1.0
    if HAVE_WARTHOG and warthog_proof and isinstance(warthog_proof, dict) and warthog_proof.get('enabled'):
        if not fingerprint_passed:
            print(f"[WARTHOG] Miner: {miner[:20]}... DENIED - fingerprint failed, no dual-mining bonus")
        else:
            try:
                verified, bonus_tier, wart_reason = verify_warthog_proof(warthog_proof, miner)
                warthog_bonus = effective_warthog_bonus(bonus_tier if verified else 1.0)
                _wart_epoch = slot_to_epoch(current_slot())
                with sqlite3.connect(DB_PATH) as wart_conn:
                    record_warthog_proof(wart_conn, miner, _wart_epoch, warthog_proof, verified, warthog_bonus, wart_reason)
                print(f"[WARTHOG] Miner: {miner[:20]}... verified={verified} bonus={warthog_bonus}x reason={wart_reason}")
            except Exception as _we:
                print(f"[WARTHOG] Verification error for {miner[:20]}...: {_we}")
                warthog_bonus = 1.0

    # Record successful attestation (with fingerprint status)
    # Store the Ed25519 signing pubkey for enrollment signature verification
    # Compute entropy score for museum/antiquity system
    entropy_score = 0.0
    if HW_PROOF_AVAILABLE:
        try:
            _, proof_result = server_side_validation(data)
            entropy_score = proof_result.get("entropy_score", 0.0)
        except Exception:
            pass

    record_attestation_success(miner, device, fingerprint_passed, client_ip, signals=signals, fingerprint=fingerprint, signing_pubkey=pin_pubkey, entropy_score=entropy_score)

    temporal_review = {"score": 1.0, "review_flag": False, "reason": "insufficient_history", "flags": [], "check_scores": {}}
    try:
        with closing(sqlite3.connect(DB_PATH)) as tconn:
            temporal_review = validate_temporal_consistency(fetch_miner_fingerprint_sequence(tconn, miner))
    except Exception as _te:
        print(f"[TEMPORAL] Warning: {_te}")

    # SYBIL-GUARD: advance new-miner probation. Runs after
    # record_attestation_success (history includes this attestation) and before
    # the welcome bonus and auto-enroll, which both consult the result.
    probation_status = _sybil_guard_observe(
        miner, fingerprint if isinstance(fingerprint, dict) else {},
        client_ip, fingerprint_passed,
        nonce=nonce, measurement_binding=data.get("measurement_binding"),
    )

    # Update warthog_bonus in attestation record.
    # Written unconditionally: warthog_bonus describes THIS attestation, and
    # record_attestation_success() does not carry the column in its upsert. A
    # `> 1.0` guard here would make the column a one-way ratchet — a miner that
    # stops dual-mining, or that starts failing the fingerprint gate above,
    # would keep the multiplier forever and dilute every honest miner's share
    # of the fixed epoch pot in calculate_epoch_rewards_time_aged().
    try:
        with closing(sqlite3.connect(DB_PATH)) as wb_conn:
            wb_conn.execute(
                "UPDATE miner_attest_recent SET warthog_bonus=? WHERE miner=?",
                (warthog_bonus, miner)
            )
            wb_conn.commit()
    except Exception:
        pass  # Column may not exist yet

    # Record MACs if provided
    if macs:
        record_macs(miner, macs)

    # Check for welcome bonus (first attestation). Only a miner that PASSED the
    # hardware fingerprint earns it: a VM/emulator/missing-fingerprint attest is
    # still recorded (zero reward weight) but must not drain founder_community.
    if fingerprint_passed:
        _check_welcome_bonus(miner, probation_status)  # SYBIL-GUARD: paid at probation exit

    # Header-key identities refused during auto-enroll (surfaced in the response
    # so a miner can see why its wallet has no header key; attestation still succeeds).
    header_key_skipped = []

    # AUTO-ENROLL: Automatically enroll miner in current epoch on successful attestation
    # This eliminates the need for miners to make a separate POST /epoch/enroll call
    try:
        epoch = slot_to_epoch(current_slot())
        _device2 = dict(device or {})
        _miner_lower2 = miner.lower() if isinstance(miner, str) else ""
        if any(tag in _miner_lower2 for tag in ["mac-mini", "macbook", "imac", "-m1-", "-m2-", "-m3-", "-m4-", "apple"]):
            _device2.setdefault("platform_system", "Darwin")
        if any(tag in _miner_lower2 for tag in ["power8", "ppc", "powerpc", "g4-", "g5-", "dual-g4"]):
            if not _device2.get("machine"):
                _device2["machine"] = "ppc64le" if "power8" in _miner_lower2 else "ppc"
        verified_device = derive_verified_device(_device2, fingerprint if isinstance(fingerprint, dict) else {}, fingerprint_passed)
        reward_device = _derive_enroll_weight_device(
            verified_device,
            fingerprint if isinstance(fingerprint, dict) else {},
            fingerprint_passed=fingerprint_passed,
            measurement_report_verified=canonical_payload_verified,
        )
        family = reward_device["device_family"]
        arch_for_weight = reward_device["device_arch"]
        hw_weight = HARDWARE_WEIGHTS.get(family, {}).get(arch_for_weight, HARDWARE_WEIGHTS.get(family, {}).get("default", 1.0))
        # The temporal score used to be computed and then discarded into a log
        # line, so a miner contradicting its own measurement history still
        # collected the full antiquity premium. Gate the bonus on it.
        hw_weight_raw = hw_weight
        hw_weight = apply_temporal_consistency_to_weight(hw_weight, temporal_review, probation_status)

        # RIP-309c phase 0: observe only. Record whether this submission bound
        # its measurement to the challenge, so fleet adoption can be measured
        # before anything depends on it. Deliberately NOT enforced here: a hard
        # cutover is what made the unsigned-attestation change unmergeable, and
        # the fleet includes vintage clients that are slow to update. When
        # adoption is high enough, an unbound submission should lose part of
        # the bonus through the temporal gate above, not be rejected.
        measurement_binding_verdict = verify_measurement_binding(
            nonce, data.get("measurement_binding")
        )
        if measurement_binding_verdict.get("state") not in ("absent", "bound"):
            app.logger.warning(
                f"[MEASUREMENT-BINDING] {miner[:20]}... "
                f"state={measurement_binding_verdict.get('state')} "
                f"reason={measurement_binding_verdict.get('reason')}"
            )
        miner_id = _attest_valid_miner(data.get("miner_id")) or miner

        if sybil_guard.should_defer_enrollment(probation_status):
            raise _EnrollmentDeferred(miner)

        with closing(sqlite3.connect(DB_PATH)) as enroll_conn:
            _fp_for_rotation = fingerprint if isinstance(fingerprint, dict) else {}
            rotation_eval = evaluate_rotating_fingerprint_checks(
                enroll_conn,
                epoch,
                _fp_for_rotation,
                device_arch=arch_for_weight,
                micro_accepted=_micro_accepted_for_rotation(
                    arch_for_weight, _fp_for_rotation, device
                ),
            )
            if not fingerprint_passed:
                enroll_weight_units = FAILED_FINGERPRINT_WEIGHT_UNITS
            else:
                enroll_weight_units = epoch_weight_to_units(hw_weight * rotation_eval["active_ratio"])
            enroll_weight = epoch_weight_units_to_display(enroll_weight_units)
            enroll_conn.execute(
                "INSERT OR IGNORE INTO balances (miner_pk, balance_rtc) VALUES (?, 0)",
                (miner,)
            )
            # FIX: Use INSERT OR IGNORE for epoch_enroll to prevent a later
            # low-weight (e.g. fingerprint-failed) attestation from overwriting
            # a prior high-weight enrollment within the same epoch. This avoids
            # "attestation overwrite causes prior-epoch reward loss".
            # First write wins, so an unproven failure must not claim the row of
            # a miner that has passed before: it would zero the owner's epoch.
            if not fingerprint_passed and passed_before and not identity_proven:
                print(f"[AUTO-ENROLL] {miner[:20]}... unproven failed attestation; "
                      f"epoch {epoch} enrollment left open")
            else:
                enroll_conn.execute(
                    "INSERT OR IGNORE INTO epoch_enroll (epoch, miner_pk, weight) VALUES (?, ?, ?)",
                    (epoch, miner, enroll_weight_units)
                )
            if sybil_guard.needs_review(probation_status):
                if not fingerprint_passed:
                    _would_be_units = FAILED_FINGERPRINT_WEIGHT_UNITS
                else:
                    _would_be_units = epoch_weight_to_units(
                        apply_temporal_consistency_to_weight(
                            hw_weight_raw, temporal_review,
                            sybil_guard.unguarded_status(probation_status),
                        ) * rotation_eval["active_ratio"]
                    )
                _sybil_guard_hold_enrollment(
                    enroll_conn, epoch, miner, _would_be_units, probation_status,
                )
            header_pubkey = _valid_ed25519_pubkey_hex(pubkey_hex) or _valid_ed25519_pubkey_hex(miner)
            if header_pubkey:
                # Lottery participation and header authorization use the
                # attested wallet (`miner`). Keep the client-local miner_id as
                # a compatibility alias, but always register the canonical
                # chain identity too. RTC-address identities only accept a key
                # that derives to them (see _register_header_key_identities).
                _register_header_key_identities(
                    enroll_conn, header_pubkey, (miner, miner_id), skipped=header_key_skipped
                )
            enroll_conn.commit()

        # Issue #19 temporal consistency only sets a review flag (no hard-fail).
        if temporal_review.get("review_flag"):
            app.logger.warning(
                f"[TEMPORAL-REVIEW] {miner[:20]}... flags={temporal_review.get('flags', [])} "
                f"score={temporal_review.get('score')} weight {hw_weight_raw:.3f} -> {hw_weight:.3f}"
            )

        app.logger.info(
            f"[RIP-309] epoch={epoch} miner={miner[:20]}... nonce={rotation_eval['measurement_nonce'][:16]} "
            f"prev_hash={rotation_eval['previous_epoch_block_hash'][:16]} "
            f"active={rotation_eval['active_checks']} passed={rotation_eval['passed_active_checks']} "
            f"failed={rotation_eval['failed_active_checks']} ratio={rotation_eval['active_ratio']:.3f}"
        )
        app.logger.info(
            f"[AUTO-ENROLL] {miner[:20]}... enrolled epoch {epoch} weight={enroll_weight} family={family} "
            f"arch={arch_for_weight} hw_weight={hw_weight} active_ratio={rotation_eval['active_ratio']:.3f}"
        )
    except _EnrollmentDeferred:
        app.logger.warning(
            f"[SYBIL-GUARD] {miner[:20]}... enrollment deferred: probation status unavailable "
            f"and establishment unknown (next attestation retries)")
    except Exception as e:
        app.logger.error(f"[AUTO-ENROLL] Error enrolling {miner[:20]}...: {e}")

    # Phase 1: Hardware Proof Validation (Logging Only)
    if HW_PROOF_AVAILABLE:
        try:
            is_valid, proof_result = server_side_validation(data)
            print(f"[HW_PROOF] Miner: {miner}")
            print(f"[HW_PROOF]   Tier: {proof_result.get('antiquity_tier', 'unknown')}")
            print(f"[HW_PROOF]   Multiplier: {proof_result.get('reward_multiplier', 0.0)}")
            print(f"[HW_PROOF]   Entropy: {proof_result.get('entropy_score', 0.0):.3f}")
            print(f"[HW_PROOF]   Confidence: {proof_result.get('confidence', 0.0):.3f}")
            if proof_result.get('warnings'):
                print(f"[HW_PROOF]   Warnings: {proof_result['warnings']}")
        except Exception as e:
            print(f"[HW_PROOF] ERROR: {e}")

    # Generate ticket ID
    ticket_id = f"ticket_{secrets.token_hex(16)}"

    with closing(sqlite3.connect(DB_PATH)) as c:
        c.execute(
            "INSERT INTO tickets (ticket_id, expires_at, commitment) VALUES (?, ?, ?)",
            (ticket_id, int(time.time()) + 3600, str(report.get('commitment', '')))
        )
        c.commit()

    return jsonify({
        "ok": True,
        "ticket_id": ticket_id,
        "status": "accepted",
        "device": device,
        "fingerprint_passed": fingerprint_passed,
        "temporal_review_flag": bool(temporal_review.get("review_flag")),
        # SYBIL-GUARD: tells a new miner why it is not yet earning the vintage
        # multiplier / welcome bonus and what it still needs.
        "probation": sybil_guard.public_status(probation_status),
        # RIP-309c: tells a client whether its measurement was bound to the
        # challenge, and what workload the NEXT round expects. A client can
        # adopt binding without a coordinated release by reading this.
        "measurement_binding_state": measurement_binding_verdict.get("state"),
        "measurement_workload_next": derive_measurement_workload(nonce),
        "macs_recorded": len(macs) if macs else 0,
        "warthog_bonus": warthog_bonus,
        **({"header_key_skipped": header_key_skipped} if header_key_skipped else {}),
    })

# ============= EPOCH ENDPOINTS =============

@app.route('/epoch', methods=['GET'])
def get_epoch():
    """Get current epoch info"""
    slot = current_slot()
    epoch = slot_to_epoch(slot)
    epoch_gauge.set(epoch)

    with sqlite3.connect(DB_PATH) as c:
        enrolled = c.execute(
            "SELECT COUNT(*) FROM epoch_enroll WHERE epoch = ?",
            (epoch,)
        ).fetchone()[0]
        # Reuse this connection - `enrolled_miners` alone cannot distinguish a
        # healthy chain from one that has been enrolling miners and paying
        # none of them for 84 days, which is what happened in 2026.
        settlement_lag, last_settled = _settlement_lag_epochs(
            conn=c, now_epoch=epoch
        )

    return jsonify({
        "epoch": epoch,
        "slot": slot,
        "epoch_pot": PER_EPOCH_RTC,
        "enrolled_miners": enrolled,
        "blocks_per_epoch": EPOCH_SLOTS,
        "total_supply_rtc": TOTAL_SUPPLY_RTC,
        "settlement_lag_epochs": settlement_lag,
        "last_settled_epoch": last_settled
    })

@app.route('/epoch/proposer-duty-calendar', methods=['GET'])
def get_proposer_duty_calendar():
    """Return the deterministic round-robin proposer duty calendar."""
    from proposer_duty_calendar import build_proposer_duty_calendar, parse_peer_config

    slot = current_slot()
    epoch = slot_to_epoch(slot)
    node_id = os.environ.get("RC_NODE_ID", "node1")
    peers = parse_peer_config(os.environ.get("RC_P2P_PEERS", ""))

    try:
        lookahead = int(request.args.get("lookahead", 12))
    except (TypeError, ValueError):
        return jsonify({"error": "lookahead must be an integer"}), 400
    try:
        history_limit = int(request.args.get("history_limit", 8))
    except (TypeError, ValueError):
        return jsonify({"error": "history_limit must be an integer"}), 400

    if lookahead < 0 or lookahead > 256:
        return jsonify({"error": "lookahead must be between 0 and 256"}), 400
    if history_limit < 0 or history_limit > 256:
        return jsonify({"error": "history_limit must be between 0 and 256"}), 400

    return jsonify(
        build_proposer_duty_calendar(
            current_epoch=epoch,
            node_id=node_id,
            peers=peers,
            db_path=DB_PATH,
            lookahead=lookahead,
            history_limit=history_limit,
        )
    )

@app.route('/epoch/enroll', methods=['POST'])
def enroll_epoch():
    """Enroll in current epoch"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON body"}), 400

    # Extract client IP (handle nginx proxy)
    client_ip = get_client_ip()
    miner_pk = data.get('miner_pubkey')
    miner_id = data.get('miner_id', miner_pk)  # Use miner_id if provided

    if not miner_pk:
        return jsonify({"error": "Missing miner_pubkey"}), 400

    # SECURITY: Verify Ed25519 signature on enrollment request if present.
    # The rustchain-miner signs (miner_pubkey|miner_id|epoch) using the SAME
    # Ed25519 keypair from its most recent attestation.  The node stores the
    # attestation signing public key in miner_attest_recent.signing_pubkey and
    # verifies the enrollment signature against it.  This proves the enrollment
    # caller is the same entity that performed the attestation, closing the
    # unauthorized-enrollment / miner_id-hijack vector.
    # Unsigned enrollment is rejected by default. Operators running private
    # legacy migrations can temporarily set ENROLL_ALLOW_UNSIGNED_LEGACY=1.
    # SECURITY (#6123): Validate signature/public_key types before .strip()/.lower()
    _raw_sig = data.get('signature')
    _raw_pubkey = data.get('public_key')
    if _raw_sig is not None and not isinstance(_raw_sig, str):
        return jsonify({
            "ok": False,
            "error": "INVALID_SIGNATURE_TYPE",
            "message": "Field 'signature' must be a string",
            "code": "INVALID_SIGNATURE_TYPE",
        }), 400
    if _raw_pubkey is not None and not isinstance(_raw_pubkey, str):
        return jsonify({
            "ok": False,
            "error": "INVALID_PUBLIC_KEY_TYPE",
            "message": "Field 'public_key' must be a string",
            "code": "INVALID_PUBLIC_KEY_TYPE",
        }), 400
    sig_hex = (_raw_sig or '').strip().lower()
    pubkey_hex = (_raw_pubkey or '').strip().lower()
    epoch = slot_to_epoch(current_slot())

    if sig_hex and pubkey_hex:
        if HAVE_NACL:
            # Look up the signing pubkey stored during the miner's attestation
            stored_pubkey = None
            try:
                with sqlite3.connect(DB_PATH) as lk_conn:
                    row = lk_conn.execute(
                        "SELECT signing_pubkey FROM miner_attest_recent WHERE miner = ?",
                        (miner_pk,)
                    ).fetchone()
                    if row and row[0]:
                        stored_pubkey = row[0]
            except Exception:
                pass  # Column may not exist yet (pre-migration)

            if stored_pubkey:
                # Verify enrollment pubkey matches the attestation pubkey
                if pubkey_hex != stored_pubkey:
                    print(f"[ENROLL/SIG] PUBKEY MISMATCH: enrollment pubkey != "
                          f"attestation pubkey for {miner_pk[:20]}...")
                    return jsonify({
                        "ok": False,
                        "error": "pubkey_mismatch",
                        "message": "The provided public key does not match the attestation signing key",
                        "code": "PUBKEY_MISMATCH",
                    }), 400

                # Verify signature over (miner_pubkey|miner_id|epoch)
                enroll_message = '{}|{}|{}'.format(miner_pk, miner_id, epoch)
                if not verify_rtc_signature(pubkey_hex, enroll_message.encode('utf-8'), sig_hex):
                    print(f"[ENROLL/SIG] INVALID SIGNATURE: miner_pk={miner_pk[:20]}...")
                    return jsonify({
                        "ok": False,
                        "error": "invalid_enrollment_signature",
                        "message": "Ed25519 signature verification failed",
                        "code": "INVALID_ENROLLMENT_SIGNATURE",
                    }), 400
            else:
                if not ENROLL_ALLOW_UNSIGNED_LEGACY:
                    logging.warning(
                        "[ENROLL/SIG] REJECTED: no stored attestation signing "
                        "pubkey for %s...",
                        miner_pk[:20],
                    )
                    return jsonify({
                        "ok": False,
                        "error": "enrollment_signing_key_required",
                        "message": (
                            "No attestation signing key is stored for this miner. "
                            "Re-attest with signature/public_key before enrolling."
                        ),
                        "code": "ENROLLMENT_SIGNING_KEY_REQUIRED",
                    }), 412

                # No stored signing pubkey — legacy private-node escape hatch.
                logging.warning(
                    "[ENROLL/SIG] No stored signing pubkey for %s... "
                    "(legacy attestation — accepting unverified path)",
                    miner_pk[:20],
                )
        else:
            # pynacl not available but signature provided — fail-closed.
            print("[ENROLL/SIG] REJECTED: pynacl not installed — cannot verify "
                  "enrollment signature")
            return jsonify({
                "ok": False,
                "error": "ed25519_unavailable",
                "message": (
                    "Ed25519 signature was provided but pynacl is not installed "
                    "on the node. Install pynacl to verify signed enrollment."
                ),
                "code": "ED25519_UNAVAILABLE",
            }), 503
    elif sig_hex or pubkey_hex:
        # Only one of signature/public_key provided — malformed request
        return jsonify({
            "ok": False,
            "error": "incomplete_signature",
            "message": "Both signature and public_key are required for signed enrollment",
            "code": "INCOMPLETE_SIGNATURE",
        }), 400
    else:
        if not ENROLL_ALLOW_UNSIGNED_LEGACY:
            logging.warning(
                "[ENROLL/SIG] REJECTED unsigned enrollment for %s...",
                miner_pk[:20],
            )
            return jsonify({
                "ok": False,
                "error": "signed_enrollment_required",
                "message": (
                    "Epoch enrollment requires signature/public_key ownership "
                    "proof. Re-attest with a signing key and submit a signed "
                    "enrollment request."
                ),
                "code": "SIGNED_ENROLLMENT_REQUIRED",
            }), 401

        # No signature — legacy private-node escape hatch.
        logging.warning(
            "[ENROLL/SIG] UNSIGNED enrollment accepted for %s... "
            "(ENROLL_ALLOW_UNSIGNED_LEGACY=1; upgrade miner to signed flow)",
            miner_pk[:20],
        )

    # RIP-0146b: Enforce attestation + MAC requirements
    allowed, check_result = check_enrollment_requirements(miner_pk)
    if not allowed:
        # RIP-0149: Track rejection reason
        global ENROLL_REJ
        reason = check_result.get('error', 'unknown')
        ENROLL_REJ[reason] = ENROLL_REJ.get(reason, 0) + 1
        return jsonify(check_result), 412

    # RIP-PoA Phase 2: failed fingerprints are tracked but receive zero rewards.
    fingerprint_failed = check_result.get('fingerprint_failed', False)

    with sqlite3.connect(DB_PATH) as c:
        # Calculate weight based on hardware.
        # SECURITY: derive the reward multiplier from the hardware the miner
        # actually attested + fingerprinted (miner_attest_recent), NOT the
        # caller-supplied `device` in the request body. The enrollment
        # signature only covers (miner_pubkey|miner_id|epoch), so trusting body
        # `device` let a miner that attested on ordinary x86 (0.8x) enroll
        # claiming e.g. ARM 'arm2' (4.0x) and collect a ~5x inflated share of
        # the fixed epoch reward pot.
        family, arch = resolve_enroll_weight_device(c, miner_pk, data)
        hw_weight = HARDWARE_WEIGHTS.get(family, {}).get(arch, 1.0)
        # Gate the antiquity bonus on consistency here too. Enrollment is the
        # path that actually sets epoch weight, so leaving it ungated would
        # make the attestation-side gate cosmetic: a miner could fail the
        # temporal check on attest and still enroll at the full premium.
        # Keyed on the same stored miner id the weight itself is derived from.
        # miner_fingerprint_history is keyed on the same identifier
        # resolve_enroll_weight_device reads miner_attest_recent by, so the
        # history consulted here is the history of the hardware the weight was
        # derived from. No rows yields "insufficient_history", which withholds
        # part of the bonus rather than failing the enrollment.
        _temporal_enroll = validate_temporal_consistency(
            fetch_miner_fingerprint_sequence(c, miner_pk)
        )
        # SYBIL-GUARD: read-only probation lookup; enrollment never advances
        # probation (only attestations do). Unknown -> probation (fail closed).
        try:
            _probation_enroll = sybil_guard.get_probation_status(c, miner_pk)
        except Exception as _pe:
            print(f"[SYBIL-GUARD] enroll status read failed for {miner_pk[:20]}: {_pe}")
            _probation_enroll = sybil_guard.fallback_status(c, miner_pk)
        if sybil_guard.should_defer_enrollment(_probation_enroll):
            return jsonify({
                "ok": False, "error": "enrollment_deferred",
                "hint": "probation status temporarily unavailable; retry",
            }), 503
        _hw_weight_raw_enroll = hw_weight
        hw_weight = apply_temporal_consistency_to_weight(hw_weight, _temporal_enroll, _probation_enroll)

        _enroll_fp = resolve_enroll_fingerprint(c, miner_pk, data)
        rotation_eval = evaluate_rotating_fingerprint_checks(
            c,
            epoch,
            # Fall back to the stored attestation fingerprint when the enroll
            # body omits one, so a signed-but-fingerprint-less enrollment does
            # not collapse to zero weight under the rotating check.
            _enroll_fp,
            # Server-derived arch from resolve_enroll_weight_device, never the
            # request body: otherwise a miner could self-select which checks
            # it is excused from.
            device_arch=arch,
            micro_accepted=_micro_accepted_for_rotation(
                arch, _enroll_fp, data.get("device") if isinstance(data, dict) else None
            ),
        )
        if fingerprint_failed:
            weight_units = FAILED_FINGERPRINT_WEIGHT_UNITS
            weight = epoch_weight_units_to_display(weight_units)
            print(f"[ENROLL] Miner {miner_pk[:16]}... fingerprint FAILED - weight: {weight}")
        else:
            weight_units = epoch_weight_to_units(hw_weight * rotation_eval['active_ratio'])
            weight = epoch_weight_units_to_display(weight_units)

        # Ensure miner has balance entry
        c.execute(
            "INSERT OR IGNORE INTO balances (miner_pk, balance_rtc) VALUES (?, 0)",
            (miner_pk,)
        )

        # Enroll in epoch
        # FIX: Use INSERT OR IGNORE to prevent external actors from downgrading
        # a miner's epoch weight via repeated /epoch/enroll calls. The first
        # enrollment in an epoch wins (whether from auto-enroll or explicit).
        # This closes the "zero-weight miner reward distortion" vector where an
        # attacker could overwrite a legitimate miner's weight (e.g. 2.5) with
        # a near-zero value (1e-9) by calling this endpoint with failed-fingerprint
        # or default device data.
        c.execute(
            "INSERT OR IGNORE INTO epoch_enroll (epoch, miner_pk, weight) VALUES (?, ?, ?)",
            (epoch, miner_pk, weight_units)
        )
        if sybil_guard.needs_review(_probation_enroll):
            if fingerprint_failed:
                _would_be_units = FAILED_FINGERPRINT_WEIGHT_UNITS
            else:
                _would_be_units = epoch_weight_to_units(
                    apply_temporal_consistency_to_weight(
                        _hw_weight_raw_enroll, _temporal_enroll,
                        sybil_guard.unguarded_status(_probation_enroll),
                    ) * rotation_eval['active_ratio']
                )
            _sybil_guard_hold_enrollment(c, epoch, miner_pk, _would_be_units, _probation_enroll)

        # Register a real Ed25519 pubkey for block-header verification when available.
        header_pubkey = _valid_ed25519_pubkey_hex(pubkey_hex) or _valid_ed25519_pubkey_hex(miner_pk)
        header_key_skipped = []
        if header_pubkey:
            # miner_id is caller-supplied; RTC-address identities only accept a
            # key that derives to them (see _register_header_key_identities).
            _register_header_key_identities(
                c, header_pubkey, (miner_pk, miner_id), skipped=header_key_skipped
            )

    app.logger.info(
        f"[RIP-309] epoch={epoch} miner={miner_pk[:20]}... nonce={rotation_eval['measurement_nonce'][:16]} "
        f"prev_hash={rotation_eval['previous_epoch_block_hash'][:16]} active={rotation_eval['active_checks']} "
        f"passed={rotation_eval['passed_active_checks']} failed={rotation_eval['failed_active_checks']} "
        f"ratio={rotation_eval['active_ratio']:.3f}"
    )

    # RIP-0149: Track successful enrollment
    global ENROLL_OK
    ENROLL_OK += 1

    return jsonify({
        "ok": True,
        "epoch": epoch,
        "weight": weight,
        "hw_weight": hw_weight if 'hw_weight' in dir() else weight,
        "measurement_nonce": rotation_eval['measurement_nonce'],
        "active_fingerprint_checks": rotation_eval['active_checks'],
        "active_fingerprint_pass_count": rotation_eval['active_pass_count'],
        "active_fingerprint_total": rotation_eval['active_total'],
        "fingerprint_failed": fingerprint_failed if 'fingerprint_failed' in dir() else False,
        "miner_pk": miner_pk,
        "miner_id": miner_id,
        **({"header_key_skipped": header_key_skipped} if header_key_skipped else {}),
    })

# ============= RIP-0173: LOTTERY/ELIGIBILITY ORACLE =============

def vrf_is_selected(miner_pk: str, slot: int) -> bool:
    """Deterministic VRF-based selection for a given miner and slot"""
    epoch = slot_to_epoch(slot)

    # Get miner weight from enrollment
    with sqlite3.connect(DB_PATH) as c:
        row = c.execute(
            "SELECT weight FROM epoch_enroll WHERE epoch = ? AND miner_pk = ?",
            (epoch, miner_pk)
        ).fetchone()

        if not row:
            return False  # Not enrolled

        weight = normalize_epoch_weight_units(row[0])
        if weight <= 0:
            return False

        # Get all enrolled miners for this epoch
        raw_miners = c.execute(
            "SELECT miner_pk, weight FROM epoch_enroll WHERE epoch = ?",
            (epoch,)
        ).fetchall()
        all_miners = []
        for pk, stored_weight in raw_miners:
            normalized_weight = normalize_epoch_weight_units(stored_weight)
            if normalized_weight > 0:
                all_miners.append((pk, normalized_weight))

    if not all_miners:
        return False

    # Simple deterministic weighted selection using hash
    # In production, this would use proper VRF signatures
    seed = f"{CHAIN_ID}:{slot}:{epoch}".encode()
    hash_val = hashlib.sha256(seed).digest()

    # Convert first 8 bytes to int for randomness
    rand_val = int.from_bytes(hash_val[:8], 'big')

    # Calculate cumulative fixed-point weights
    total_weight = sum(w for _, w in all_miners)
    if total_weight <= 0:
        return False
    threshold = rand_val % total_weight

    cumulative = 0
    for pk, w in all_miners:
        cumulative += w
        if pk == miner_pk and cumulative >= threshold:
            return True
        if cumulative >= threshold:
            return False

    return False

@app.route('/lottery/eligibility', methods=['GET'])
def lottery_eligibility():
    """RIP-200: Round-robin eligibility check"""
    miner_id = request.args.get('miner_id')
    if not miner_id:
        return jsonify({"error": "miner_id required"}), 400

    current = current_slot()
    current_ts = int(time.time())

    # Import round-robin check
    from rip_200_round_robin_1cpu1vote import check_eligibility_round_robin
    result = check_eligibility_round_robin(DB_PATH, miner_id, current, current_ts)
    
    # Add slot for compatibility
    result['slot'] = current
    return jsonify(result)

def _header_keys_max_per_identity():
    """Cap on header keys retained per identity — bounds storage and the per-header
    verify-any cost, and ages out stale/rotated keys. Fail-safe on bad env."""
    raw = os.environ.get("RC_MAX_HEADER_KEYS_PER_IDENTITY", "")
    if raw in (None, ""):
        return 8
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return 8
    return val if val >= 1 else 8


def _header_key_strict_bootstrap():
    """Strict header-key bootstrap (T1.1 fix). When on, a NAMED/legacy identity's
    FIRST header key must be pre-approved in ``miner_header_bootstrap`` (seeded via
    the admin-gated /miner/headerkey), closing the trust-on-first-use race where any
    self-signed attestation could grab a never-keyed identity's first key.

    Default OFF for one release so the fleet migrates without a flag-day; flip on
    (RC_HEADER_KEY_STRICT_BOOTSTRAP=1) once current producers are seeded."""
    return (os.environ.get("RC_HEADER_KEY_STRICT_BOOTSTRAP", "0").strip().lower()
            in ("1", "true", "yes", "on"))


def _in_bootstrap_allowlist(conn, identity, pubkey):
    """True if (identity, pubkey) was pre-approved for first-key bootstrap."""
    try:
        return conn.execute(
            "SELECT 1 FROM miner_header_bootstrap WHERE miner_id=? AND pubkey_hex=?",
            (identity, pubkey),
        ).fetchone() is not None
    except Exception as exc:
        # Fail closed, but surface infra errors (missing table / locked DB) so a
        # blanket strict-mode denial is not mistaken for a clean auth decision.
        logging.warning(f"[header-key] bootstrap allowlist lookup failed for {str(identity)[:24]!r}: {exc!r}")
        return False


# Any-case RTC address shape. Node-derived addresses are lowercase (see
# _is_rtc_hex_address), but for header-key binding we treat EVERY string shaped
# like an RTC address as a wallet identity, so a mixed/upper-case look-alike of a
# real wallet can never be TOFU-bound to an arbitrary key either.
_RTC_ADDRESS_SHAPE_RE = re.compile(r"^RTC[0-9a-f]{40}$", re.IGNORECASE)


def _is_rtc_address_shaped(identity):
    """True for any string shaped like an RTC wallet address (RTC + 40 hex, any case)."""
    return bool(isinstance(identity, str) and _RTC_ADDRESS_SHAPE_RE.fullmatch(identity))


def _rtc_identity_header_key_permitted(conn, identity, pubkey):
    """Header-key binding rule for RTC-address identities (wallet identities).

    Returns True when ``identity`` is NOT an RTC-address-shaped string (named
    aliases are governed by ``_header_key_authorized``'s bootstrap rules), or when
    the RTC identity may legitimately carry ``pubkey``:
      * ``address_from_pubkey(pubkey)`` equals ``identity`` case-insensitively
        (cryptographic ownership), or
      * the exact (identity, pubkey) pair is already registered (idempotent
        re-register of pre-existing rows, e.g. legacy compatibility aliases), or
      * the exact pair is admin-preapproved in ``miner_header_bootstrap``.
    There is deliberately NO trust-on-first-use for RTC identities: they are
    self-certifying, so a key that does not derive to the address proves nothing
    about who controls that wallet.
    """
    if not _is_rtc_address_shaped(identity):
        return True
    if not pubkey:
        return False
    try:
        # Case-insensitive: a case variant of the key's OWN address is still that
        # holder's wallet; a foreign address can never match.
        if address_from_pubkey(pubkey).lower() == identity.lower():
            return True
    except Exception:
        pass  # malformed pubkey hex -> cannot derive; fall through to explicit pairs
    try:
        if conn.execute(
            "SELECT 1 FROM miner_header_keys WHERE miner_id=? AND pubkey_hex=?",
            (identity, pubkey),
        ).fetchone() is not None:
            return True
    except Exception as exc:
        # Do not treat a lookup failure as "pair absent"; still honour an
        # admin pre-approval. Fail closed only if neither source can confirm.
        logging.warning(f"[header-key] existing-pair lookup failed for {str(identity)[:24]!r}: {exc!r}")
    return _in_bootstrap_allowlist(conn, identity, pubkey)


def _header_key_authorized(conn, identity, pubkey):
    """Authorize registering ``pubkey`` as a block-header key for ``identity``.

    SECURITY (header-key takeover): ``miner_header_keys`` is the trust anchor for
    block-header verification — a header is accepted if signed by ANY registered
    key for the identity. The enroll path's inputs are caller-controlled: an
    attestation's Ed25519 signature only proves the holder of ``pubkey`` signed
    ``miner_id|miner|nonce|commitment``; it does NOT prove ``pubkey`` is authorized
    for the named identity (there is no ``address_from_pubkey(pubkey) == identity``
    check upstream, the challenge nonce is not miner-bound, and unsigned
    attestations are accepted). Without this guard a third party can attest as
    another wallet with their own key and ADD their key to that wallet's valid-key
    set -> block-header forgery for an identity they do not control.

    Authorization rules:
      * Self-authenticating identity — the RTC address derives from the pubkey
        (``address_from_pubkey(pubkey) == identity``) or the identity *is* the raw
        pubkey: always allowed (only the rightful holder can present a matching key,
        and key rotation/multi-device for that holder still works).
      * RTC-address identity (``RTC`` + 40 hex, any case) whose address does NOT
        derive from ``pubkey``: NEVER trust-on-first-use, regardless of
        RC_HEADER_KEY_STRICT_BOOTSTRAP. Allowed only for an already-registered
        (identity, pubkey) pair (idempotent; keeps pre-existing compatibility-alias
        rows working) or an admin-preapproved pair in ``miner_header_bootstrap``.
        The enroll/attest ``miner_id`` alias is caller-supplied, so without this
        rule any caller could bind their own key to a never-keyed wallet and sign
        headers as that wallet.
      * Named/legacy identity (not derivable from any key, e.g. ``power8-s824-sophia``):
        first-key BOOTSTRAP is gated by ``_header_key_strict_bootstrap()`` — under
        strict mode the key must be pre-approved in ``miner_header_bootstrap``
        (admin-seeded), closing the T1.1 trust-on-first-use takeover race; under the
        staged-rollout default it keeps legacy first-write-wins. Re-registering an
        already-registered (identity, pubkey) pair is always idempotent; an attacker
        can never ADD a new key to an already-established identity.

    Residual (T1.1, documented): while RC_HEADER_KEY_STRICT_BOOTSTRAP is off, the
    FIRST key for a never-keyed NAMED alias (e.g. a new ``modern-foo``) is still
    first-write-wins, because named aliases are not self-certifying and the
    legacy/pool compatibility flow depends on it. Closing that requires seeding
    real producers via /miner/headerkey and enabling strict bootstrap.
    """
    if not pubkey:
        return False
    try:
        if identity == pubkey or address_from_pubkey(pubkey) == identity:
            return True
    except Exception:
        # Malformed pubkey hex -> not self-authenticating; fall through.
        pass
    if _is_rtc_address_shaped(identity):
        # Wallet identity whose address does not derive from this key: no TOFU.
        return _rtc_identity_header_key_permitted(conn, identity, pubkey)
    existing = conn.execute(
        "SELECT pubkey_hex FROM miner_header_keys WHERE miner_id=?", (identity,)
    ).fetchall()  # fetchall-ok: bounded-by-schema (capped by _prune_header_keys)
    if not existing:
        # Bootstrap the first key for a named identity. Open TOFU here is the
        # residual T1.1 takeover race (a self-signed attestation grabbing a
        # never-keyed identity's first key). Under strict mode the first key must
        # be pre-approved via the admin-gated bootstrap allowlist; otherwise
        # (staged-rollout default) keep legacy first-write-wins.
        if not _header_key_strict_bootstrap():
            return True
        return _in_bootstrap_allowlist(conn, identity, pubkey)
    # Existing keys present: allow an idempotent re-register, OR an admin
    # pre-approved ADDITIONAL key (multi-device / rotation for a named identity,
    # seeded via the admin-gated /miner/headerkey). An attacker cannot reach the
    # allowlist, so allowing allowlisted adds does not reopen the takeover.
    if any(row[0] == pubkey for row in existing):
        return True
    return _in_bootstrap_allowlist(conn, identity, pubkey)


def _prune_header_keys(conn, miner_id):
    """Keep only the most-recently-registered keys for an identity (evict oldest by
    rowid). Bounds verify-any cost and storage, and means a rotated key eventually
    ages out.

    Eviction is NOT an external attack vector: key registration is authenticated —
    /miner/headerkey is admin-gated (RC_ADMIN_KEY) and the enroll path requires an
    owner-valid signature — so a third party cannot register keys for an identity
    they don't control. The only way to evict is to register >cap keys for an
    identity you already control (self-inflicted). A wallet legitimately running
    more than the cap of producing devices should raise RC_MAX_HEADER_KEYS_PER_IDENTITY.
    NOTE: explicit revocation of a specific compromised key is a separate follow-up;
    this only bounds accumulation."""
    conn.execute(
        "DELETE FROM miner_header_keys WHERE miner_id=? AND rowid NOT IN "
        "(SELECT rowid FROM miner_header_keys WHERE miner_id=? ORDER BY rowid DESC LIMIT ?)",
        (miner_id, miner_id, _header_keys_max_per_identity())
    )


def _register_header_key(conn, identity, pubkey):
    """Authorize + register a block-header key for ``identity``; return True if
    registered. Single code path for both enroll sites so they cannot drift into
    asymmetric per-alias state.

    It deliberately does NOT seed the bootstrap allowlist: the allowlist is
    admin-managed only (via the RC_ADMIN_KEY-gated /miner/headerkey or the
    tools/seed_header_bootstrap.py helper). Auto-allowlisting every accepted
    attestation would persist trust-on-first-use keys — including any claimed
    during the strict-off rollout window — into strict mode, which is exactly the
    takeover this guard exists to prevent. The deploy procedure is:
    run default-off, admin-seed the real named producers via /miner/headerkey,
    then enable RC_HEADER_KEY_STRICT_BOOTSTRAP. A rejected registration is
    non-fatal (the miner still attests/mines) and is logged so ops can see
    header-key setup was skipped."""
    if not pubkey:
        return False
    if not _header_key_authorized(conn, identity, pubkey):
        logging.info(
            "[header-key] skipped unauthorized registration: identity=%r pubkey=%s... "
            "(strict_bootstrap=%s)" % (str(identity)[:32], str(pubkey)[:12], _header_key_strict_bootstrap())
        )
        return False
    conn.execute(
        "INSERT OR REPLACE INTO miner_header_keys (miner_id, pubkey_hex) VALUES (?, ?)",
        (identity, pubkey),
    )
    _prune_header_keys(conn, identity)
    return True


def _register_header_key_identities(conn, pubkey, identities, skipped=None):
    """Register ``pubkey`` as a header key for each distinct identity in
    ``identities`` (the canonical chain identity plus the client-local
    ``miner_id`` compatibility alias). Shared by /attest/submit and /epoch/enroll.

    Defense in depth: an RTC-address identity is skipped outright unless the key
    derives to it (or the exact pair is already registered / admin-preapproved),
    independently of ``_header_key_authorized``. The alias is caller-supplied, so
    this keeps a future change to the authorization rules from silently letting a
    caller bind their key to someone else's wallet. Returns the identities that
    were registered; each refused RTC identity is appended to ``skipped`` (if a
    list is given) as ``{"identity": ..., "reason": "rtc_identity_requires_derived_key"}``
    so the endpoint can report it without failing the request."""
    registered = []
    if not pubkey:
        return registered
    for identity in dict.fromkeys(i for i in identities if isinstance(i, str) and i):
        if not _rtc_identity_header_key_permitted(conn, identity, pubkey):
            logging.info(
                "[header-key] refused non-derived key for RTC identity=%r pubkey=%s..."
                % (str(identity)[:32], str(pubkey)[:12])
            )
            if skipped is not None:
                skipped.append({"identity": identity, "reason": "rtc_identity_requires_derived_key"})
            continue
        if _register_header_key(conn, identity, pubkey):
            registered.append(identity)
    return registered


@app.route('/miner/headerkey', methods=['POST'])
def miner_set_header_key():
    """Admin-set or update the header-signing ed25519 public key for a miner.
    Body: {"miner_id":"...","pubkey_hex":"<64 hex chars>"}
    """
    # Simple admin key check
    admin_key = os.getenv("RC_ADMIN_KEY")
    provided_key = request.headers.get("X-API-Key", "")
    if not admin_key or not hmac.compare_digest(provided_key, admin_key):
        return jsonify({"ok":False,"error":"unauthorized"}), 403

    body = request.get_json(force=True, silent=True)
    if not isinstance(body, dict):
        return jsonify({"ok":False,"error":"invalid_json_body"}), 400
    raw_miner_id = body.get("miner_id", "")
    if not isinstance(raw_miner_id, str):
        return jsonify({"ok":False,"error":"invalid miner_id or pubkey_hex"}), 400
    miner_id   = raw_miner_id.strip()
    raw_pubkey_hex = body.get("pubkey_hex", "")
    if not isinstance(raw_pubkey_hex, str):
        return jsonify({"ok":False,"error":"invalid miner_id or pubkey_hex"}), 400
    pubkey_hex = raw_pubkey_hex.strip().lower()
    try:
        pubkey_bytes = bytes.fromhex(pubkey_hex)
    except ValueError:
        pubkey_bytes = b""
    if not miner_id or len(pubkey_bytes) != 32:
        return jsonify({"ok":False,"error":"invalid miner_id or pubkey_hex"}), 400
    # action=revoke retires a key: removes it from BOTH the trust anchor and the
    # bootstrap allowlist (without this, an allowlisted key could re-bootstrap
    # indefinitely after pruning — pruning is a cap, not a retirement mechanism).
    action = body.get("action") or "register"
    if isinstance(action, str):
        action = action.strip().lower()
    if action not in ("register", "revoke"):
        # Reject unknown actions rather than defaulting to register — a typo'd
        # "revoke" must NOT silently add/approve a key.
        return jsonify({"ok": False, "error": "invalid action (expected 'register' or 'revoke')"}), 400
    if action == "revoke":
        with sqlite3.connect(DB_PATH) as db:
            db.execute("DELETE FROM miner_header_keys WHERE miner_id=? AND pubkey_hex=?", (miner_id, pubkey_hex))
            db.execute("DELETE FROM miner_header_bootstrap WHERE miner_id=? AND pubkey_hex=?", (miner_id, pubkey_hex))
            db.commit()
        return jsonify({"ok":True,"revoked":True,"miner_id":miner_id,"pubkey_hex":pubkey_hex})

    with sqlite3.connect(DB_PATH) as db:
        # Composite (miner_id, pubkey_hex) PK: registering a key ADDS it for the
        # identity (multi-device-per-wallet) rather than overwriting the existing one.
        # Re-registering the same pair is idempotent.
        db.execute("INSERT INTO miner_header_keys(miner_id,pubkey_hex) VALUES(?,?) ON CONFLICT(miner_id, pubkey_hex) DO NOTHING", (miner_id, pubkey_hex))
        # Admin registration also pre-approves this key for strict-mode first-key
        # bootstrap (T1.1), so the identity's own attestation then matches.
        db.execute("INSERT OR IGNORE INTO miner_header_bootstrap(miner_id,pubkey_hex) VALUES(?,?)", (miner_id, pubkey_hex))
        _prune_header_keys(db, miner_id)
        db.commit()
    return jsonify({"ok":True,"miner_id":miner_id,"pubkey_hex":pubkey_hex})

@app.route('/admin/attest/key', methods=['POST'])
def admin_attest_key():
    """Admin management of a miner's ATTESTATION signing key (#8016 hardened).

    This is the authenticated unpin/rotate path that closes the lockout attack:
    a real owner who lost a key, or an entry pinned by the wrong party, is fixed
    here. It manages miner_attest_recent.signing_pubkey (the key /epoch/enroll
    verifies against) plus the freeze/generation ledger (attest_key_admin).

    Body: {"miner":"<id>", "action":"status|unpin|set|unfreeze",
           "public_key":"<64 hex>"   # required for action=set
           "note":"<audit note>"}     # optional

      status   — report pinned key, pin_frozen, generation.
      unpin    — clear the pinned key AND set pin_frozen=1 (bump generation). The
                 freeze stops a stranger from immediately public-TOFU re-capturing
                 the identity; re-pin then requires an admin 'set' (or, for a
                 self-certifying RTC-hex address, an admin 'unfreeze' so only the
                 key that derives to the address can re-pin).
      set      — pin an operator-supplied key directly (authoritative rotate/
                 enroll). Clears the freeze. This is the ONLY way a symbolic/legacy
                 name (dual-g4-125, power8-s824-sophia, …) ever gets a pinned key.
      unfreeze — clear pin_frozen without setting a key (allows RTC-hex self-
                 certifying public re-pin to resume).
    """
    gate = _require_admin_request(request)
    if gate is not None:
        return gate

    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"ok": False, "error": "invalid_json_body", "code": "INVALID_JSON_BODY"}), 400
    miner = _attest_valid_miner(body.get("miner"))
    if not miner:
        return jsonify({"ok": False, "error": "invalid_miner", "code": "INVALID_MINER"}), 400
    action = body.get("action")
    action = action.strip().lower() if isinstance(action, str) else ""
    if action not in ("status", "unpin", "set", "unfreeze"):
        return jsonify({"ok": False, "error": "invalid_action",
                        "message": "action must be one of status|unpin|set|unfreeze",
                        "code": "INVALID_ACTION"}), 400

    new_key = None
    if action == "set":
        new_key = _valid_ed25519_pubkey_hex(body.get("public_key"))
        if not new_key:
            return jsonify({"ok": False, "error": "invalid_public_key",
                            "message": "action=set requires a 64-hex-char Ed25519 public_key",
                            "code": "INVALID_PUBLIC_KEY"}), 400

    note = body.get("note")
    note = note.strip()[:256] if isinstance(note, str) else ""
    now = int(time.time())

    with closing(sqlite3.connect(DB_PATH)) as db:
        _ensure_attest_key_admin_table(db)
        # Ensure the target row / column exist so status is meaningful even for a
        # miner that has not attested yet.
        try:
            db.execute("ALTER TABLE miner_attest_recent ADD COLUMN signing_pubkey TEXT")
        except Exception:
            pass
        cur = db.execute(
            "SELECT signing_pubkey FROM miner_attest_recent WHERE miner = ?", (miner,)
        ).fetchone()
        current_key = (cur[0].strip().lower() if cur and cur[0] else None)
        adm = db.execute(
            "SELECT pin_frozen, generation FROM attest_key_admin WHERE miner = ?", (miner,)
        ).fetchone()
        pin_frozen = bool(adm[0]) if adm else False
        generation = int(adm[1]) if adm else 0

        if action == "status":
            return jsonify({"ok": True, "miner": miner, "pinned_pubkey": current_key,
                            "pin_frozen": pin_frozen, "generation": generation})

        if action == "unpin":
            db.execute("UPDATE miner_attest_recent SET signing_pubkey = NULL WHERE miner = ?", (miner,))
            new_frozen, new_key_val = 1, None
        elif action == "set":
            # Direct authoritative write bypasses the COALESCE pin-once guard.
            db.execute(
                "INSERT INTO miner_attest_recent (miner, ts_ok, signing_pubkey) VALUES (?, ?, ?) "
                "ON CONFLICT(miner) DO UPDATE SET signing_pubkey = excluded.signing_pubkey",
                (miner, now, new_key),
            )
            new_frozen, new_key_val = 0, new_key
        else:  # unfreeze
            new_frozen, new_key_val = 0, current_key

        db.execute(
            "INSERT INTO attest_key_admin (miner, pin_frozen, generation, updated_at, note) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(miner) DO UPDATE SET pin_frozen = excluded.pin_frozen, "
            "generation = attest_key_admin.generation + 1, updated_at = excluded.updated_at, "
            "note = excluded.note",
            (miner, new_frozen, generation + 1, now, note),
        )
        db.commit()

    print(f"[ADMIN/ATTEST-KEY] action={action} miner={miner[:32]} "
          f"frozen={bool(new_frozen)} gen={generation + 1} note={note!r}")
    return jsonify({"ok": True, "miner": miner, "action": action,
                    "pinned_pubkey": new_key_val, "pin_frozen": bool(new_frozen),
                    "generation": generation + 1})

@app.route('/headers/ingest_signed', methods=['POST'])
def ingest_signed_header():
    """Ingest signed block header from v2 miners.

    Body (testnet & prod both accepted):
      {
        "miner_id": "g4-powerbook-01",
        "header":   { ... },                # canonical JSON fields
        "message":  "<hex>",                # REQUIRED for testnet; preferred for prod
        "signature":"<128 hex>",
        "pubkey":   "<64 hex>"              # OPTIONAL (only if RC_TESTNET_ALLOW_INLINE_PUBKEY=1)
      }
    Verify flow:
      1) determine pubkey:
           - if TESTNET_ALLOW_INLINE_PUBKEY and body.pubkey present => use it
           - else load from miner_header_keys by miner_id (must exist)
      2) determine message:
           - if body.message present => verify signature over message
           - else recompute message = BLAKE2b-256(canonical(header))
      3) if TESTNET_ALLOW_MOCK_SIG and signature matches the mock pattern, accept (testnet only)
      4) verify ed25519(signature, message, pubkey)
      5) on success: validate header continuity, persist, update tip, bump metrics
    """
    start = time.time()
    body = request.get_json(force=True, silent=True)
    if not isinstance(body, dict):
        return jsonify({"ok":False,"error":"invalid_json_body"}), 400

    miner_id = str(body.get("miner_id") or "").strip()
    header   = body.get("header") or {}
    msg_hex  = str(body.get("message") or "").strip().lower()
    sig_hex  = str(body.get("signature") or "").strip().lower()
    inline_pk= str(body.get("pubkey") or "").strip().lower()

    if header and not isinstance(header, dict):
        return jsonify({"ok":False,"error":"invalid_header"}), 400
    if not miner_id or not sig_hex or (not header and not msg_hex):
        return jsonify({"ok":False,"error":"missing fields"}), 400
    header_miner = str(header.get("miner") or "").strip() if header else ""
    if header_miner and header_miner != miner_id:
        return jsonify({"ok":False,"error":"miner_mismatch"}), 400

    canonical_msg = None
    if header:
        try:
            canonical_msg = canonical_header_bytes(header)
        except Exception:
            return jsonify({"ok":False,"error":"bad header for canonicalization"}), 400
        if msg_hex and msg_hex != bytes_to_hex(canonical_msg):
            return jsonify({"ok":False,"error":"message_header_mismatch"}), 400

    # Resolve candidate public key(s). A wallet identity may have several enrolled
    # devices, each with its own header key (composite miner_header_keys PK), so we
    # collect every registered key and accept the header if its signature matches ANY.
    candidate_pubkeys = []
    if TESTNET_ALLOW_INLINE_PUBKEY and inline_pk:
        if not TESTNET_ALLOW_MOCK_SIG and len(inline_pk) != 64:
            return jsonify({"ok":False,"error":"bad inline pubkey"}), 400
        candidate_pubkeys = [inline_pk]
    else:
        with sqlite3.connect(DB_PATH) as db:
            rows = db.execute("SELECT pubkey_hex FROM miner_header_keys WHERE miner_id=?", (miner_id,)).fetchall()  # fetchall-ok: bounded-by-schema
            candidate_pubkeys = [r[0] for r in rows if r and r[0]]
    if not candidate_pubkeys:
        return jsonify({"ok":False,"error":"no pubkey registered for miner"}), 403

    # Resolve message bytes
    if msg_hex:
        try:
            msg = hex_to_bytes(msg_hex)
        except Exception:
            return jsonify({"ok":False,"error":"bad message hex"}), 400
    else:
        # build canonical message from header
        msg = canonical_msg if canonical_msg is not None else canonical_header_bytes(header)
        msg_hex = bytes_to_hex(msg)

    # Mock acceptance (TESTNET ONLY)
    accepted = False
    verified_pubkey_hex = None
    if TESTNET_ALLOW_MOCK_SIG and len(sig_hex) == 128:
        METRICS_SNAPSHOT["rustchain_ingest_mock_accepted_total"] = METRICS_SNAPSHOT.get("rustchain_ingest_mock_accepted_total",0)+1
        accepted = True
        verified_pubkey_hex = candidate_pubkeys[0]
    else:
        if not HAVE_NACL:
            return jsonify({"ok":False,"error":"ed25519 unavailable on server (install pynacl)"}), 500
        # real ed25519 verify — accept if the signature matches ANY registered key
        # for this identity (multi-device-per-wallet).
        try:
            sig = hex_to_bytes(sig_hex)
        except Exception:
            return jsonify({"ok":False,"error":"bad signature hex"}), 400
        for _cand in candidate_pubkeys:
            try:
                VerifyKey(hex_to_bytes(_cand)).verify(msg, sig)
                accepted = True
                verified_pubkey_hex = _cand
                break
            except Exception:
                continue
        if not accepted:
            logging.warning(f"Signature verification failed for miner {miner_id}: no registered key matched ({len(candidate_pubkeys)} candidate(s))")
            return jsonify({"ok":False,"error":"bad signature"}), 400

    # Minimal header validation & chain update
    try:
        slot = int(header.get("slot", int(time.time())))
    except Exception:
        slot = int(time.time())

    # SECURITY: Reject headers with slots too far in the future.
    # Without this check, a malicious miner could submit a header with an
    # extremely high slot value (e.g., 999999999), causing the node to
    # attempt epoch settlement for a non-existent future epoch. This could
    # corrupt chain state, trigger reward distribution with no enrolled miners,
    # or cause database inconsistencies.
    # Allow ±10 slots (~100 minutes) tolerance for network/clock drift.
    expected_slot = current_slot()
    if slot > expected_slot + 10:
        return jsonify({
            "ok": False,
            "error": "slot_too_far_in_future",
            "message": "Header slot is too far ahead of current chain slot",
            "submitted_slot": slot,
            "current_slot": expected_slot,
        }), 400

    try:
        from rip_200_round_robin_1cpu1vote import check_eligibility_round_robin
        eligibility = check_eligibility_round_robin(
            DB_PATH,
            miner_id,
            slot,
            int(time.time()),
        )
    except Exception as e:
        logging.exception("Round-robin header authorization failed: %s", e)
        return jsonify({
            "ok": False,
            "error": "eligibility_check_failed",
        }), 503
    if not eligibility.get("eligible"):
        return jsonify({
            "ok": False,
            "error": "not_slot_producer",
            "reason": eligibility.get("reason", "unknown"),
            "slot": slot,
            "slot_producer": eligibility.get("slot_producer"),
            "your_turn_at_slot": eligibility.get("your_turn_at_slot"),
            "rotation_size": eligibility.get("rotation_size"),
        }), 403

    # Update tip + metrics
    # header_json is a legacy column carrying a NOT NULL constraint from the
    # original two-column table shape; nothing reads it back (see
    # _migrate_headers_columns), but on a table that still has it, it must be
    # supplied or this INSERT raises "NOT NULL constraint failed:
    # headers.header_json". Some fixtures (and possibly some already-migrated
    # deployments) rebuild `headers` without that legacy column at all, so
    # probe live columns rather than hardcoding either shape — same
    # dual-schema-tolerant pattern as lock_ledger.py / governance.py.
    with sqlite3.connect(DB_PATH) as db:
        _hdr_live_cols = {r[1] for r in db.execute("PRAGMA table_info(headers)").fetchall()}  # fetchall-ok: pragma-result
        _hdr_fields = ["slot", "miner_id", "message_hex", "signature_hex", "pubkey_hex", "ts"]
        _hdr_vals = [slot, miner_id, msg_hex, sig_hex, verified_pubkey_hex]
        _hdr_placeholders = ["?", "?", "?", "?", "?", "strftime('%s','now')"]
        if "header_json" in _hdr_live_cols:
            _hdr_fields.append("header_json")
            _hdr_placeholders.append("?")
            _hdr_vals.append(json.dumps(header) if header else "{}")
        db.execute(
            "INSERT OR REPLACE INTO headers(%s) VALUES(%s)" % (",".join(_hdr_fields), ",".join(_hdr_placeholders)),
            _hdr_vals,
        )
        db.commit()


        # Auto-settle epoch if complete
        current_epoch = slot // EPOCH_SLOTS
        epoch_start = current_epoch * EPOCH_SLOTS
        epoch_end = (current_epoch + 1) * EPOCH_SLOTS
        
        blocks_in_epoch = db.execute(
            "SELECT COUNT(*) FROM headers WHERE slot >= ? AND slot < ?",
            (epoch_start, epoch_end)
        ).fetchone()[0]
        
        if blocks_in_epoch >= EPOCH_SLOTS:
            # Check if already settled
            # finalize_epoch records settlement in epoch_state.settled (it never
            # writes epoch_rewards), so the guard must consult that flag — else
            # it re-invokes finalize_epoch on every subsequent block in the epoch.
            settled_row = db.execute("SELECT 1 FROM epoch_state WHERE epoch=? AND settled=1", (current_epoch,)).fetchone()
            if not settled_row:
                # Call finalize_epoch to distribute rewards
                try:
                    # Compute block hash from the current header message_hex as prev_block_hash
                    prev_msg = db.execute(
                        "SELECT message_hex FROM headers WHERE slot = ? ORDER BY slot DESC LIMIT 1",
                        (slot,)
                    ).fetchone()
                    prev_block_hash = hashlib.sha256((prev_msg[0] if prev_msg else str(slot)).encode()).digest() if prev_msg else b""
                    finalize_epoch(current_epoch, PER_BLOCK_RTC, prev_block_hash)
                    print(f"[EPOCH] Auto-settled epoch {current_epoch} after {blocks_in_epoch} blocks")
                except Exception as e:
                    print(f"[EPOCH] Settlement failed for epoch {current_epoch}: {e}")

    METRICS_SNAPSHOT["rustchain_ingest_signed_ok"] = METRICS_SNAPSHOT.get("rustchain_ingest_signed_ok",0)+1
    METRICS_SNAPSHOT["rustchain_header_tip_slot"]  = max(METRICS_SNAPSHOT.get("rustchain_header_tip_slot",0), slot)
    dur_ms = int((time.time()-start)*1000)
    METRICS_SNAPSHOT["rustchain_ingest_last_ms"]   = dur_ms

    return jsonify({"ok":True,"slot":slot,"miner":miner_id,"ms":dur_ms})

# =============== CHAIN TIP & OUI ENFORCEMENT =================

@app.route('/headers/tip', methods=['GET'])
def headers_tip():
    """Get current chain tip from headers table"""
    with sqlite3.connect(DB_PATH) as db:
        row = db.execute("SELECT slot, miner_id, signature_hex, ts FROM headers ORDER BY slot DESC LIMIT 1").fetchone()
    if not row:
        return jsonify({"slot": None, "miner": None, "tip_age": None}), 404
    slot, miner, sighex, ts = row
    tip_age = max(0, int(time.time()) - int(ts))
    return jsonify({"slot": int(slot), "miner": miner, "tip_age": tip_age, "signature_prefix": sighex[:20]})

def kv_get(key, default=None):
    """Get value from settings KV table"""
    try:
        with sqlite3.connect(DB_PATH) as db:
            db.execute("CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, val TEXT NOT NULL)")
            row = db.execute("SELECT val FROM settings WHERE key=?", (key,)).fetchone()
            return row[0] if row else default
    except Exception:
        return default

def kv_set(key, val):
    """Set value in settings KV table"""
    with sqlite3.connect(DB_PATH) as db:
        db.execute("CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, val TEXT NOT NULL)")
        cur = db.execute("UPDATE settings SET val=? WHERE key=?", (str(val), key))
        if cur.rowcount == 0:
            db.execute("INSERT INTO settings(key,val) VALUES(?,?)", (key, str(val)))
        db.commit()

def _configured_admin_key():
    raw_key = os.environ.get("RC_ADMIN_KEY")
    if "ADMIN_KEY" in globals():
        raw_key = globals().get("ADMIN_KEY")
    if not isinstance(raw_key, str):
        return ""
    return raw_key.strip()


def is_admin(req):
    """Check if request has valid admin API key.

    Uses hmac.compare_digest for constant-time comparison to prevent
    timing side-channel attacks that could leak the admin key byte-by-byte.
    """
    need = _configured_admin_key()
    got = req.headers.get("X-Admin-Key", "") or req.headers.get("X-API-Key", "")
    if not need or not got:
        return False
    return hmac.compare_digest(need, got)


def _admin_key_unset_response():
    return jsonify({
        "ok": False,
        "error": "Admin key not configured",
        "reason": "admin_key_unset",
        "code": "ADMIN_KEY_UNSET",
    }), 503


def _admin_required_response():
    return jsonify({"ok": False, "reason": "admin_required"}), 401


def _require_admin_request(req):
    if not _configured_admin_key():
        app.logger.warning(
            "admin route hit with no key configured: %s %s",
            req.method,
            req.path,
        )
        return _admin_key_unset_response()
    if not is_admin(req):
        app.logger.warning(
            "admin auth failure from %s: %s %s",
            req.remote_addr,
            req.method,
            req.path,
        )
        return _admin_required_response()
    return None


def ensure_wallet_review_tables(conn):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS wallet_review_holds(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            wallet TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'needs_review',
            reason TEXT NOT NULL,
            coach_note TEXT DEFAULT '',
            reviewer_note TEXT DEFAULT '',
            created_at INTEGER NOT NULL,
            reviewed_at INTEGER DEFAULT 0
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_wallet_review_wallet ON wallet_review_holds(wallet, created_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_wallet_review_status ON wallet_review_holds(status, created_at DESC)")
    # get_wallet_review_entry() also reads the legacy blocked_wallets table, so
    # ensure it exists here too — otherwise the gate raises "no such table:
    # blocked_wallets" on any DB where the main startup init never ran (e.g. a
    # node/tool that only touches the review helpers). The gate must be safe to
    # call from every endpoint, not just /attest/submit.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS blocked_wallets(
            wallet TEXT PRIMARY KEY,
            reason TEXT
        )
        """
    )


_ADMIN_SESSIONS: dict = {}
_ADMIN_SESSION_TTL = 3600

def _get_or_create_admin_session(req):
    now = time.time()
    # Clean expired
    expired = [k for k, v in _ADMIN_SESSIONS.items() if now - v > _ADMIN_SESSION_TTL]
    for k in expired:
        _ADMIN_SESSIONS.pop(k, None)
    # Check existing session
    sid = req.values.get("session_id", "")
    if sid and sid in _ADMIN_SESSIONS:
        _ADMIN_SESSIONS[sid] = now  # refresh TTL
        req._admin_session_id = sid  # type: ignore[attr-defined]
        return True
    # Check header auth
    if is_admin(req):
        sid = secrets.token_hex(16)
        _ADMIN_SESSIONS[sid] = now
        return sid
    return False

def _wallet_review_ui_authorized(req):
    """Allow the HTML admin review page to use header auth or session token."""
    sid = _get_or_create_admin_session(req)
    if sid is True:
        return True
    if sid:
        # Store session_id on request for template rendering
        req._admin_session_id = sid  # type: ignore
        return True
    # Legacy operator UI links and tests use query-string admin_key for GET-only
    # HTML pages. Mutating requests still require header/session or POST body.
    need = os.environ.get("RC_ADMIN_KEY", "")
    got = str(
        (req.args.get("admin_key") if req.method == "GET" else "")
        or req.form.get("admin_key")
        or ""
    ).strip()
    if need and got and hmac.compare_digest(need, got):
        sid = secrets.token_hex(16)
        _ADMIN_SESSIONS[sid] = time.time()
        req._admin_session_id = sid  # type: ignore[attr-defined]
        return True
    return False


def get_wallet_review_counts():
    """Return grouped wallet review counts for the operator summary surface."""
    with closing(sqlite3.connect(DB_PATH)) as conn:
        ensure_wallet_review_tables(conn)
        rows = conn.execute(
            """
            SELECT status, COUNT(*) AS count
            FROM wallet_review_holds
            GROUP BY status
            """
        ).fetchall()
    counts = {str(status): int(count) for status, count in rows}
    counts["open_total"] = sum(counts.get(key, 0) for key in ("needs_review", "held", "escalated", "blocked"))
    return counts


def get_wallet_review_entry(conn, wallet: str):
    ensure_wallet_review_tables(conn)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        """
        SELECT id, wallet, status, reason, coach_note, reviewer_note, created_at, reviewed_at
        FROM wallet_review_holds
        WHERE wallet = ?
          AND status IN ('needs_review', 'held', 'escalated', 'blocked')
        ORDER BY created_at DESC
        LIMIT 1
        """,
        (wallet,),
    ).fetchone()
    if row:
        return row

    legacy = conn.execute("SELECT reason FROM blocked_wallets WHERE wallet = ?", (wallet,)).fetchone()
    if legacy:
        return {
            "id": None,
            "wallet": wallet,
            "status": "blocked",
            "reason": legacy[0] or "legacy blocked wallet",
            "coach_note": "",
            "reviewer_note": "legacy blocked_wallets entry",
            "created_at": 0,
            "reviewed_at": 0,
        }
    return None


def wallet_review_gate_response(wallet: str):
    with closing(sqlite3.connect(DB_PATH)) as conn:
        entry = get_wallet_review_entry(conn, wallet)
    if not entry:
        return None

    status = str(entry["status"])
    coach_note = entry["coach_note"] if "coach_note" in entry.keys() else ""
    payload = {
        "ok": False,
        "wallet": wallet,
        "status": status,
        "reason": entry["reason"],
        "coach_note": coach_note,
    }
    if status in {"needs_review", "held"}:
        payload["error"] = "wallet_under_review"
        payload["message"] = "This wallet is under review. Correct the issue and wait for maintainer release."
        return jsonify(payload), 409

    payload["error"] = "wallet_blocked"
    payload["message"] = "This wallet has been escalated and cannot attest until a maintainer releases it."
    return jsonify(payload), 403

@app.route('/admin/oui_deny/enforce', methods=['POST'])
def admin_oui_enforce():
    """Toggle OUI enforcement (admin only)"""
    if not is_admin(request):
        return jsonify({"ok": False, "error": "forbidden"}), 403
    body = request.get_json(force=True, silent=True)
    if body is None:
        raw_body = request.get_data(cache=True) or b""
        if raw_body.strip():
            return jsonify({"error": "Invalid JSON body"}), 400
        body = {}
    if not isinstance(body, dict):
        return jsonify({"error": "Invalid JSON body"}), 400
    enforce = 1 if str(body.get("enforce", "0")).strip() in ("1", "true", "True", "yes") else 0
    kv_set("oui_enforce", enforce)
    return jsonify({"ok": True, "enforce": enforce})


@app.route('/admin/wallet-review-holds', methods=['GET'])
def admin_wallet_review_holds():
    """List wallet review holds and escalations."""
    if not is_admin(request):
        return jsonify({"ok": False, "error": "forbidden"}), 403
    status = (request.args.get("status") or "").strip().lower()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        ensure_wallet_review_tables(conn)
        sql = """
            SELECT id, wallet, status, reason, coach_note, reviewer_note, created_at, reviewed_at
            FROM wallet_review_holds
        """
        params = []
        if status:
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY created_at DESC"
        rows = fetch_page(conn, sql, params, limit=200, max_limit=200)
    return jsonify({
        "ok": True,
        "count": len(rows),
        "entries": [
            {
                "id": int(r["id"]),
                "wallet": r["wallet"],
                "status": r["status"],
                "reason": r["reason"],
                "coach_note": r["coach_note"],
                "reviewer_note": r["reviewer_note"],
                "created_at": int(r["created_at"] or 0),
                "reviewed_at": int(r["reviewed_at"] or 0),
            }
            for r in rows
        ],
    })


@app.route('/admin/wallet-review-holds', methods=['POST'])
def admin_create_wallet_review_hold():
    """Create a wallet review hold instead of hard-blocking by default."""
    if not is_admin(request):
        return jsonify({"ok": False, "error": "forbidden"}), 403
    data = request.get_json(force=True, silent=True)
    if data is None:
        if request.get_data(cache=True):
            return jsonify({"ok": False, "error": "invalid_json_body"}), 400
        data = {}
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "invalid_json_body"}), 400
    wallet = _attest_valid_miner(data.get("wallet") or data.get("miner") or "")
    reason = str(data.get("reason") or "manual review required").strip()
    coach_note = str(data.get("coach_note") or "").strip()
    status = str(data.get("status") or "needs_review").strip().lower()
    if not wallet:
        return jsonify({"ok": False, "error": "invalid wallet"}), 400
    if status not in {"needs_review", "held", "escalated", "blocked"}:
        return jsonify({"ok": False, "error": "invalid status"}), 400
    now = int(time.time())
    with sqlite3.connect(DB_PATH) as conn:
        ensure_wallet_review_tables(conn)
        cur = conn.execute(
            """
            INSERT INTO wallet_review_holds(wallet, status, reason, coach_note, reviewer_note, created_at, reviewed_at)
            VALUES (?, ?, ?, ?, '', ?, 0)
            """,
            (wallet, status, reason, coach_note, now),
        )
        conn.commit()
        hold_id = int(cur.lastrowid)
    return jsonify({"ok": True, "id": hold_id, "wallet": wallet, "status": status, "reason": reason})


@app.route('/admin/wallet-review-holds/<int:hold_id>/resolve', methods=['POST'])
def admin_resolve_wallet_review_hold(hold_id: int):
    """Resolve a wallet review hold with explicit release/escalation actions."""
    if not is_admin(request):
        return jsonify({"ok": False, "error": "forbidden"}), 403
    data = request.get_json(force=True, silent=True)
    if data is None:
        if request.get_data(cache=True):
            return jsonify({"ok": False, "error": "invalid_json_body"}), 400
        data = {}
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "invalid_json_body"}), 400
    action = str(data.get("action") or "release").strip().lower()
    reviewer_note = str(data.get("reviewer_note") or "").strip()
    coach_note = str(data.get("coach_note") or "").strip()
    now = int(time.time())
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        ensure_wallet_review_tables(conn)
        row = conn.execute(
            "SELECT id, wallet, status, reason, coach_note FROM wallet_review_holds WHERE id = ?",
            (hold_id,),
        ).fetchone()
        if not row:
            return jsonify({"ok": False, "error": "hold_not_found"}), 404
        if action == "release":
            new_status = "released"
        elif action == "dismiss":
            new_status = "dismissed"
        elif action == "escalate":
            new_status = "escalated"
        elif action == "block":
            new_status = "blocked"
        else:
            return jsonify({"ok": False, "error": "invalid_action"}), 400
        conn.execute(
            """
            UPDATE wallet_review_holds
            SET status = ?, reviewer_note = ?, coach_note = ?, reviewed_at = ?
            WHERE id = ?
            """,
            (
                new_status,
                reviewer_note,
                coach_note or row["coach_note"],
                now,
                hold_id,
            ),
        )
        conn.commit()
        wallet = row["wallet"]
    return jsonify({"ok": True, "id": hold_id, "wallet": wallet, "status": new_status})


@app.route('/admin/ui', methods=['GET'])
def admin_operator_ui():
    """Minimal operator landing page for the admin surfaces in this single-file node."""
    if not _wallet_review_ui_authorized(request):
        return jsonify({"ok": False, "error": "forbidden"}), 403

    admin_key = str(request.values.get("admin_key") or "").strip()
    sid = getattr(request, '_admin_session_id', '')
    counts = get_wallet_review_counts()
    return render_template_string(
        """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>RustChain Admin</title>
  <style>
    body { font-family: monospace; margin: 24px; background: #111; color: #eee; }
    a { color: #89dceb; }
    .panel { border: 1px solid #444; padding: 16px; margin: 0 0 18px 0; background: #181818; }
    ul { margin: 0; padding-left: 20px; }
    .meta { color: #bbb; }
    code { color: #f9e2af; }
    .statline { display: flex; gap: 12px; flex-wrap: wrap; margin-top: 8px; }
    .stat { border: 1px solid #444; padding: 8px 12px; background: #141414; min-width: 120px; }
    .count { display: block; font-size: 22px; color: #f9e2af; }
  </style>
</head>
<body>
  <h1>RustChain Admin</h1>
  <p class="meta">Thin operator index for the existing admin endpoints in this node process.</p>
  <div class="panel">
    <h2>Wallet Review Queue</h2>
    <div class="statline">
      <div class="stat"><span class="count">{{ counts.open_total }}</span>open total</div>
      <div class="stat"><span class="count">{{ counts.get('needs_review', 0) }}</span>needs_review</div>
      <div class="stat"><span class="count">{{ counts.get('held', 0) }}</span>held</div>
      <div class="stat"><span class="count">{{ counts.get('escalated', 0) }}</span>escalated</div>
      <div class="stat"><span class="count">{{ counts.get('blocked', 0) }}</span>blocked</div>
    </div>
  </div>
  <div class="panel">
    <h2>Review And Moderation</h2>
    <ul>
      <li><a href="/admin/wallet-review-holds/ui?session_id={{ sid }}">Wallet Review Holds UI</a> — create holds, coach miners, release, dismiss, escalate, or block.</li>
    </ul>
  </div>
  <div class="panel">
    <h2>JSON Admin Endpoints</h2>
    <ul>
      <li><code>GET /admin/wallet-review-holds</code> — list review entries</li>
      <li><code>POST /admin/wallet-review-holds</code> — create review entries</li>
      <li><code>POST /admin/wallet-review-holds/&lt;id&gt;/resolve</code> — resolve review entries</li>
      <li><code>GET /admin/oui_deny/list</code> — inspect the OUI deny registry</li>
    </ul>
  </div>
</body>
</html>
        """,
        admin_key=admin_key,
        sid=sid,
        counts=counts,
    )


@app.route('/admin/wallet-review-holds/ui', methods=['GET', 'POST'])
def admin_wallet_review_holds_ui():
    """Small operator UI for wallet review holds without changing the JSON admin API surface."""
    if not _wallet_review_ui_authorized(request):
        return jsonify({"ok": False, "error": "forbidden"}), 403

    # session_id used for navigation links (no admin key in URLs)
    sid = getattr(request, '_admin_session_id', '') or secrets.token_hex(16)
    active_status = str(request.values.get("status") or "").strip().lower()

    if request.method == 'POST':
        now = int(time.time())
        form_action = str(request.form.get("form_action") or "").strip().lower()
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            ensure_wallet_review_tables(conn)
            if form_action == "create":
                wallet = _attest_valid_miner(request.form.get("wallet") or request.form.get("miner") or "")
                reason = str(request.form.get("reason") or "manual review required").strip()
                coach_note = str(request.form.get("coach_note") or "").strip()
                status = str(request.form.get("review_status") or "needs_review").strip().lower()
                if wallet and status in {"needs_review", "held", "escalated", "blocked"}:
                    conn.execute(
                        """
                        INSERT INTO wallet_review_holds(wallet, status, reason, coach_note, reviewer_note, created_at, reviewed_at)
                        VALUES (?, ?, ?, ?, '', ?, 0)
                        """,
                        (wallet, status, reason, coach_note, now),
                    )
                    conn.commit()
            elif form_action == "resolve":
                hold_id = int(request.form.get("hold_id") or "0")
                action = str(request.form.get("review_action") or "release").strip().lower()
                reviewer_note = str(request.form.get("reviewer_note") or "").strip()
                coach_note = str(request.form.get("coach_note") or "").strip()
                if action in {"release", "dismiss", "escalate", "block"} and hold_id > 0:
                    row = conn.execute(
                        "SELECT id, coach_note FROM wallet_review_holds WHERE id = ?",
                        (hold_id,),
                    ).fetchone()
                    if row:
                        new_status = {
                            "release": "released",
                            "dismiss": "dismissed",
                            "escalate": "escalated",
                            "block": "blocked",
                        }[action]
                        conn.execute(
                            """
                            UPDATE wallet_review_holds
                            SET status = ?, reviewer_note = ?, coach_note = ?, reviewed_at = ?
                            WHERE id = ?
                            """,
                            (new_status, reviewer_note, coach_note or row["coach_note"], now, hold_id),
                        )
                        conn.commit()
        parts = []
        query = ""
        if active_status:
            parts.append(f"status={active_status}")
        if sid:
            parts.append(f"session_id={sid}")
        if parts:
            query = "?" + "&".join(parts)
        return redirect(f"/admin/wallet-review-holds/ui{query}", code=303)

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        ensure_wallet_review_tables(conn)
        sql = """
            SELECT id, wallet, status, reason, coach_note, reviewer_note, created_at, reviewed_at
            FROM wallet_review_holds
        """
        params = []
        if active_status:
            sql += " WHERE status = ?"
            params.append(active_status)
        sql += " ORDER BY created_at DESC"
        rows = fetch_page(conn, sql, params, limit=200, max_limit=200)

    entries = [
        {
            "id": int(r["id"]),
            "wallet": r["wallet"],
            "status": r["status"],
            "reason": r["reason"],
            "coach_note": r["coach_note"] or "",
            "reviewer_note": r["reviewer_note"] or "",
            "created_at": int(r["created_at"] or 0),
            "reviewed_at": int(r["reviewed_at"] or 0),
        }
        for r in rows
    ]
    return render_template_string(
        """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>RustChain Wallet Review Holds</title>
  <style>
    body { font-family: monospace; margin: 24px; background: #111; color: #eee; }
    a { color: #89dceb; }
    form { margin: 0; }
    .panel { border: 1px solid #444; padding: 16px; margin: 0 0 18px 0; background: #181818; }
    .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 10px; }
    input, select, textarea, button { width: 100%; padding: 8px; box-sizing: border-box; background: #222; color: #eee; border: 1px solid #555; }
    textarea { min-height: 68px; }
    table { width: 100%; border-collapse: collapse; margin-top: 12px; }
    th, td { border: 1px solid #444; padding: 10px; vertical-align: top; }
    th { background: #1f1f1f; text-align: left; }
    .filters { display: flex; gap: 12px; flex-wrap: wrap; margin: 8px 0 14px; }
    .meta { color: #bbb; }
    .status-needs_review, .status-held { color: #f9e2af; }
    .status-escalated, .status-blocked { color: #f38ba8; }
    .status-released, .status-dismissed { color: #a6e3a1; }
  </style>
</head>
<body>
  <nav><a href="/admin/ui?session_id={{ sid }}">admin index</a></nav>
  <h1>RustChain Wallet Review Holds</h1>
  <p class="meta">Use this page to create review holds, coach miners, and release or escalate wallets without touching the legacy hard-block list.</p>
  <div class="filters">
    <a href="/admin/wallet-review-holds/ui?session_id={{ sid }}">all</a>
    {% for status_value in statuses %}
    <a href="/admin/wallet-review-holds/ui?session_id={{ sid }}&status={{ status_value }}">{{ status_value }}</a>
    {% endfor %}
  </div>
  <div class="panel">
    <h2>Create Hold</h2>
    <form method="post" action="/admin/wallet-review-holds/ui">
      <input type="hidden" name="form_action" value="create">
      <input type="hidden" name="session_id" value="{{ sid }}">
      <input type="hidden" name="status" value="{{ active_status }}">
      <div class="grid">
        <label>Wallet<input name="wallet" placeholder="RTC... or miner id" required></label>
        <label>Status
          <select name="review_status">
            <option value="needs_review">needs_review</option>
            <option value="held">held</option>
            <option value="escalated">escalated</option>
            <option value="blocked">blocked</option>
          </select>
        </label>
        <label>Reason<input name="reason" placeholder="manual review required" required></label>
      </div>
      <p><label>Coach note<textarea name="coach_note" placeholder="Explain what the miner should fix before retrying."></textarea></label></p>
      <button type="submit">Create Hold</button>
    </form>
  </div>
  <div class="panel">
    <h2>Open Entries ({{ entries|length }})</h2>
    <table>
      <thead>
        <tr>
          <th>ID</th>
          <th>Wallet</th>
          <th>Status</th>
          <th>Reason</th>
          <th>Coach Note</th>
          <th>Reviewer Note</th>
          <th>Action</th>
        </tr>
      </thead>
      <tbody>
      {% for entry in entries %}
        <tr>
          <td>{{ entry.id }}</td>
          <td>{{ entry.wallet }}</td>
          <td class="status-{{ entry.status }}">{{ entry.status }}</td>
          <td>{{ entry.reason }}</td>
          <td>{{ entry.coach_note }}</td>
          <td>{{ entry.reviewer_note }}</td>
          <td>
            <div class="meta">created {{ entry.created_at }}{% if entry.reviewed_at %}, reviewed {{ entry.reviewed_at }}{% endif %}</div>
            <form method="post" action="/admin/wallet-review-holds/ui" style="margin-top:10px">
              <input type="hidden" name="form_action" value="resolve">
              <input type="hidden" name="hold_id" value="{{ entry.id }}">
              <input type="hidden" name="session_id" value="{{ sid }}">
              <input type="hidden" name="status" value="{{ active_status }}">
              <label>Action
                <select name="review_action">
                  <option value="release">release</option>
                  <option value="dismiss">dismiss</option>
                  <option value="escalate">escalate</option>
                  <option value="block">block</option>
                </select>
              </label>
              <p><label>Coach note<textarea name="coach_note">{{ entry.coach_note }}</textarea></label></p>
              <p><label>Reviewer note<textarea name="reviewer_note">{{ entry.reviewer_note }}</textarea></label></p>
              <button type="submit">Apply</button>
            </form>
          </td>
        </tr>
      {% else %}
        <tr><td colspan="7">No wallet review holds for this filter.</td></tr>
      {% endfor %}
      </tbody>
    </table>
  </div>
</body>
</html>
        """,
        entries=entries,
        active_status=active_status,
        sid=sid,
        statuses=["needs_review", "held", "escalated", "blocked", "released", "dismissed"],
    )

@app.route('/ops/oui/enforce', methods=['GET'])
def ops_oui_enforce():
    """Get current OUI enforcement status"""
    val = int(kv_get("oui_enforce", 0) or 0)
    return jsonify({"enforce": val})

# ============= V1 API COMPATIBILITY (REJECTION) =============

@app.route('/api/mine', methods=['POST'])
@app.route('/compat/v1/api/mine', methods=['POST'])
def reject_v1_mine():
    """Explicitly reject v1 mining API with clear error

    Returns 410 Gone to prevent silent failures from v1 miners.
    """
    return jsonify({
        "error": "API v1 removed",
        "use": "POST /epoch/enroll and VRF ticket submission on :8099",
        "version": "v2.2.1",
        "migration_guide": "See SPEC_LOCK.md for v2.2.x architecture",
        "new_endpoints": {
            "enroll": "POST /epoch/enroll",
            "eligibility": "GET /lottery/eligibility?miner_id=YOUR_ID",
            "submit": "POST /headers/ingest_signed (when implemented)"
        }
    }), 410  # 410 Gone

# ============= WITHDRAWAL ENDPOINTS =============

@app.route('/withdraw/register', methods=['POST'])
def register_withdrawal_key():
    # SECURITY: Registering withdrawal keys allows fund extraction; require admin key.
    admin_error = _require_admin_request(request)
    if admin_error:
        return admin_error
    """Register sr25519 public key for withdrawals"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON body"}), 400

    # Extract client IP (handle nginx proxy)
    client_ip = get_client_ip()
    miner_pk = data.get('miner_pk')
    pubkey_sr25519 = data.get('pubkey_sr25519')

    if not all([miner_pk, pubkey_sr25519]):
        return jsonify({"error": "Missing fields"}), 400

    try:
        bytes.fromhex(pubkey_sr25519)
    except ValueError:
        return jsonify({"error": "Invalid pubkey hex"}), 400

    # SECURITY: prevent unauthenticated key overwrite (withdrawal takeover).
    # First-time registration is allowed. Rotation requires admin key.
    admin_key = request.headers.get("X-Admin-Key", "") or request.headers.get("X-API-Key", "")
    admin_key_env = os.environ.get("RC_ADMIN_KEY", "")
    # Fail-closed: if env is unset/empty, never treat the request as admin
    # (prevents hmac.compare_digest("", "") returning True from authenticating
    # an unauthenticated key-rotation request).
    is_admin = bool(admin_key_env) and bool(admin_key) and hmac.compare_digest(admin_key, admin_key_env)

    now = int(time.time())
    with sqlite3.connect(DB_PATH) as c:
        row = c.execute(
            "SELECT pubkey_sr25519 FROM miner_keys WHERE miner_pk = ?",
            (miner_pk,),
        ).fetchone()

        if row and row[0] and row[0] != pubkey_sr25519:
            if not is_admin:
                return jsonify({"error": "pubkey already registered; admin required to rotate"}), 409
            c.execute(
                "UPDATE miner_keys SET pubkey_sr25519 = ?, registered_at = ? WHERE miner_pk = ?",
                (pubkey_sr25519, now, miner_pk),
            )
        else:
            c.execute(
                "INSERT OR IGNORE INTO miner_keys (miner_pk, pubkey_sr25519, registered_at) VALUES (?, ?, ?)",
                (miner_pk, pubkey_sr25519, now),
            )

    return jsonify({
        "miner_pk": miner_pk,
        "pubkey_registered": True,
        "can_withdraw": True
    })

@app.route('/withdraw/request', methods=['POST'])
def request_withdrawal():
    """Request RTC withdrawal"""
    withdrawal_requests.inc()

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON body"}), 400

    # Extract client IP (handle nginx proxy)
    client_ip = get_client_ip()
    miner_pk = data.get('miner_pk')
    destination = data.get('destination')
    signature = data.get('signature')
    nonce = data.get('nonce')

    if not all([miner_pk, destination, signature, nonce]):
        return jsonify({"error": "Missing required fields"}), 400

    # SECURITY (nonce replay): the signed message below stringifies the nonce
    # (f"...:{nonce}"), while the replay-dedup key is stored in withdrawal_nonces
    # as TEXT. Those two representations must never diverge, or ONE signature can
    # satisfy TWO distinct dedup keys and be replayed. Concretely JSON `true`
    # (Python bool) and the string "True" both render to "True" in the signed
    # message, but sqlite stores the bool as INTEGER 1 -> TEXT "1" and the string
    # as "True" -> two rows, one replay. Reject booleans outright and canonicalize
    # the nonce to exactly its signed string form so the dedup key IS the signed
    # form. int/str nonces are accepted (backward compatible); str(nonce) is a
    # no-op on the signed bytes because the f-string already stringifies.
    if isinstance(nonce, bool) or not isinstance(nonce, (str, int)):
        return jsonify({"error": "nonce must be a string or integer"}), 400
    nonce = str(nonce)

    # SECURITY: a wallet under review / blocked (wallet_review_holds or the
    # legacy blocked_wallets table) must not be able to move funds out. The
    # same gate already guards /attest/submit, but the fund-EXIT paths never
    # consulted it — so a flagged wallet could drain its whole balance before
    # a maintainer released it, defeating the entire purpose of a review hold.
    # Checked before the BEGIN IMMEDIATE write transaction below so the gate's
    # own read connection cannot contend with the reserved write lock.
    review_gate = wallet_review_gate_response(miner_pk)
    if review_gate is not None:
        return review_gate

    # SECURITY: Validate amount is a number (CVE-style float injection)
    raw_amount = data.get('amount', 0)
    if isinstance(raw_amount, bool):
        return jsonify({"error": "amount must be a number", "received": "bool"}), 400
    try:
        amount = float(raw_amount)
    except (TypeError, ValueError):
        return jsonify({"error": "amount must be a number", "received": str(type(raw_amount).__name__)}), 400
    if not math.isfinite(amount):
        return jsonify({"error": "amount must be a finite positive number"}), 400
    if amount < 0:
        return jsonify({"error": "amount must be positive"}), 400
    # Upper bound: no withdrawal can exceed total supply. Also keeps amount*ACCOUNT_UNIT
    # well under 2**53 (so it's an exactly-representable double and round() can't
    # overflow) — guards the precision check below against round(inf) / float error.
    if amount > TOTAL_SUPPLY_RTC:
        return jsonify({"error": "amount exceeds total supply"}), 400
    # Amount must be expressible in whole micro-RTC (the ledger unit). Reject finer
    # precision so the integer debit and the recorded withdrawal amount agree exactly
    # (otherwise e.g. 1.00000049 would record more than it debits).
    if abs(amount * ACCOUNT_UNIT - round(amount * ACCOUNT_UNIT)) > 1e-6:
        return jsonify({"error": "amount precision exceeds micro-RTC (max 6 decimals)"}), 400

    if amount < MIN_WITHDRAWAL:
        return jsonify({"error": f"Minimum withdrawal is {MIN_WITHDRAWAL} RTC"}), 400

    with sqlite3.connect(DB_PATH, timeout=10) as c:
        try:
            c.execute("BEGIN IMMEDIATE")

            def rollback_json(payload, status):
                c.rollback()
                return jsonify(payload), status

            # SECURITY (#3 review-hold TOCTOU): re-check the hold INSIDE the write
            # transaction, on the reserved write connection, closing the race window
            # between the pre-BEGIN gate (line ~8513) and the debit below. A flag
            # applied during that window would otherwise let one last withdrawal
            # through. The wallet_review_holds / blocked_wallets tables were already
            # ensured by that pre-check, so this is a plain indexed read (NO DDL — a
            # CREATE inside BEGIN IMMEDIATE would break the transaction) and uses `c`
            # itself, so there is no separate-connection lock contention.
            held = c.execute(
                "SELECT 1 FROM wallet_review_holds WHERE wallet = ? "
                "AND status IN ('needs_review','held','escalated','blocked') LIMIT 1",
                (miner_pk,),
            ).fetchone()
            if not held:
                held = c.execute(
                    "SELECT 1 FROM blocked_wallets WHERE wallet = ? LIMIT 1",
                    (miner_pk,),
                ).fetchone()
            if held:
                withdrawal_failed.inc()
                return rollback_json({
                    "error": "wallet_under_review",
                    "message": "This wallet is under review; withdrawal blocked.",
                }, 409)

            # CRITICAL: Check nonce reuse FIRST (replay protection)
            nonce_row = c.execute(
                "SELECT used_at FROM withdrawal_nonces WHERE miner_pk = ? AND nonce = ?",
                (miner_pk, nonce)
            ).fetchone()

            if nonce_row:
                withdrawal_failed.inc()
                return rollback_json({
                    "error": "Nonce already used (replay protection)",
                    "used_at": nonce_row[0]
                }, 400)

            # Check balance — schema-tolerant (amount_i64 micro-RTC canonical, legacy
            # balance_rtc fallback) and compared in INTEGER micro-RTC to avoid float
            # drift. The old direct `balance_rtc/miner_pk` read returned empty on the
            # live miner_id schema, falsely rejecting every withdrawal (DoS).
            balance_cols = _balance_columns(c)
            amount_i64 = int(round(amount * ACCOUNT_UNIT))
            fee_i64 = int(round(WITHDRAWAL_FEE * ACCOUNT_UNIT))
            total_needed_i64 = amount_i64 + fee_i64
            balance_i64 = _balance_i64_for_wallet(c, miner_pk)
            # Subtract funds reserved by in-flight ops (pending transfers, not-yet
            # debited bridge deposits) so a withdrawal cannot drain balance that a
            # pending operation is counting on. Read inside this BEGIN IMMEDIATE
            # txn for a consistent snapshot.
            from available_balance import encumbered_i64
            try:
                available_i64 = balance_i64 - encumbered_i64(c, miner_pk)
            except sqlite3.OperationalError as exc:
                # encumbered_i64 fails closed on a real DB error (locked/busy/IO)
                # rather than under-counting. Turn that into a graceful, retryable
                # 503 instead of an unhandled 500 — and never debit on doubt.
                logging.warning("withdrawal encumbrance read failed for %s: %s", miner_pk, exc)
                withdrawal_failed.inc()
                return rollback_json(
                    {"error": "Service temporarily unavailable, please retry"}, 503
                )

            if available_i64 < total_needed_i64:
                withdrawal_failed.inc()
                # Keep the legacy "Insufficient balance" string (clients match on
                # it); add `available` so the reservation shortfall is visible.
                return rollback_json({
                    "error": "Insufficient balance",
                    "balance": balance_i64 / ACCOUNT_UNIT,
                    "available": available_i64 / ACCOUNT_UNIT,
                }, 400)

            # Check daily limit
            today = datetime.now().strftime("%Y-%m-%d")
            limit_row = c.execute(
                "SELECT total_withdrawn FROM withdrawal_limits WHERE miner_pk = ? AND date = ?",
                (miner_pk, today)
            ).fetchone()

            daily_total = limit_row[0] if limit_row else 0.0
            if daily_total + amount > MAX_DAILY_WITHDRAWAL:
                withdrawal_failed.inc()
                return rollback_json({"error": f"Daily limit exceeded"}, 400)

            # Verify signature
            row = c.execute("SELECT pubkey_sr25519 FROM miner_keys WHERE miner_pk = ?", (miner_pk,)).fetchone()
            if not row:
                return rollback_json({"error": "Miner not registered"}, 404)

            pubkey_hex = row[0]
            message = f"{miner_pk}:{destination}:{amount}:{nonce}".encode()

            # Try base64 first, then hex
            try:
                try:
                    sig_bytes = base64.b64decode(signature)
                except:
                    sig_bytes = bytes.fromhex(signature)

                pubkey_bytes = bytes.fromhex(pubkey_hex)

                if len(sig_bytes) != 64:
                    withdrawal_failed.inc()
                    return rollback_json({"error": "Invalid signature length"}, 400)

                if not verify_sr25519_signature(message, sig_bytes, pubkey_bytes):
                    withdrawal_failed.inc()
                    return rollback_json({"error": "Invalid signature"}, 401)
            except Exception as e:
                withdrawal_failed.inc()
                logging.warning(f"Withdrawal signature error for {miner_pk}: {e}")
                return rollback_json({"error": "Signature verification failed"}, 400)

            # Create withdrawal
            withdrawal_id = f"WD_{int(time.time() * 1000000)}_{secrets.token_hex(8)}"

            # ATOMIC TRANSACTION: Record nonce FIRST to prevent replay
            c.execute("""
                INSERT INTO withdrawal_nonces (miner_pk, nonce, used_at)
                VALUES (?, ?, ?)
            """, (miner_pk, nonce, int(time.time())))

            # Atomic guarded debit — schema-tolerant, integer micro-RTC. Preserves
            # the rowcount==1 anti-overdraw guard: only debits if funds remain inside
            # this BEGIN IMMEDIATE transaction.
            if _debit_wallet_atomic(c, miner_pk, total_needed_i64, balance_cols) != 1:
                withdrawal_failed.inc()
                latest_balance = _balance_i64_for_wallet(c, miner_pk) / ACCOUNT_UNIT
                return rollback_json({"error": "Insufficient balance", "balance": latest_balance}, 400)

            # RIP-301: Route fee to mining pool (founder_community) instead of burning.
            # Schema-tolerant credit (ensures row + dual-writes balance_rtc when present).
            fee_urtc = int(WITHDRAWAL_FEE * UNIT)
            _apply_wallet_balance_delta(c, "founder_community", fee_i64, balance_cols)
            c.execute(
                """INSERT INTO fee_events (source, source_id, miner_pk, fee_rtc, fee_urtc, destination, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                ("withdrawal", withdrawal_id, miner_pk, WITHDRAWAL_FEE, fee_urtc, "founder_community", int(time.time()))
            )

            # Create withdrawal record
            c.execute("""
                INSERT INTO withdrawals (
                    withdrawal_id, miner_pk, amount, fee, destination,
                    signature, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
            """, (withdrawal_id, miner_pk, amount, WITHDRAWAL_FEE, destination, signature, int(time.time())))

            # Update daily limit
            c.execute("""
                INSERT INTO withdrawal_limits (miner_pk, date, total_withdrawn)
                VALUES (?, ?, ?)
                ON CONFLICT(miner_pk, date) DO UPDATE SET
                total_withdrawn = total_withdrawn + ?
            """, (miner_pk, today, amount, amount))

            remaining_balance = _balance_i64_for_wallet(c, miner_pk) / ACCOUNT_UNIT
            c.commit()
        except Exception:
            c.rollback()
            raise

        balance_gauge.labels(miner_pk=miner_pk).set(remaining_balance)
        withdrawal_queue_size.inc()

    # Fee model (#5): the fee is charged ON TOP of the amount — the wallet is
    # debited amount + fee (see total_needed_i64 above) and the destination
    # receives `amount`. The old response reported net_amount = amount - fee,
    # which contradicted the debit (fee-inclusive vs fee-on-top). Report what is
    # actually true: total_debited = amount + fee, received = amount.
    return jsonify({
        "withdrawal_id": withdrawal_id,
        "status": "pending",
        "amount": amount,
        "fee": WITHDRAWAL_FEE,
        "total_debited": amount + WITHDRAWAL_FEE,
        "net_amount": amount
    })


@app.route("/api/fee_pool", methods=["GET"])
def api_fee_pool():
    """RIP-301: Fee pool statistics and recent fee events."""
    with sqlite3.connect(DB_PATH) as conn:
        c = conn.cursor()

        # Total fees collected
        row = c.execute(
            "SELECT COALESCE(SUM(fee_rtc), 0), COUNT(*) FROM fee_events"
        ).fetchone()
        total_fees_rtc = row[0]
        total_events = row[1]

        # Fees by source
        sources = {}
        for src_row in c.execute(
            "SELECT source, COALESCE(SUM(fee_rtc), 0), COUNT(*) FROM fee_events GROUP BY source"
        ).fetchall():
            sources[src_row[0]] = {"total_rtc": src_row[1], "count": src_row[2]}

        # Last 10 fee events
        recent = []
        for ev in c.execute(
            """SELECT source, source_id, miner_pk, fee_rtc, destination,
                      datetime(created_at, 'unixepoch') as ts
               FROM fee_events ORDER BY id DESC LIMIT 10"""
        ).fetchall():
            recent.append({
                "source": ev[0], "source_id": ev[1], "payer": ev[2],
                "fee_rtc": ev[3], "destination": ev[4], "timestamp": ev[5]
            })

        # Community fund balance (where fees go) — schema-tolerant read so it
        # reflects the credit (the fee now routes through _apply_wallet_balance_delta,
        # which writes amount_i64 on the live schema, not just legacy balance_rtc).
        fund_balance = _balance_i64_for_wallet(c, "founder_community") / ACCOUNT_UNIT

    return jsonify({
        "rip": 301,
        "description": "Fee Pool Statistics (fees recycled to mining pool)",
        "total_fees_collected_rtc": total_fees_rtc,
        "total_fee_events": total_events,
        "fees_by_source": sources,
        "destination": "founder_community",
        "destination_balance_rtc": fund_balance,
        "withdrawal_fee_rtc": WITHDRAWAL_FEE,
        "recent_events": recent
    })


@app.route('/withdraw/status/<withdrawal_id>', methods=['GET'])
def withdrawal_status(withdrawal_id):
    """Get withdrawal status"""
    # SECURITY: Require admin key — exposes miner_pk, amount, destination, tx_hash without auth
    admin_key = request.headers.get("X-Admin-Key", "") or request.headers.get("X-API-Key", "")
    if not admin_key or not hmac.compare_digest(admin_key, ADMIN_KEY or ""):
        return jsonify({"error": "Unauthorized - admin key required"}), 401
    with sqlite3.connect(DB_PATH) as c:
        row = c.execute("""
            SELECT miner_pk, amount, fee, destination, status,
                   created_at, processed_at, tx_hash, error_msg
            FROM withdrawals WHERE withdrawal_id = ?
        """, (withdrawal_id,)).fetchone()

        if not row:
            return jsonify({"error": "Withdrawal not found"}), 404

        return jsonify({
            "withdrawal_id": withdrawal_id,
            "miner_pk": row[0],
            "amount": row[1],
            "fee": row[2],
            "destination": row[3],
            "status": row[4],
            "created_at": row[5],
            "processed_at": row[6],
            "tx_hash": row[7],
            "error_msg": row[8]
        })

@app.route('/withdraw/history/<miner_pk>', methods=['GET'])
def withdrawal_history(miner_pk):
    """Get withdrawal history for miner"""
    # SECURITY FIX 2026-02-15: Require admin key - exposes withdrawal history
    admin_error = _require_admin_request(request)
    if admin_error:
        return admin_error
    # Validate limit explicitly: request.args.get(..., type=int) silently yields
    # None on malformed input (e.g. ?limit=abc), which then crashes downstream.
    # Reject non-integer / out-of-range values with a structured 400 (#6107).
    raw_limit = request.args.get('limit', '50')
    if raw_limit == '':
        raw_limit = '50'
    try:
        limit = int(raw_limit)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "limit must be an integer"}), 400
    if limit < 1 or limit > 500:
        return jsonify({"ok": False, "error": "limit must be between 1 and 500"}), 400

    with sqlite3.connect(DB_PATH) as c:
        rows = fetch_page(c, """
            SELECT withdrawal_id, amount, fee, destination, status,
                   created_at, processed_at, tx_hash
            FROM withdrawals
            WHERE miner_pk = ?
            ORDER BY created_at DESC
        """, (miner_pk,), limit=max(1, min(limit, 500)), max_limit=500)

        withdrawals = []
        for row in rows:
            withdrawals.append({
                "withdrawal_id": row[0],
                "amount": row[1],
                "fee": row[2],
                "destination": row[3],
                "status": row[4],
                "created_at": row[5],
                "processed_at": row[6],
                "tx_hash": row[7]
            })

        # Get balance — schema-tolerant (was a hardcoded balance_rtc/miner_pk read
        # that returned empty on the live miner_id schema).
        balance = _balance_i64_for_wallet(c, miner_pk) / ACCOUNT_UNIT

        return jsonify({
            "miner_pk": miner_pk,
            "current_balance": balance,
            "withdrawals": withdrawals
        })

# ============= GOVERNANCE ENDPOINTS (RIP-0142) =============

# Admin key for protected endpoints (REQUIRED - no default)
ADMIN_KEY = os.getenv("RC_ADMIN_KEY")
if not ADMIN_KEY:
    print("FATAL: RC_ADMIN_KEY environment variable must be set", file=sys.stderr)
    print("Generate with: openssl rand -hex 32", file=sys.stderr)
    sys.exit(1)
if len(ADMIN_KEY) < 32:
    print("FATAL: RC_ADMIN_KEY must be at least 32 characters for security", file=sys.stderr)
    sys.exit(1)

def admin_required(f):
    """Decorator for admin-only endpoints"""
    from functools import wraps
    @wraps(f)
    def decorated(*args, **kwargs):
        admin_error = _require_admin_request(request)
        if admin_error:
            return admin_error
        return f(*args, **kwargs)
    return decorated

def _db():
    """Get database connection with row factory"""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def _canon_members(members):
    """Canonical member list sorting"""
    return [{"signer_id":int(m["signer_id"]), "pubkey_hex":str(m["pubkey_hex"])}
            for m in sorted(members, key=lambda x:int(x["signer_id"]))]

def _rotation_message(epoch:int, threshold:int, members_json:str)->bytes:
    """Canonical message to sign: ROTATE|{epoch}|{threshold}|sha256({members_json})"""
    h = hashlib.sha256(members_json.encode()).hexdigest()
    return f"ROTATE|{epoch}|{threshold}|{h}".encode()


def _gov_rotation_json_body():
    b = request.get_json(silent=True)
    if not isinstance(b, dict):
        return None, (jsonify({"ok": False, "reason": "json_object_required"}), 400)
    return b, None


@app.route('/gov/rotate/stage', methods=['POST'])
@admin_required
def gov_rotate_stage():
    """Stage governance rotation (admin only) - returns canonical message to sign"""
    b, error = _gov_rotation_json_body()
    if error:
        return error
    try:
        epoch = int(b.get("epoch_effective", -1))
        thr = int(b.get("threshold", 3))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "reason": "bad_args"}), 400
    members = b.get("members") or []
    if epoch < 0 or not isinstance(members, list) or not members:
        return jsonify({"ok": False, "reason": "epoch_or_members_missing"}), 400

    try:
        members = _canon_members(members)
    except (KeyError, TypeError, ValueError):
        return jsonify({"ok": False, "reason": "bad_members"}), 400
    if thr < 1:
        return jsonify({"ok": False, "reason": "invalid_threshold"}), 400
    if thr > len(members):
        return jsonify({"ok": False, "reason": "threshold_exceeds_members"}), 400
    members_json = json.dumps(members, separators=(',',':'))

    with sqlite3.connect(DB_PATH) as c:
        # Store proposal for multisig approvals
        c.execute("""INSERT OR REPLACE INTO gov_rotation_proposals
                     (epoch_effective, threshold, members_json, created_ts)
                     VALUES(?,?,?,?)""", (epoch, thr, members_json, int(time.time())))
        c.execute("DELETE FROM gov_rotation WHERE epoch_effective=?", (epoch,))
        c.execute("DELETE FROM gov_rotation_members WHERE epoch_effective=?", (epoch,))
        # (Re)staging redefines the canonical signing message
        # (ROTATE|epoch|threshold|sha256(members_json)); any approvals collected
        # for a prior member set / threshold no longer authorize this proposal.
        # Clear them so /gov/rotate/commit cannot count a stale signature toward
        # committing a member set it never signed (multisig bypass).
        c.execute("DELETE FROM gov_rotation_approvals WHERE epoch_effective=?", (epoch,))
        c.execute("""INSERT INTO gov_rotation
                     (epoch_effective, committed, threshold, created_ts)
                     VALUES(?,?,?,?)""", (epoch, 0, thr, int(time.time())))
        for m in members:
            c.execute("""INSERT INTO gov_rotation_members
                         (epoch_effective, signer_id, pubkey_hex)
                         VALUES(?,?,?)""", (epoch, int(m["signer_id"]), str(m["pubkey_hex"])))
        c.commit()

    msg = _rotation_message(epoch, thr, members_json).decode()
    return jsonify({
        "ok": True,
        "staged_epoch": epoch,
        "members": len(members),
        "threshold": thr,
        "message": msg
    })

@app.route('/gov/rotate/message/<int:epoch>', methods=['GET'])
def gov_rotate_message(epoch:int):
    """Get canonical rotation message for signing"""
    with _db() as db:
        p = db.execute("""SELECT threshold, members_json
                          FROM gov_rotation_proposals
                          WHERE epoch_effective=?""", (epoch,)).fetchone()
        if not p:
            return jsonify({"ok": False, "reason": "not_staged"}), 404
        msg = _rotation_message(epoch, int(p["threshold"]), p["members_json"]).decode()
        return jsonify({"ok": True, "epoch_effective": epoch, "message": msg})

@app.route('/gov/rotate/approve', methods=['POST'])
def gov_rotate_approve():
    """Submit governance rotation approval signature"""
    b, error = _gov_rotation_json_body()
    if error:
        return error
    try:
        epoch = int(b.get("epoch_effective", -1))
        signer_id = int(b.get("signer_id", -1))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "reason": "bad_args"}), 400
    sig_hex = str(b.get("sig_hex") or "")

    if epoch < 0 or signer_id < 0 or not sig_hex:
        return jsonify({"ok": False, "reason": "bad_args"}), 400

    with _db() as db:
        p = db.execute("""SELECT threshold, members_json
                          FROM gov_rotation_proposals
                          WHERE epoch_effective=?""", (epoch,)).fetchone()
        if not p:
            return jsonify({"ok": False, "reason": "not_staged"}), 404

        # Verify signature using CURRENT active gov_signers
        row = db.execute("""SELECT pubkey_hex FROM gov_signers
                            WHERE signer_id=? AND active=1""", (signer_id,)).fetchone()
        if not row:
            return jsonify({"ok": False, "reason": "unknown_signer"}), 400

        msg = _rotation_message(epoch, int(p["threshold"]), p["members_json"])
        try:
            import nacl.signing, nacl.encoding
            pk = bytes.fromhex(row["pubkey_hex"].replace("0x",""))
            sig = bytes.fromhex(sig_hex.replace("0x",""))
            nacl.signing.VerifyKey(pk).verify(msg, sig)
        except Exception as e:
            print(f"[ERROR] signature verify failed: {e!r}")
            return jsonify({"ok": False, "reason": "bad_signature", "error": "verification_failed"}), 400

        db.execute("""INSERT OR IGNORE INTO gov_rotation_approvals
                      (epoch_effective, signer_id, sig_hex, approved_ts)
                      VALUES(?,?,?,?)""", (epoch, signer_id, sig_hex, int(time.time())))
        db.commit()

        count = db.execute("""SELECT COUNT(*) c FROM gov_rotation_approvals
                              WHERE epoch_effective=?""", (epoch,)).fetchone()["c"]
        thr = int(p["threshold"])

        return jsonify({
            "ok": True,
            "epoch_effective": epoch,
            "approvals": int(count),
            "threshold": thr,
            "ready": bool(count >= thr)
        })

@app.route('/gov/rotate/commit', methods=['POST'])
def gov_rotate_commit():
    """Commit governance rotation (requires threshold approvals)"""
    b, error = _gov_rotation_json_body()
    if error:
        return error
    try:
        epoch = int(b.get("epoch_effective", -1))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "reason": "bad_args"}), 400
    if epoch < 0:
        return jsonify({"ok": False, "reason": "epoch_missing"}), 400

    with _db() as db:
        p = db.execute("""SELECT threshold FROM gov_rotation_proposals
                          WHERE epoch_effective=?""", (epoch,)).fetchone()
        if not p:
            return jsonify({"ok": False, "reason": "not_staged"}), 404

        thr = int(p["threshold"])
        count = db.execute("""SELECT COUNT(*) c FROM gov_rotation_approvals
                              WHERE epoch_effective=?""", (epoch,)).fetchone()["c"]

        if count < thr:
            return jsonify({
                "ok": False,
                "reason": "insufficient_approvals",
                "have": int(count),
                "need": thr
            }), 403

        db.execute("UPDATE gov_rotation SET committed=1 WHERE epoch_effective=?", (epoch,))
        db.commit()

        return jsonify({
            "ok": True,
            "epoch_effective": epoch,
            "committed": 1,
            "approvals": int(count),
            "threshold": thr
        })

@app.route('/governance/propose', methods=['POST'])
def governance_propose():
    data = request.get_json(silent=True)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "JSON object required"}), 400
    proposer_wallet = str(data.get('wallet', '')).strip()
    title = str(data.get('title', '')).strip()
    description = str(data.get('description', '')).strip()
    nonce = str(data.get('nonce', '')).strip()

    # SECURITY: Validate signature/public_key field types before coercion
    _raw_sig    = data.get('signature')
    _raw_pubkey = data.get('public_key')
    if _raw_sig is not None and not isinstance(_raw_sig, str):
        return jsonify({"ok": False, "error": "INVALID_SIGNATURE_TYPE",
                        "message": "Field 'signature' must be a string"}), 400
    if _raw_pubkey is not None and not isinstance(_raw_pubkey, str):
        return jsonify({"ok": False, "error": "INVALID_PUBLIC_KEY_TYPE",
                        "message": "Field 'public_key' must be a string"}), 400
    signature  = str(_raw_sig    or '').strip()
    public_key = str(_raw_pubkey or '').strip()

    if not proposer_wallet or not title or not description:
        return jsonify({"ok": False, "error": "wallet, title and description are required"}), 400

    if len(description) > GOVERNANCE_DESCRIPTION_MAX_LEN:
        return jsonify({
            "ok": False,
            "error": "description_too_long",
            "max_len": GOVERNANCE_DESCRIPTION_MAX_LEN,
        }), 400

    if not all([nonce, signature, public_key]):
        return jsonify({
            "ok": False,
            "error": "nonce, signature, public_key are required to authenticate the proposer",
        }), 400

    # Verify the proposer controls the wallet they are proposing from
    try:
        expected_wallet = address_from_pubkey(public_key)
    except (ValueError, TypeError):
        return jsonify({"ok": False, "error": "invalid_public_key",
                        "message": "public_key is not valid hex"}), 400
    if proposer_wallet != expected_wallet:
        return jsonify({"ok": False, "error": "wallet_does_not_match_public_key",
                        "expected": expected_wallet, "got": proposer_wallet}), 400

    propose_message = json.dumps({
        "description": description,
        "nonce": nonce,
        "title": title,
        "wallet": proposer_wallet,
    }, sort_keys=True, separators=(",", ":")).encode()

    if not verify_rtc_signature(public_key, propose_message, signature):
        return jsonify({"ok": False, "error": "invalid_signature"}), 401

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        _ensure_governance_tables(c)
        conn.execute("BEGIN IMMEDIATE")

        balance_i64 = _balance_i64_for_wallet(c, proposer_wallet)
        balance_rtc = balance_i64 / 1_000_000.0
        if balance_rtc <= GOVERNANCE_MIN_PROPOSER_BALANCE_RTC:
            conn.rollback()
            return jsonify({
                "ok": False,
                "error": "insufficient_balance_to_propose",
                "required_gt_rtc": GOVERNANCE_MIN_PROPOSER_BALANCE_RTC,
                "balance_rtc": balance_rtc,
            }), 403

        now = int(time.time())
        if not _reserve_governance_nonce(c, proposer_wallet, nonce, now):
            conn.rollback()
            return jsonify({
                "ok": False,
                "error": "nonce_already_used",
                "nonce": nonce,
            }), 409

        ends_at = now + GOVERNANCE_ACTIVE_SECONDS
        c.execute(
            """
            INSERT INTO governance_proposals
            (proposer_wallet, title, description, created_at, activated_at, ends_at, status)
            VALUES (?, ?, ?, ?, ?, ?, 'active')
            """,
            (proposer_wallet, title, description, now, now, ends_at),
        )
        proposal_id = c.lastrowid
        conn.commit()

    return jsonify({
        "ok": True,
        "proposal": {
            "id": proposal_id,
            "wallet": proposer_wallet,
            "title": title,
            "description": description,
            "status": "active",
            "created_at": now,
            "activated_at": now,
            "ends_at": ends_at,
            "rules": {
                "lifecycle": "Draft -> Active (7 days) -> Passed/Failed",
                "pass_condition": "yes_weight > no_weight at close"
            }
        }
    }), 201


_PROPOSALS_DESCRIPTION_PREVIEW_LEN = 200
_PROPOSALS_MAX_LIMIT = 200
_PROPOSALS_DEFAULT_LIMIT = 50


@app.route('/governance/proposals', methods=['GET'])
def governance_proposals():
    raw_limit = request.args.get('limit')
    if raw_limit is not None and raw_limit != '':
        try:
            limit_val = int(raw_limit)
        except (ValueError, TypeError):
            return jsonify({"ok": False, "error": "limit must be an integer"}), 400
        if limit_val < 1:
            return jsonify({"ok": False, "error": "limit must be >= 1"}), 400
        limit = min(limit_val, _PROPOSALS_MAX_LIMIT)
    else:
        limit = _PROPOSALS_DEFAULT_LIMIT

    raw_offset = request.args.get('offset')
    if raw_offset is not None and raw_offset != '':
        try:
            offset_val = int(raw_offset)
        except (ValueError, TypeError):
            return jsonify({"ok": False, "error": "offset must be an integer"}), 400
        if offset_val < 0:
            return jsonify({"ok": False, "error": "offset must be >= 0"}), 400
        if offset_val > 9223372036854775807:
            return jsonify({"ok": False, "error": "offset out of range"}), 400
        offset = offset_val
    else:
        offset = 0

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        _ensure_governance_tables(c)

        total = c.execute("SELECT COUNT(*) FROM governance_proposals").fetchone()[0]

        rows = fetch_page(
            c,
            """
            SELECT id, proposer_wallet, title, description, created_at, activated_at, ends_at,
                   status, yes_weight, no_weight
            FROM governance_proposals
            ORDER BY id DESC
            """,
            limit=limit,
            offset=offset,
            max_limit=_PROPOSALS_MAX_LIMIT,
        )

        proposals = []
        for row in rows:
            status = _refresh_proposal_status(c, row)
            desc = row["description"] or ""
            proposals.append({
                "id": row["id"],
                "proposer_wallet": row["proposer_wallet"],
                "title": row["title"],
                "description_preview": desc[:_PROPOSALS_DESCRIPTION_PREVIEW_LEN],
                "created_at": row["created_at"],
                "activated_at": row["activated_at"],
                "ends_at": row["ends_at"],
                "status": status,
                "yes_weight": float(row["yes_weight"] or 0.0),
                "no_weight": float(row["no_weight"] or 0.0),
            })
        conn.commit()

    return jsonify({
        "ok": True,
        "total": total,
        "limit": limit,
        "offset": offset,
        "count": len(proposals),
        "proposals": proposals,
    })


@app.route('/governance/proposal/<int:proposal_id>', methods=['GET'])
def governance_proposal_detail(proposal_id: int):
    _VOTES_MAX_LIMIT = 500
    try:
        votes_limit = max(1, min(int(request.args.get("votes_limit", 200)), _VOTES_MAX_LIMIT))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "votes_limit must be an integer"}), 400
    try:
        votes_offset = max(0, int(request.args.get("votes_offset", 0)))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "votes_offset must be an integer"}), 400

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        _ensure_governance_tables(c)
        row = c.execute(
            """
            SELECT id, proposer_wallet, title, description, created_at, activated_at, ends_at,
                   status, yes_weight, no_weight
            FROM governance_proposals
            WHERE id = ?
            """,
            (proposal_id,),
        ).fetchone()

        if not row:
            return jsonify({"ok": False, "error": "proposal_not_found"}), 404

        status = _refresh_proposal_status(c, row)

        total_votes = c.execute(
            "SELECT COUNT(*) FROM governance_votes WHERE proposal_id = ?",
            (proposal_id,),
        ).fetchone()[0]

        votes = fetch_page(
            c,
            """
            SELECT voter_wallet, vote, weight, multiplier, base_balance_rtc, created_at
            FROM governance_votes
            WHERE proposal_id = ?
            ORDER BY created_at DESC
            """,
            (proposal_id,),
            limit=votes_limit,
            offset=votes_offset,
            max_limit=_VOTES_MAX_LIMIT,
        )
        conn.commit()

    yes_weight = float(row["yes_weight"] or 0.0)
    no_weight = float(row["no_weight"] or 0.0)
    total_weight = yes_weight + no_weight

    return jsonify({
        "ok": True,
        "proposal": {
            "id": row["id"],
            "proposer_wallet": row["proposer_wallet"],
            "title": row["title"],
            "description": row["description"],
            "created_at": row["created_at"],
            "activated_at": row["activated_at"],
            "ends_at": row["ends_at"],
            "status": status,
            "yes_weight": yes_weight,
            "no_weight": no_weight,
            "total_weight": total_weight,
            "result": "passed" if status == "passed" else ("failed" if status == "failed" else "pending"),
        },
        "votes": [dict(v) for v in votes],
        "votes_total": total_votes,
        "votes_limit": votes_limit,
        "votes_offset": votes_offset,
    })


@app.route('/governance/vote', methods=['POST'])
def governance_vote():
    data = request.get_json(silent=True)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "JSON object required"}), 400
    try:
        proposal_id = int(data.get('proposal_id') or 0)
    except (TypeError, ValueError):
        proposal_id = 0
    wallet = str(data.get('wallet', '')).strip()
    vote = str(data.get('vote', '')).strip().lower()
    nonce = str(data.get('nonce', '')).strip()
    # SECURITY (#6125): Validate signature/public_key types before str() coercion
    _raw_sig = data.get('signature')
    _raw_pubkey = data.get('public_key')
    if _raw_sig is not None and not isinstance(_raw_sig, str):
        return jsonify({
            "ok": False,
            "error": "INVALID_SIGNATURE_TYPE",
            "message": "Field 'signature' must be a string",
        }), 400
    if _raw_pubkey is not None and not isinstance(_raw_pubkey, str):
        return jsonify({
            "ok": False,
            "error": "INVALID_PUBLIC_KEY_TYPE",
            "message": "Field 'public_key' must be a string",
        }), 400
    signature = str(_raw_sig or '').strip()
    public_key = str(_raw_pubkey or '').strip()

    if not all([proposal_id, wallet, vote in ('yes', 'no'), nonce, signature, public_key]):
        return jsonify({
            "ok": False,
            "error": "proposal_id, wallet, vote(yes/no), nonce, signature, public_key are required",
        }), 400

    try:
        expected_wallet = address_from_pubkey(public_key)
    except (ValueError, TypeError):
        return jsonify({
            "ok": False,
            "error": "invalid_public_key",
            "message": "Public key is not valid hexadecimal",
		}), 400
    if wallet != expected_wallet:
        return jsonify({
            "ok": False,
            "error": "wallet_does_not_match_public_key",
            "expected": expected_wallet,
            "got": wallet,
        }), 400

    vote_message = json.dumps({
        "proposal_id": proposal_id,
        "wallet": wallet,
        "vote": vote,
        "nonce": nonce,
    }, sort_keys=True, separators=(",", ":")).encode()

    if not verify_rtc_signature(public_key, vote_message, signature):
        return jsonify({"ok": False, "error": "invalid_signature"}), 401

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        _ensure_governance_tables(c)
        conn.execute("BEGIN IMMEDIATE")

        proposal = c.execute(
            "SELECT * FROM governance_proposals WHERE id = ?",
            (proposal_id,),
        ).fetchone()
        if not proposal:
            conn.rollback()
            return jsonify({"ok": False, "error": "proposal_not_found"}), 404

        status = _refresh_proposal_status(c, proposal)
        if status != 'active':
            conn.commit()
            return jsonify({"ok": False, "error": "proposal_not_active", "status": status}), 409

        already = c.execute(
            "SELECT 1 FROM governance_votes WHERE proposal_id = ? AND voter_wallet = ?",
            (proposal_id, wallet),
        ).fetchone()
        if already:
            conn.rollback()
            return jsonify({"ok": False, "error": "already_voted"}), 409

        miner_active, multiplier, miner_reason = _get_active_miner_antiquity_multiplier(c, wallet)
        if not miner_active:
            conn.rollback()
            return jsonify({"ok": False, "error": "inactive_miner", "reason": miner_reason}), 403

        base_balance_i64 = _balance_i64_for_wallet(c, wallet)
        base_balance_rtc = base_balance_i64 / 1_000_000.0
        if base_balance_rtc <= 0:
            conn.rollback()
            return jsonify({"ok": False, "error": "no_balance"}), 403

        weight = base_balance_rtc * multiplier
        try:
            c.execute(
                """
                INSERT INTO governance_votes
                (proposal_id, voter_wallet, vote, weight, multiplier, base_balance_rtc, signature, public_key, nonce, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (proposal_id, wallet, vote, weight, multiplier, base_balance_rtc, signature, public_key, nonce, int(time.time())),
            )
        except sqlite3.IntegrityError:
            conn.rollback()
            return jsonify({"ok": False, "error": "already_voted"}), 409

        if vote == 'yes':
            c.execute("UPDATE governance_proposals SET yes_weight = yes_weight + ? WHERE id = ?", (weight, proposal_id))
        else:
            c.execute("UPDATE governance_proposals SET no_weight = no_weight + ? WHERE id = ?", (weight, proposal_id))

        updated = c.execute(
            "SELECT yes_weight, no_weight, status, ends_at FROM governance_proposals WHERE id = ?",
            (proposal_id,),
        ).fetchone()
        conn.commit()

    yes_weight = float(updated[0] or 0.0)
    no_weight = float(updated[1] or 0.0)
    status = updated[2]

    return jsonify({
        "ok": True,
        "proposal_id": proposal_id,
        "voter_wallet": wallet,
        "vote": vote,
        "base_balance_rtc": base_balance_rtc,
        "antiquity_multiplier": multiplier,
        "vote_weight": weight,
        "status": status,
        "yes_weight": yes_weight,
        "no_weight": no_weight,
        "result": "passed" if status == "passed" else ("failed" if status == "failed" else "pending"),
    })


@app.route('/governance/ui', methods=['GET'])
def governance_ui_page():
    return send_file(os.path.join(REPO_ROOT, 'web', 'governance.html'))


# ============= GENESIS EXPORT (RIP-0144) =============

@app.route('/genesis/export', methods=['GET'])
@admin_required
def genesis_export():
    """Export deterministic genesis.json + SHA256"""
    with _db() as db:
        cid = db.execute("SELECT v FROM checkpoints_meta WHERE k='chain_id'").fetchone()
        chain_id = cid["v"] if cid else "rustchain-mainnet-candidate"

        thr = db.execute("SELECT threshold FROM gov_threshold WHERE id=1").fetchone()
        t = int(thr["threshold"] if thr else 3)

        act = db.execute("""SELECT signer_id, pubkey_hex FROM gov_signers
                            WHERE active=1 ORDER BY signer_id""").fetchall()

        params = {
            "block_time_s": 600,
            "reward_rtc_per_block": 1.5,
            "sortition": "vrf_weighted",
            "heritage_max_multiplier": 2.5
        }

        obj = {
            "chain_id": chain_id,
            "created_ts": int(time.time()),
            "threshold": t,
            "signers": [dict(r) for r in act],
            "params": params
        }

        data = json.dumps(obj, separators=(',',':')).encode()
        sha = hashlib.sha256(data).hexdigest()

        from flask import Response
        return Response(data, headers={"X-SHA256": sha}, mimetype="application/json")

# ============= MONITORING ENDPOINTS =============

@app.route('/balance/<miner_pk>', methods=['GET'])
def get_balance(miner_pk):
    """Get miner balance with schema compatibility."""
    with sqlite3.connect(DB_PATH) as c:
        cur = c.cursor()
        cols = {r[1] for r in cur.execute("PRAGMA table_info(balances)").fetchall()}

        balance_i64 = 0
        if "amount_i64" in cols:
            row = None
            if "miner_pk" in cols:
                row = cur.execute("SELECT COALESCE(amount_i64, 0) FROM balances WHERE miner_pk = ?", (miner_pk,)).fetchone()
            if (not row or row[0] == 0) and "miner_id" in cols:
                row = cur.execute("SELECT COALESCE(amount_i64, 0) FROM balances WHERE miner_id = ?", (miner_pk,)).fetchone()
            balance_i64 = int(row[0]) if row else 0
        else:
            # Legacy schema: balances(miner_pk, balance_rtc)
            row = cur.execute("SELECT COALESCE(balance_rtc, 0.0) FROM balances WHERE miner_pk = ?", (miner_pk,)).fetchone()
            balance_rtc = float(row[0]) if row else 0.0
            balance_i64 = int(round(balance_rtc * ACCOUNT_UNIT))
    return jsonify({
        "miner_pk": miner_pk,
        "balance_rtc": balance_i64 / ACCOUNT_UNIT,
        "amount_i64": balance_i64,
    })


@app.route('/api/stats', methods=['GET'])
def get_stats():
    """Get system statistics"""
    epoch = slot_to_epoch(current_slot())

    with sqlite3.connect(DB_PATH) as c:
        total_miners = c.execute("SELECT COUNT(*) FROM balances").fetchone()[0]
        # FIXED Nov 2025: Direct DB query instead of broken total_balances() function
        total_balance_urtc = c.execute("SELECT COALESCE(SUM(amount_i64), 0) FROM balances WHERE amount_i64 > 0").fetchone()[0]
        total_balance = total_balance_urtc / UNIT
        pending_withdrawals = c.execute("SELECT COUNT(*) FROM withdrawals WHERE status = 'pending'").fetchone()[0]

    return jsonify({
        "version": "2.2.1-security-hardened",
        "chain_id": CHAIN_ID,
        "epoch": epoch,
        "block_time": BLOCK_TIME,
        "total_miners": total_miners,
        "total_balance": total_balance,
        "pending_withdrawals": pending_withdrawals,
        "features": ["RIP-0005", "RIP-0008", "RIP-0009", "RIP-0142", "RIP-0143", "RIP-0144"],
        "security": ["no_mock_sigs", "mandatory_admin_key", "replay_protection", "validated_json"]
    })


@app.route('/network/info', methods=['GET'])
def get_network_info():
    """Get network information for wallet clients"""
    # Get current block height safely
    block_height = 0
    try:
        with sqlite3.connect(DB_PATH) as db:
            row = db.execute("SELECT MAX(height) FROM blocks").fetchone()
            block_height = row[0] if (row and row[0] is not None) else 0
    except Exception:
        pass

    # Get peer count safely
    peer_count = 0
    try:
        if 'peer_manager' in globals() and peer_manager is not None:
            stats = peer_manager.get_network_stats()
            peer_count = stats.get('active_peers', 0)
    except Exception:
        pass

    return jsonify({
        "chain_id": CHAIN_ID,
        "network": "testnet" if "testnet" in CHAIN_ID.lower() else "mainnet",
        "block_height": block_height,
        "peer_count": peer_count,
        "min_fee": 1000,
        "version": "2.2.1-security-hardened"
    })


# ---------- RIP-0200b: Deflationary Bounty Decay ----------
# Half-life model: bounty multiplier = 0.5^(total_paid / HALF_LIFE)
# As more RTC is paid from community fund, bounties shrink automatically.
# This creates scarcity pressure and rewards early contributors.

BOUNTY_INITIAL_FUND = 96673.0  # Original community fund size (RTC)
BOUNTY_HALF_LIFE = 25000.0     # RTC paid out before bounties halve

@app.route("/api/bounty-multiplier", methods=["GET"])
def bounty_multiplier():
    """Get current bounty decay multiplier based on total payouts."""
    import math
    with sqlite3.connect(DB_PATH) as c:
        # Total RTC paid out from community fund (negative deltas)
        row = c.execute(
            "SELECT COALESCE(SUM(ABS(delta_i64)), 0) FROM ledger "
            "WHERE miner_id = ? AND delta_i64 < 0",
            ("founder_community",)
        ).fetchone()
        total_paid_urtc = row[0] if row else 0
        total_paid_rtc = total_paid_urtc / ACCOUNT_UNIT

        # Current balance
        bal_row = c.execute(
            "SELECT COALESCE(balance_rtc, 0) FROM balances WHERE miner_pk = ?",
            ("founder_community",)
        ).fetchone()
        remaining_rtc = bal_row[0] if bal_row else 0.0

    # Half-life decay: multiplier = 0.5^(total_paid / half_life)
    multiplier = 0.5 ** (total_paid_rtc / BOUNTY_HALF_LIFE)

    # Example: what a 100 RTC bounty would actually pay
    example_face = 100.0
    example_actual = round(example_face * multiplier, 2)

    # Milestones
    milestones = []
    for pct in [0.75, 0.50, 0.25, 0.10]:
        # Solve: 0.5^(x/25000) = pct  =>  x = 25000 * log2(1/pct)
        threshold = BOUNTY_HALF_LIFE * math.log2(1.0 / pct)
        status = "reached" if total_paid_rtc >= threshold else "upcoming"
        milestones.append({
            "multiplier": pct,
            "rtc_paid_threshold": round(threshold, 0),
            "status": status
        })

    return jsonify({
        "ok": True,
        "decay_model": "half-life",
        "half_life_rtc": BOUNTY_HALF_LIFE,
        "initial_fund_rtc": BOUNTY_INITIAL_FUND,
        "total_paid_rtc": round(total_paid_rtc, 2),
        "remaining_rtc": round(remaining_rtc, 2),
        "current_multiplier": round(multiplier, 4),
        "current_multiplier_pct": f"{multiplier * 100:.1f}%",
        "example": {
            "face_value": example_face,
            "actual_payout": example_actual,
            "note": f"A {example_face} RTC bounty currently pays {example_actual} RTC"
        },
        "milestones": milestones
    })

# ---------- RIP-0147a: Admin OUI Management ----------


def _normalize_oui_payload_value(value):
    if not isinstance(value, str):
        return None
    return value.lower().replace(':', '').replace('-', '')


def _parse_oui_enforce(value):
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# Health-status cache for /api/nodes: url -> (online: bool|None, checked_at: float)
# Populated lazily; decouples outbound probes from the request path.
_NODE_HEALTH_CACHE: dict = {}
_NODE_HEALTH_CACHE_TTL = 60.0   # seconds before a cached status is considered stale
_MAX_INLINE_PROBES = 3          # max outbound health probes issued per request


@app.route("/api/nodes")
def api_nodes():
    """Return paginated registered attestation nodes with cached health status.

    RIP-200 Bounty #6527: Added pagination (limit, offset) and decoupled health
    probes via a module-level TTL cache with a per-request probe cap to prevent
    unauthenticated blocking fan-out DoS.
    """
    import time as _time
    import requests as _requests

    def _is_admin() -> bool:
        need = os.environ.get("RC_ADMIN_KEY", "")
        got = request.headers.get("X-Admin-Key", "") or request.headers.get("X-API-Key", "")
        return bool(need and got and hmac.compare_digest(need, got))

    def _should_redact_url(u: str) -> bool:
        try:
            host = (urlparse(u).hostname or "").strip()
            if not host:
                return False
            ip = ipaddress.ip_address(host)
            # ip.is_private does not include CGNAT (100.64/10), so handle explicitly.
            if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified:
                return True
            if ip.is_private:
                return True
            if ip.version == 4 and ip in ipaddress.ip_network("100.64.0.0/10"):
                return True
            return False
        except Exception:
            # Non-IP hosts (DNS names) are assumed public.
            return False

    # Pagination params (mirrors /api/miners convention)
    try:
        raw_limit = request.args.get("limit")
        limit = int(raw_limit) if raw_limit not in (None, "") else 20
    except (ValueError, TypeError):
        return jsonify({"ok": False, "error": "limit must be an integer"}), 400
    try:
        raw_offset = request.args.get("offset")
        offset = int(raw_offset) if raw_offset not in (None, "") else 0
    except (ValueError, TypeError):
        return jsonify({"ok": False, "error": "offset must be an integer"}), 400
    limit = min(max(limit, 1), 50)
    offset = max(offset, 0)

    nodes = []
    total = 0
    try:
        with sqlite3.connect(DB_PATH) as conn:
            c = conn.cursor()
            total = c.execute("SELECT COUNT(*) FROM node_registry").fetchone()[0]
            c.execute(
                "SELECT node_id, wallet_address, url, name, registered_at, is_active"
                " FROM node_registry LIMIT ? OFFSET ?",
                (limit, offset),
            )
            for row in c.fetchall():
                nodes.append({
                    "node_id": row[0],
                    "wallet": row[1],
                    "url": row[2],
                    "name": row[3],
                    "registered_at": row[4],
                    "is_active": bool(row[5]),
                })
    except Exception as e:
        print(f"Error fetching nodes: {e}")

    # Health status: serve from TTL cache; issue at most _MAX_INLINE_PROBES outbound
    # requests per call so a single unauthenticated request cannot hold a worker for
    # 200 * timeout seconds.
    now = _time.time()
    probes_issued = 0
    admin = _is_admin()

    for node in nodes:
        raw_url = node.get("url") or ""
        private = bool(raw_url and _should_redact_url(raw_url))

        if not raw_url or private:
            node["online"] = None
        else:
            cached = _NODE_HEALTH_CACHE.get(raw_url)
            fresh = cached is not None and (now - cached[1]) < _NODE_HEALTH_CACHE_TTL
            if fresh:
                node["online"] = cached[0]
            elif probes_issued < _MAX_INLINE_PROBES:
                try:
                    resp = _requests.get(f"{raw_url}/health", timeout=3)
                    status = resp.status_code == 200
                except Exception:
                    status = False
                _NODE_HEALTH_CACHE[raw_url] = (status, now)
                node["online"] = status
                probes_issued += 1
            else:
                # Probe budget exhausted; return last known status or unknown.
                node["online"] = cached[0] if cached is not None else None

        # SECURITY: don't leak private/VPN URLs to unauthenticated clients.
        if not admin and private:
            node["url"] = None
            node["url_redacted"] = True

    return jsonify({
        "nodes": nodes,
        "count": len(nodes),
        "total": total,
        "offset": offset,
        "limit": limit,
    })


@app.route("/api/miners", methods=["GET"])
def api_miners():
    """
    Return list of attested miners with their PoA details.
    RIP-200 Bounty #2002: Added Pagination (limit, offset) to prevent DoS.
    """
    import time as _time
    now = int(_time.time())
    client_ip = client_ip_from_request(request)
    rate_ok, rate_info = check_api_miners_rate_limit(client_ip, now_ts=now)
    if not rate_ok:
        response = jsonify({
            "ok": False,
            "error": "rate_limited",
            "limit": f"{API_MINERS_RATE_LIMIT}/{API_MINERS_RATE_WINDOW}s",
        })
        add_rate_limit_headers(response, rate_info)
        return response, 429
    
    # Pagination args
    try:
        raw_limit = request.args.get("limit")
        limit = int(raw_limit) if raw_limit not in (None, "") else 100
    except (ValueError, TypeError):
        return jsonify({"ok": False, "error": "limit must be an integer"}), 400
    try:
        raw_offset = request.args.get("offset")
        offset = int(raw_offset) if raw_offset not in (None, "") else 0
    except (ValueError, TypeError):
        return jsonify({"ok": False, "error": "offset must be an integer"}), 400
    if limit < 1:
        return jsonify({"ok": False, "error": "limit must be >= 1"}), 400
    if limit > 1000:
        return jsonify({"ok": False, "error": "limit must be <= 1000"}), 400
    if offset < 0:
        return jsonify({"ok": False, "error": "offset must be >= 0"}), 400

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        
        # Get total count for metadata
        total_count = c.execute("SELECT COUNT(*) FROM miner_attest_recent WHERE ts_ok > ?", (now - 3600,)).fetchone()[0]
        
        # Get paginated miners with their first attestation time (optimized subquery)
        rows = fetch_page(c, """
            SELECT 
                r.miner, r.ts_ok, r.device_family, r.device_arch, r.entropy_score,
                (SELECT MIN(h.ts_ok) FROM miner_attest_history h WHERE h.miner = r.miner) as first_ts
            FROM miner_attest_recent r
            WHERE r.ts_ok > ?
            ORDER BY r.ts_ok DESC
        """, (now - 3600,), limit=limit, offset=offset, max_limit=1000)
        
        miners = []
        for r in rows:
            arch = (r["device_arch"] or "unknown").lower()
            fam = (r["device_family"] or "unknown").lower()
            
            # Calculate antiquity multiplier from HARDWARE_WEIGHTS (single source of truth)
            title_fam = r["device_family"] or "unknown"
            title_arch = r["device_arch"] or "unknown"
            # Multiplier lookup — handle exact match, then prefix match (for Windows CPU strings)
            fam_weights = HARDWARE_WEIGHTS.get(title_fam, {})
            mult = fam_weights.get(title_arch, None)
            if mult is None:
                # Prefix match for Windows CPU brand strings like "Intel64 Family 6 Model 42 Stepping 7"
                for key, val in fam_weights.items():
                    if key != "default" and title_arch.startswith(key):
                        mult = val
                        break
                if mult is None:
                    mult = fam_weights.get("default", 1.0)

            # Hardware type label for display
            if "powerpc" in fam or "ppc" in fam:
                hw_type = f"PowerPC {title_arch.upper()} (Vintage)" if arch in ("g3","g4","g5") else f"PowerPC (Vintage)"
            elif "apple" in fam.lower() or arch in ("m1", "m2", "m3", "apple_silicon"):
                hw_type = "Apple Silicon (Modern)"
            elif "x86" in fam.lower() or "modern" in fam.lower():
                if "retro" in arch or "core2" in arch:
                    hw_type = "x86 Retro (Vintage)"
                else:
                    hw_type = "x86-64 (Modern)"
            else:
                hw_type = "Unknown/Other"

            miners.append({
                "miner": r["miner"],
                "last_attest": r["ts_ok"],
                "first_attest": int(r["first_ts"]) if r["first_ts"] else None,
                "device_family": r["device_family"],
                "device_arch": r["device_arch"],
                "hardware_type": hw_type,  # Museum System classification
                "entropy_score": r["entropy_score"] or 0.0,
                "antiquity_multiplier": mult
            })
    
    epoch = current_slot() // 144
    try:
        c = sqlite3.connect(DB_PATH)
        enrolled = c.execute("SELECT COUNT(*) FROM epoch_enroll WHERE epoch = ?", (epoch,)).fetchone()[0]
        c.close()
    except Exception:
        enrolled = 0

    response = jsonify({
        "miners": miners,
        "pagination": {
            "total": total_count,
            "total_enrolled": enrolled,
            "limit": limit,
            "offset": offset,
            "count": len(miners)
        }
    })
    response.headers["X-Total-Count"] = str(total_count)
    response.headers["X-Page-Limit"] = str(limit)
    response.headers["X-Page-Offset"] = str(offset)
    add_rate_limit_headers(response, rate_info)
    return response


def _explorer_int_arg(name, default, minimum, maximum):
    """Parse bounded integer query args for public explorer endpoints."""
    raw = request.args.get(name)
    if raw in (None, ""):
        return default, None, None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None, jsonify({"ok": False, "error": f"{name} must be an integer"}), 400
    return max(minimum, min(value, maximum)), None, None


def _sqlite_table_columns(conn, table_name):
    try:
        rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    except sqlite3.Error:
        return set()
    return {row[1] for row in rows}


ATTESTATION_POOL_ACTIVE_WINDOW_SECONDS = 3600
ATTESTATION_POOL_HISTORY_WINDOW_SECONDS = 86400


def _table_exists(conn, table_name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone() is not None


def _attestation_pool_snapshot(now_ts: Optional[int] = None) -> dict:
    """Aggregate current and recent attestation-pool health for dashboards."""
    now_ts = int(time.time()) if now_ts is None else int(now_ts)
    active_cutoff = now_ts - ATTESTATION_POOL_ACTIVE_WINDOW_SECONDS
    history_cutoff = now_ts - ATTESTATION_POOL_HISTORY_WINDOW_SECONDS
    snapshot = {
        "ok": True,
        "generated_at": now_ts,
        "windows": {
            "active_seconds": ATTESTATION_POOL_ACTIVE_WINDOW_SECONDS,
            "history_seconds": ATTESTATION_POOL_HISTORY_WINDOW_SECONDS,
        },
        "pool": {
            "active_miners": 0,
            "stale_miners": 0,
            "known_miners": 0,
            "recent_attestations_24h": 0,
            "fingerprint_passed_active": 0,
            "avg_entropy_active": 0.0,
            "oldest_active_attest": None,
            "newest_active_attest": None,
        },
        "by_device_arch": [],
        "history": [],
        "tables": {
            "miner_attest_recent": False,
            "miner_attest_history": False,
        },
    }

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        has_recent = _table_exists(conn, "miner_attest_recent")
        has_history = _table_exists(conn, "miner_attest_history")
        snapshot["tables"]["miner_attest_recent"] = has_recent
        snapshot["tables"]["miner_attest_history"] = has_history
        if not has_recent:
            return snapshot

        recent_cols = _sqlite_table_columns(conn, "miner_attest_recent")
        if "ts_ok" not in recent_cols:
            return snapshot
        fp_expr = "COALESCE(fingerprint_passed, 0)" if "fingerprint_passed" in recent_cols else "0"
        entropy_expr = "COALESCE(entropy_score, 0.0)" if "entropy_score" in recent_cols else "0.0"

        row = conn.execute(
            f"""
            SELECT
                COUNT(*) AS known_miners,
                SUM(CASE WHEN ts_ok >= ? THEN 1 ELSE 0 END) AS active_miners,
                SUM(CASE WHEN ts_ok < ? THEN 1 ELSE 0 END) AS stale_miners,
                SUM(CASE WHEN ts_ok >= ? AND {fp_expr} THEN 1 ELSE 0 END) AS fingerprint_passed_active,
                AVG(CASE WHEN ts_ok >= ? THEN {entropy_expr} ELSE NULL END) AS avg_entropy_active,
                MIN(CASE WHEN ts_ok >= ? THEN ts_ok ELSE NULL END) AS oldest_active_attest,
                MAX(CASE WHEN ts_ok >= ? THEN ts_ok ELSE NULL END) AS newest_active_attest
            FROM miner_attest_recent
            """,
            (active_cutoff, active_cutoff, active_cutoff, active_cutoff, active_cutoff, active_cutoff),
        ).fetchone()
        if row:
            snapshot["pool"].update({
                "known_miners": int(row["known_miners"] or 0),
                "active_miners": int(row["active_miners"] or 0),
                "stale_miners": int(row["stale_miners"] or 0),
                "fingerprint_passed_active": int(row["fingerprint_passed_active"] or 0),
                "avg_entropy_active": round(float(row["avg_entropy_active"] or 0.0), 6),
                "oldest_active_attest": int(row["oldest_active_attest"]) if row["oldest_active_attest"] else None,
                "newest_active_attest": int(row["newest_active_attest"]) if row["newest_active_attest"] else None,
            })

        if "device_arch" in recent_cols:
            arch_rows = conn.execute(
                """
                SELECT COALESCE(NULLIF(device_arch, ''), 'unknown') AS device_arch, COUNT(*) AS miners
                FROM miner_attest_recent
                WHERE ts_ok >= ?
                GROUP BY COALESCE(NULLIF(device_arch, ''), 'unknown')
                ORDER BY miners DESC, device_arch ASC
                LIMIT 20
                """,
                (active_cutoff,),
            ).fetchall()
            snapshot["by_device_arch"] = [
                {"device_arch": r["device_arch"], "active_miners": int(r["miners"] or 0)}
                for r in arch_rows
            ]

        if has_history:
            history_cols = _sqlite_table_columns(conn, "miner_attest_history")
            if "ts_ok" not in history_cols:
                return snapshot
            hist_rows = conn.execute(
                """
                SELECT CAST((ts_ok / 3600) AS INTEGER) AS hour_bucket, COUNT(*) AS attestations
                FROM miner_attest_history
                WHERE ts_ok >= ?
                GROUP BY hour_bucket
                ORDER BY hour_bucket ASC
                """,
                (history_cutoff,),
            ).fetchall()
            snapshot["history"] = [
                {
                    "hour_bucket": int(r["hour_bucket"]),
                    "attestations": int(r["attestations"] or 0),
                }
                for r in hist_rows
            ]
            snapshot["pool"]["recent_attestations_24h"] = sum(
                bucket["attestations"] for bucket in snapshot["history"]
            )

    return snapshot


def _prom_label_value(value) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _attestation_pool_prometheus_text(now_ts: Optional[int] = None) -> str:
    try:
        snap = _attestation_pool_snapshot(now_ts=now_ts)
    except Exception:
        return "rustchain_attestation_pool_scrape_ok 0\nrustchain_attestation_pool_scrape_error 1\n"

    pool = snap["pool"]
    lines = [
        "# HELP rustchain_attestation_pool_active_miners Active miners with a recent attestation.",
        "# TYPE rustchain_attestation_pool_active_miners gauge",
        f"rustchain_attestation_pool_active_miners {pool['active_miners']}",
        "# HELP rustchain_attestation_pool_stale_miners Miners whose latest attestation is outside the active window.",
        "# TYPE rustchain_attestation_pool_stale_miners gauge",
        f"rustchain_attestation_pool_stale_miners {pool['stale_miners']}",
        "# HELP rustchain_attestation_pool_known_miners Miners tracked in the attestation pool.",
        "# TYPE rustchain_attestation_pool_known_miners gauge",
        f"rustchain_attestation_pool_known_miners {pool['known_miners']}",
        "# HELP rustchain_attestation_pool_recent_attestations_24h Attestation history entries in the last 24 hours.",
        "# TYPE rustchain_attestation_pool_recent_attestations_24h gauge",
        f"rustchain_attestation_pool_recent_attestations_24h {pool['recent_attestations_24h']}",
        "# HELP rustchain_attestation_pool_fingerprint_passed_active Active miners whose latest attestation passed fingerprint checks.",
        "# TYPE rustchain_attestation_pool_fingerprint_passed_active gauge",
        f"rustchain_attestation_pool_fingerprint_passed_active {pool['fingerprint_passed_active']}",
        "# HELP rustchain_attestation_pool_avg_entropy_active Average entropy score for active miners.",
        "# TYPE rustchain_attestation_pool_avg_entropy_active gauge",
        f"rustchain_attestation_pool_avg_entropy_active {pool['avg_entropy_active']}",
    ]
    for row in snap["by_device_arch"]:
        arch = _prom_label_value(row["device_arch"])
        lines.append(
            f'rustchain_attestation_pool_active_miners_by_arch{{device_arch="{arch}"}} {row["active_miners"]}'
        )
    lines.append("rustchain_attestation_pool_scrape_ok 1")
    lines.append("")
    return "\n".join(lines)


@app.route("/api/attestation-pool", methods=["GET"])
def api_attestation_pool():
    """Aggregate attestation-pool monitoring for dashboards."""
    return jsonify(_attestation_pool_snapshot())


def _json_object_or_none(raw):
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _explorer_amount_rtc(amount_i64):
    return int(amount_i64) / int(globals().get("UNIT", 1_000_000))


EXPLORER_TRANSACTIONS_MAX_OFFSET = 10_000
STATE_DIFF_MAX_BLOCK_RANGE = 1_000


def _state_diff_height_arg(name):
    raw = request.args.get(name)
    if raw is None:
        return None, jsonify({"ok": False, "error": f"{name} is required"}), 400
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None, jsonify({"ok": False, "error": f"{name} must be an integer"}), 400
    if value < 0:
        return None, jsonify({"ok": False, "error": f"{name} must be non-negative"}), 400
    return value, None, None


def _state_diff_amount_i64(tx):
    for key in ("amount_i64", "amount_urtc", "value_i64", "value_urtc"):
        if key in tx and tx[key] is not None:
            try:
                return int(tx[key])
            except (TypeError, ValueError):
                return None
    for key in ("amount_rtc", "amount"):
        if key in tx and tx[key] is not None:
            try:
                return int(round(float(tx[key]) * int(globals().get("UNIT", 1_000_000))))
            except (TypeError, ValueError):
                return None
    return None


def _state_diff_tx_parties(tx):
    from_addr = (
        tx.get("from_addr")
        or tx.get("from_address")
        or tx.get("from")
        or tx.get("sender")
        or tx.get("miner_id")
    )
    to_addr = (
        tx.get("to_addr")
        or tx.get("to_address")
        or tx.get("to")
        or tx.get("recipient")
    )
    return from_addr, to_addr


def _state_diff_body(row):
    for column in ("body_json", "data"):
        if column in row.keys():
            body = _json_object_or_none(row[column])
            if body is not None:
                return body
    return {}


def _state_diff_block_changes(row):
    body = _state_diff_body(row)
    transactions = body.get("transactions", [])
    if not isinstance(transactions, list):
        transactions = []

    changes = []
    storage_diffs = []
    balance_deltas = {}
    for index, tx in enumerate(transactions):
        if not isinstance(tx, dict):
            continue
        tx_hash = tx.get("tx_hash") or tx.get("hash") or tx.get("id")
        from_addr, to_addr = _state_diff_tx_parties(tx)
        amount_i64 = _state_diff_amount_i64(tx)

        if amount_i64 is not None and from_addr:
            balance_deltas[from_addr] = balance_deltas.get(from_addr, 0) - amount_i64
            changes.append({
                "block_height": int(row["height"]),
                "tx_index": index,
                "tx_hash": tx_hash,
                "wallet": from_addr,
                "delta_i64": -amount_i64,
                "direction": "debit",
            })
        if amount_i64 is not None and to_addr:
            balance_deltas[to_addr] = balance_deltas.get(to_addr, 0) + amount_i64
            changes.append({
                "block_height": int(row["height"]),
                "tx_index": index,
                "tx_hash": tx_hash,
                "wallet": to_addr,
                "delta_i64": amount_i64,
                "direction": "credit",
            })

        tx_storage_diff = tx.get("storage_diff") or tx.get("storage_diffs")
        if isinstance(tx_storage_diff, list):
            storage_diffs.extend(tx_storage_diff)
        elif isinstance(tx_storage_diff, dict):
            storage_diffs.append(tx_storage_diff)

    return changes, balance_deltas, storage_diffs


@app.route("/api/state/diff", methods=["GET"])
def api_state_diff():
    """Return block-backed state changes for a bounded height range."""
    start_height, error_response, status = _state_diff_height_arg("start")
    if error_response is not None:
        return error_response, status
    end_height, error_response, status = _state_diff_height_arg("end")
    if error_response is not None:
        return error_response, status
    if end_height < start_height:
        return jsonify({"ok": False, "error": "end must be greater than or equal to start"}), 400
    if end_height - start_height > STATE_DIFF_MAX_BLOCK_RANGE:
        return jsonify({
            "ok": False,
            "error": f"range cannot exceed {STATE_DIFF_MAX_BLOCK_RANGE} blocks",
        }), 400

    with sqlite3.connect(DB_PATH) as db:
        db.row_factory = sqlite3.Row
        columns = _sqlite_table_columns(db, "blocks")
        if not columns:
            return jsonify({"ok": False, "error": "block_history_unavailable"}), 404
        hash_col = "block_hash" if "block_hash" in columns else "hash" if "hash" in columns else None
        if "height" not in columns or not hash_col:
            return jsonify({"ok": False, "error": "block_history_unavailable"}), 404

        select_columns = ["height", f"{hash_col} AS block_hash"]
        for optional in ("state_root", "body_json", "data"):
            if optional in columns:
                select_columns.append(optional)
        rows = fetch_page(
            db,
            f"""
            SELECT {", ".join(select_columns)}
            FROM blocks
            WHERE height BETWEEN ? AND ?
            ORDER BY height ASC
            """,
            (start_height, end_height),
            limit=(end_height - start_height + 1),
            max_limit=STATE_DIFF_MAX_BLOCK_RANGE + 1,
        )

    found_heights = {int(row["height"]) for row in rows}
    missing_blocks = [
        height for height in range(start_height, end_height + 1)
        if height not in found_heights
    ]
    if missing_blocks and (start_height in missing_blocks or end_height in missing_blocks):
        return jsonify({
            "ok": False,
            "error": "block_range_boundary_missing",
            "missing_blocks": missing_blocks,
        }), 404

    balance_deltas = {}
    state_changes = []
    storage_diffs = []
    state_roots = []
    for row in rows:
        if "state_root" in row.keys():
            state_roots.append({
                "height": int(row["height"]),
                "block_hash": row["block_hash"],
                "state_root": row["state_root"],
            })
        changes, block_balance_deltas, block_storage_diffs = _state_diff_block_changes(row)
        state_changes.extend(changes)
        storage_diffs.extend(block_storage_diffs)
        for wallet, delta_i64 in block_balance_deltas.items():
            balance_deltas[wallet] = balance_deltas.get(wallet, 0) + delta_i64

    balances = [
        {
            "wallet": wallet,
            "delta_i64": delta_i64,
            "delta_rtc": _explorer_amount_rtc(delta_i64),
        }
        for wallet, delta_i64 in sorted(balance_deltas.items())
        if delta_i64 != 0
    ]

    return jsonify({
        "ok": True,
        "start_height": start_height,
        "end_height": end_height,
        "block_count": len(rows),
        "missing_blocks": missing_blocks,
        "state_roots": state_roots,
        "state_changes": state_changes,
        "balance_diffs": balances,
        "storage_diffs": storage_diffs,
        "storage_diff_status": "tracked" if storage_diffs else "not_tracked_in_block_body",
    })


@app.route("/api/blocks", methods=["GET"])
def api_explorer_blocks():
    """Return recent blocks for explorer clients."""
    limit, error_response, status = _explorer_int_arg("limit", 50, 1, 200)
    if error_response is not None:
        return error_response, status
    offset, error_response, status = _explorer_int_arg("offset", 0, 0, 1_000_000)
    if error_response is not None:
        return error_response, status

    with sqlite3.connect(DB_PATH) as db:
        db.row_factory = sqlite3.Row
        columns = _sqlite_table_columns(db, "blocks")
        if not columns:
            return jsonify({"ok": True, "blocks": [], "count": 0, "total": 0})

        hash_col = "block_hash" if "block_hash" in columns else "hash" if "hash" in columns else None
        if "height" not in columns or not hash_col:
            return jsonify({"ok": True, "blocks": [], "count": 0, "total": 0})

        select_columns = ["height", f"{hash_col} AS block_hash"]
        for optional in (
            "prev_hash",
            "timestamp",
            "merkle_root",
            "state_root",
            "attestations_hash",
            "producer",
            "tx_count",
            "attestation_count",
            "created_at",
            "body_json",
            "data",
        ):
            if optional in columns:
                select_columns.append(optional)

        total = db.execute("SELECT COUNT(*) FROM blocks").fetchone()[0]
        rows = fetch_page(
            db,
            f"""
            SELECT {", ".join(select_columns)}
            FROM blocks
            ORDER BY height DESC
            """,
            limit=limit,
            offset=offset,
            max_limit=200,
        )

    blocks = []
    for row in rows:
        block = {
            "height": int(row["height"]),
            "hash": row["block_hash"],
            "block_hash": row["block_hash"],
        }
        for field in (
            "prev_hash",
            "timestamp",
            "merkle_root",
            "state_root",
            "attestations_hash",
            "producer",
            "created_at",
        ):
            if field in row.keys():
                block[field] = row[field]
        for field in ("tx_count", "attestation_count"):
            if field in row.keys() and row[field] is not None:
                block[field] = int(row[field])
        if "body_json" in row.keys():
            body = _json_object_or_none(row["body_json"])
            if body is not None:
                block["body"] = body
        elif "data" in row.keys():
            body = _json_object_or_none(row["data"])
            if body is not None:
                block["body"] = body
        blocks.append(block)

    return jsonify({"ok": True, "blocks": blocks, "count": len(blocks), "total": total})


def _pending_ledger_explorer_transactions(db, limit):
    columns = _sqlite_table_columns(db, "pending_ledger")
    required = {"from_miner", "to_miner", "amount_i64"}
    if not required.issubset(columns) or not ({"ts", "created_at"} & columns):
        return []

    if "created_at" in columns and "ts" in columns:
        created_expr = "COALESCE(created_at, ts)"
    elif "created_at" in columns:
        created_expr = "created_at"
    else:
        created_expr = "ts"
    select_columns = [
        "from_miner",
        "to_miner",
        "amount_i64",
        f"{created_expr} AS timestamp",
    ]
    for optional in ("epoch", "status", "tx_hash", "confirmed_at"):
        if optional in columns:
            select_columns.append(optional)

    rows = db.execute(
        f"""
        SELECT {", ".join(select_columns)}
        FROM pending_ledger
        ORDER BY timestamp DESC{", id DESC" if "id" in columns else ""}
        LIMIT ?
        """,
        (limit,),
    ).fetchall()  # fetchall-ok: already-paginated

    transactions = []
    for row in rows:
        tx = {
            "source": "pending_ledger",
            "tx_hash": row["tx_hash"] if "tx_hash" in row.keys() else None,
            "from": row["from_miner"],
            "to": row["to_miner"],
            "amount_i64": int(row["amount_i64"]),
            "amount_rtc": _explorer_amount_rtc(row["amount_i64"]),
            "timestamp": int(row["timestamp"] or 0),
            "status": row["status"] if "status" in row.keys() else "pending",
        }
        if "epoch" in row.keys():
            tx["epoch"] = int(row["epoch"]) if row["epoch"] is not None else None
        if "confirmed_at" in row.keys() and row["confirmed_at"]:
            tx["confirmed_at"] = int(row["confirmed_at"])
        transactions.append(tx)
    return transactions


def _ledger_explorer_transactions(db, limit):
    columns = _sqlite_table_columns(db, "ledger")
    if {"from_miner", "to_miner", "amount_i64", "ts"}.issubset(columns):
        rows = db.execute(
            """
            SELECT from_miner, to_miner, amount_i64, ts
            FROM ledger
            ORDER BY ts DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [
            {
                "source": "ledger",
                "tx_hash": None,
                "from": row["from_miner"],
                "to": row["to_miner"],
                "amount_i64": int(row["amount_i64"]),
                "amount_rtc": _explorer_amount_rtc(row["amount_i64"]),
                "timestamp": int(row["ts"] or 0),
                "status": "confirmed",
            }
            for row in rows
        ]

    if not {"miner_id", "delta_i64", "ts"}.issubset(columns):
        return []

    select_columns = ["miner_id", "delta_i64", "ts"]
    for optional in ("epoch", "reason"):
        if optional in columns:
            select_columns.append(optional)

    rows = db.execute(
        f"""
        SELECT {", ".join(select_columns)}
        FROM ledger
        ORDER BY ts DESC, rowid DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()  # fetchall-ok: already-paginated
    transactions = []
    for row in rows:
        amount_i64 = int(row["delta_i64"])
        reason = str(row["reason"] or "") if "reason" in row.keys() else ""
        counterparty = None
        tx_hash = None
        if reason.startswith("transfer_in:") or reason.startswith("transfer_out:"):
            parts = reason.split(":")
            counterparty = parts[1] if len(parts) > 1 else None
            tx_hash = parts[2] if len(parts) > 2 else None
        tx = {
            "source": "ledger",
            "tx_hash": tx_hash,
            "miner_id": row["miner_id"],
            "counterparty": counterparty,
            "amount_i64": abs(amount_i64),
            "amount_rtc": _explorer_amount_rtc(abs(amount_i64)),
            "direction": "received" if amount_i64 >= 0 else "sent",
            "timestamp": int(row["ts"] or 0),
            "status": "confirmed",
        }
        if "epoch" in row.keys():
            tx["epoch"] = int(row["epoch"]) if row["epoch"] is not None else None
        transactions.append(tx)
    return transactions


@app.route("/api/transactions", methods=["GET"])
def api_explorer_transactions():
    """Return recent ledger transactions for explorer clients."""
    limit, error_response, status = _explorer_int_arg("limit", 50, 1, 200)
    if error_response is not None:
        return error_response, status
    offset, error_response, status = _explorer_int_arg(
        "offset", 0, 0, EXPLORER_TRANSACTIONS_MAX_OFFSET
    )
    if error_response is not None:
        return error_response, status

    with sqlite3.connect(DB_PATH) as db:
        db.row_factory = sqlite3.Row
        fetch_limit = limit + offset
        transactions = (
            _pending_ledger_explorer_transactions(db, fetch_limit)
            + _ledger_explorer_transactions(db, fetch_limit)
        )

    transactions.sort(key=lambda tx: tx.get("timestamp", 0), reverse=True)
    page = transactions[offset:offset + limit]
    return jsonify({
        "ok": True,
        "transactions": page,
        "count": len(page),
        "total": len(transactions),
    })


@app.route("/api/miner/<miner_id>/streak", methods=["GET"])
def api_miner_streak(miner_id: str):
    """Get miner's streak bonus and projected multiplier growth."""
    miner_id = miner_id.strip()
    streak_bonus = _get_streak_bonus(miner_id)
    
    # Get current hardware multiplier
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT device_family, device_arch FROM miner_attest_recent WHERE miner = ?",
            (miner_id,)
        ).fetchone()
    
    if not row:
        return jsonify({"error": "Miner not found"}), 404
    
    fam, arch = row[0] or "x86", row[1] or "modern"
    hw_mult = HARDWARE_WEIGHTS.get(fam, {}).get(arch, HARDWARE_WEIGHTS.get(fam, {}).get("default", 1.0))
    
    projections = _projected_multiplier_growth(hw_mult, arch)
    
    return jsonify({
        "miner_id": miner_id,
        "hardware_multiplier": hw_mult,
        "streak_bonus": streak_bonus,
        "effective_multiplier": round(hw_mult + streak_bonus, 4),
        "projections": projections,
    })


@app.route("/api/badge/<miner_id>", methods=["GET"])
def api_badge(miner_id: str):
    """Shields.io-compatible JSON badge endpoint for mining status."""
    miner_id = miner_id.strip()
    if not miner_id:
        return jsonify({"schemaVersion": 1, "label": "RustChain", "message": "invalid", "color": "red"}), 400

    now = int(time.time())
    status = "Inactive"
    multiplier = 1.0

    try:
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            c = conn.cursor()
            row = c.execute(
                "SELECT ts_ok, device_family, device_arch FROM miner_attest_recent WHERE miner = ?",
                (miner_id,),
            ).fetchone()

            if row and row["ts_ok"]:
                age = now - int(row["ts_ok"])
                if age < 1200:
                    status = "Active"
                elif age < 3600:
                    status = "Idle"
                else:
                    status = "Inactive"

                fam = (row["device_family"] or "unknown")
                arch = (row["device_arch"] or "unknown")
                multiplier = HARDWARE_WEIGHTS.get(fam, {}).get(
                    arch, HARDWARE_WEIGHTS.get(fam, {}).get("default", 1.0)
                )
    except Exception:
        pass

    color_map = {"Active": "brightgreen", "Idle": "yellow", "Inactive": "lightgrey"}
    color = color_map.get(status, "lightgrey")
    message = f"{status} ({multiplier}x)" if status == "Active" and multiplier > 1.0 else status

    return jsonify({
        "schemaVersion": 1,
        "label": f"RustChain {miner_id}",
        "message": message,
        "color": color,
    })




@app.route('/api/miner_dashboard/<miner_id>', methods=['GET'])
def api_miner_dashboard(miner_id):
    """Aggregated miner dashboard data with reward history (last 20 epochs)."""
    try:
        with sqlite3.connect(DB_PATH) as c:
            c.row_factory = sqlite3.Row
            # current balance from balances table with column-name fallback
            bal_rtc = 0.0
            try:
                row = c.execute("SELECT balance_urtc AS amount_i64 FROM balances WHERE wallet = ?", (miner_id,)).fetchone()
                if row and row['amount_i64'] is not None:
                    bal_rtc = (row['amount_i64'] / 1_000_000.0)
            except Exception:
                row = None

            if bal_rtc == 0.0:
                # production schema fallback: amount_i64 + miner_id
                row2 = c.execute("SELECT amount_i64 FROM balances WHERE miner_id = ?", (miner_id,)).fetchone()
                if row2 and row2['amount_i64'] is not None:
                    bal_rtc = (row2['amount_i64'] / 1_000_000.0)

            # total earned & reward history from confirmed pending_ledger credits
            total_row = c.execute("SELECT COALESCE(SUM(amount_i64),0) AS s, COUNT(*) AS cnt FROM pending_ledger WHERE to_miner = ? AND status = 'confirmed'", (miner_id,)).fetchone()
            total_earned = (total_row['s'] or 0) / 1_000_000.0
            reward_events = int(total_row['cnt'] or 0)

            hist = fetch_page(c, """
                SELECT epoch, amount_i64, tx_hash, confirmed_at
                FROM pending_ledger
                WHERE to_miner = ? AND status = 'confirmed'
                ORDER BY epoch DESC, confirmed_at DESC
            """, (miner_id,), limit=20, max_limit=20)
            reward_history = [{
                'epoch': int(r['epoch'] or 0),
                'amount_rtc': round((r['amount_i64'] or 0)/1_000_000.0, 6),
                'tx_hash': r['tx_hash'],
                'confirmed_at': int(r['confirmed_at'] or 0),
            } for r in hist]

            # epoch participation count
            ep_row = c.execute("SELECT COUNT(*) AS n FROM epoch_enroll WHERE miner_pk = ?", (miner_id,)).fetchone()
            epoch_participation = int(ep_row['n'] or 0)

            # last 24h attest timeline if table exists
            has_hist = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='miner_attest_history'").fetchone() is not None
            timeline = []
            if has_hist:
                now_ts = int(time.time())
                start = now_ts - 86400
                rows = fetch_page(c, """
                    SELECT CAST((ts_ok/3600) AS INTEGER) AS bucket, COUNT(*) AS n
                    FROM miner_attest_history
                    WHERE miner = ? AND ts_ok >= ?
                    GROUP BY bucket
                    ORDER BY bucket ASC
                """, (miner_id, start), limit=24, max_limit=24)
                timeline = [{'hour_bucket': int(r['bucket']), 'count': int(r['n'])} for r in rows]

            return jsonify({
                'ok': True,
                'miner_id': miner_id,
                'balance_rtc': round(bal_rtc, 6),
                'total_earned_rtc': round(total_earned, 6),
                'reward_events': reward_events,
                'epoch_participation': epoch_participation,
                'reward_history': reward_history,
                'attest_timeline_24h': timeline,
                'generated_at': int(time.time()),
            })
    except Exception as e:
        logging.error(f"Miner dashboard error for {miner_id}: {e}")
        return jsonify({'ok': False, 'error': 'internal_error'}), 500

@app.route("/api/miner/<miner_id>/attestations", methods=["GET"])
def api_miner_attestations(miner_id: str):
    """Best-effort attestation history for a single miner (museum detail view)."""
    # SECURITY FIX 2026-02-15: Require admin key - exposes miner attestation history/timing
    admin_error = _require_admin_request(request)
    if admin_error:
        return admin_error
    try:
        limit = int(request.args.get("limit", "120") or 120)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "limit must be an integer"}), 400
    limit = max(1, min(limit, 500))

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        c = conn.cursor()

        # Ensure table exists (avoid 500s on older schemas).
        ok = c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='miner_attest_history'"
        ).fetchone()
        if not ok:
            return jsonify({"ok": False, "error": "miner_attest_history_missing"}), 404

        rows = fetch_page(
            c,
            """
            SELECT ts_ok, device_family, device_arch
            FROM miner_attest_history
            WHERE miner = ?
            ORDER BY ts_ok DESC
            """,
            (miner_id,),
            limit=limit,
            max_limit=500,
        )

    items = [
        {
            "ts_ok": int(r["ts_ok"]),
            "device_family": r["device_family"],
            "device_arch": r["device_arch"],
        }
        for r in rows
    ]
    return jsonify({"ok": True, "miner": miner_id, "count": len(items), "attestations": items})


@app.route("/api/balances", methods=["GET"])
def api_balances():
    """Return wallet balances (best-effort across schema variants)."""
    # SECURITY FIX 2026-02-15: Require admin key - dumps all wallet balances
    admin_error = _require_admin_request(request)
    if admin_error:
        return admin_error
    try:
        limit = int(request.args.get("limit", "2000") or 2000)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "limit must be an integer"}), 400
    limit = max(1, min(limit, 5000))

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        c = conn.cursor()

        cols = set()
        try:
            for r in c.execute("PRAGMA table_info(balances)").fetchall():
                cols.add(str(r["name"]))
        except Exception:
            cols = set()

        # Current schema: balances(miner_id, amount_i64, ...)
        if "miner_id" in cols and "amount_i64" in cols:
            rows = fetch_page(
                c,
                "SELECT miner_id, amount_i64 FROM balances ORDER BY amount_i64 DESC",
                limit=limit,
                max_limit=5000,
            )
            out = [
                {
                    "miner_id": r["miner_id"],
                    "amount_i64": int(r["amount_i64"] or 0),
                    "amount_rtc": (int(r["amount_i64"] or 0) / UNIT),
                }
                for r in rows
            ]
            return jsonify({"ok": True, "count": len(out), "balances": out})

        # Legacy schema: balances(miner_pk, balance_rtc)
        if "miner_pk" in cols and "balance_rtc" in cols:
            rows = fetch_page(
                c,
                "SELECT miner_pk, balance_rtc FROM balances ORDER BY balance_rtc DESC",
                limit=limit,
                max_limit=5000,
            )
            out = [
                {
                    "miner_id": r["miner_pk"],
                    "amount_rtc": float(r["balance_rtc"] or 0.0),
                }
                for r in rows
            ]
            return jsonify({"ok": True, "count": len(out), "balances": out})

    return jsonify({"ok": False, "error": "balances_unavailable"}), 500


# Public all-wallet export (#8359). This intentionally exposes every wallet
# identifier (including hosted handles) and its latest ledger activity time.
BALANCE_EXPORT_DEFAULT_LIMIT = 100
BALANCE_EXPORT_MAX_LIMIT = 100
BALANCE_EXPORT_RATE_LIMIT = int(os.environ.get("RC_BALANCE_EXPORT_RATE_LIMIT", "10"))
BALANCE_EXPORT_RATE_WINDOW = int(os.environ.get("RC_BALANCE_EXPORT_RATE_WINDOW_SECONDS", "60"))
BALANCE_EXPORT_RATE_MAX_KEYS = int(os.environ.get("RC_BALANCE_EXPORT_RATE_MAX_KEYS", "4096"))
BALANCE_EXPORT_CACHE_MAX_PAGES = int(os.environ.get("RC_BALANCE_EXPORT_CACHE_MAX_PAGES", "256"))
_BALANCE_EXPORT_RATE_BUCKETS = {}
_BALANCE_EXPORT_RATE_LOCK = Lock()
_BALANCE_EXPORT_PAGE_CACHE = {}
_BALANCE_EXPORT_CACHE_LOCK = Lock()
_BALANCE_EXPORT_NATIVE_RE = re.compile(r"^RTC[0-9a-fA-F]{40}$")


def _balance_export_kind(wallet):
    """Classify a public wallet identifier without treating arbitrary names as native."""
    if wallet.startswith("bcn_"):
        return "bcn"
    if _BALANCE_EXPORT_NATIVE_RE.fullmatch(wallet):
        return "native"
    return "hosted_handle"


def _check_balance_export_rate_limit(client_ip, now_ts=None):
    """Return ``(allowed, retry_after)`` using a bounded, route-local IP map."""
    if BALANCE_EXPORT_RATE_LIMIT <= 0:
        return True, 0
    now_ts = int(time.time()) if now_ts is None else int(now_ts)
    window = max(1, BALANCE_EXPORT_RATE_WINDOW)
    cutoff = now_ts - window
    key = client_ip or "unknown"
    with _BALANCE_EXPORT_RATE_LOCK:
        attempts = [ts for ts in _BALANCE_EXPORT_RATE_BUCKETS.get(key, ()) if ts > cutoff]

        # Drop expired buckets first. If an all-active IP flood still reaches
        # the cap, evict the least recently active bucket to keep memory bounded.
        if len(_BALANCE_EXPORT_RATE_BUCKETS) >= max(1, BALANCE_EXPORT_RATE_MAX_KEYS):
            stale = [
                ip for ip, values in _BALANCE_EXPORT_RATE_BUCKETS.items()
                if not values or max(values) <= cutoff
            ]
            for ip in stale:
                _BALANCE_EXPORT_RATE_BUCKETS.pop(ip, None)
            if key not in _BALANCE_EXPORT_RATE_BUCKETS:
                while len(_BALANCE_EXPORT_RATE_BUCKETS) >= max(1, BALANCE_EXPORT_RATE_MAX_KEYS):
                    oldest = min(
                        _BALANCE_EXPORT_RATE_BUCKETS,
                        key=lambda ip: max(_BALANCE_EXPORT_RATE_BUCKETS[ip] or (0,)),
                    )
                    _BALANCE_EXPORT_RATE_BUCKETS.pop(oldest, None)

        if len(attempts) >= BALANCE_EXPORT_RATE_LIMIT:
            _BALANCE_EXPORT_RATE_BUCKETS[key] = attempts
            return False, max(1, window - (now_ts - attempts[0]))
        attempts.append(now_ts)
        _BALANCE_EXPORT_RATE_BUCKETS[key] = attempts
        return True, 0


def _balance_export_current_epoch():
    """Return the node's clock-derived epoch; callers treat failures as unknown."""
    return int(slot_to_epoch(current_slot()))


def _balance_export_schema(columns):
    """Select one explicit balances layout, including mixed migration rows."""
    modern = {"miner_id", "amount_i64"}.issubset(columns)
    legacy = {"miner_pk", "balance_rtc"}.issubset(columns)
    if modern and legacy:
        return "mixed"
    if modern:
        return "modern"
    if legacy:
        return "legacy"
    return None


def _balance_export_query(schema, include_activity):
    """Build the bounded page query from trusted schema/table metadata only."""
    if schema == "modern":
        page_columns = "rowid AS balance_rowid, miner_id AS wallet, amount_i64, NULL AS balance_rtc"
    elif schema == "legacy":
        page_columns = "rowid AS balance_rowid, miner_pk AS wallet, NULL AS amount_i64, balance_rtc"
    else:
        # During an in-place migration, preserve a valid legacy value whenever
        # its modern counterpart has not been populated yet.
        page_columns = (
            "rowid AS balance_rowid, COALESCE(miner_id, miner_pk) AS wallet, "
            "amount_i64, balance_rtc"
        )
    if include_activity:
        activity = (
            "SELECT page.wallet, page.amount_i64, page.balance_rtc, MAX(ledger.ts) AS last_activity "
            "FROM page LEFT JOIN ledger ON ledger.miner_id = page.wallet "
            "GROUP BY page.balance_rowid, page.wallet, page.amount_i64, page.balance_rtc "
        )
    else:
        activity = (
            "SELECT page.wallet, page.amount_i64, page.balance_rtc, NULL AS last_activity "
            "FROM page "
        )
    return (
        f"WITH page AS (SELECT {page_columns} FROM balances "
        "ORDER BY wallet COLLATE BINARY ASC, balance_rowid ASC LIMIT ? OFFSET ?) "
        f"{activity}ORDER BY page.wallet COLLATE BINARY ASC, page.balance_rowid ASC"
    )


def _balance_export_row(row, schema):
    wallet = row["wallet"]
    if wallet is None:
        raise ValueError("balances row has no wallet identifier")
    wallet = str(wallet)
    amount_i64 = row["amount_i64"]
    legacy_rtc = row["balance_rtc"]
    if schema == "legacy" or (schema == "mixed" and amount_i64 is None):
        balance_rtc = None if legacy_rtc is None else float(legacy_rtc)
    else:
        balance_rtc = None if amount_i64 is None else int(amount_i64) / ACCOUNT_UNIT
    return (
        wallet,
        balance_rtc,
        wallet.startswith("founder_"),
        _balance_export_kind(wallet),
        None if row["last_activity"] is None else int(row["last_activity"]),
    )


def _balance_export_response_rows(rows):
    return [
        {
            "wallet": row[0],
            "balance_rtc": row[1],
            "is_founder": row[2],
            "kind": row[3],
            "last_activity": row[4],
        }
        for row in rows
    ]


@app.route("/api/balances/export", methods=["GET"])
def api_balances_export():
    """Export every wallet balance, including hosted identities and activity.

    This is intentionally public for transparent supply/distribution analysis.
    Consumers should understand that it publishes every balances-table identity,
    including hosted handles, together with its latest ledger activity timestamp.
    """
    allowed, retry_after = _check_balance_export_rate_limit(client_ip_from_request(request))
    if not allowed:
        response = jsonify({
            "ok": False,
            "error": "rate_limited",
            "limit": BALANCE_EXPORT_RATE_LIMIT,
            "window_seconds": BALANCE_EXPORT_RATE_WINDOW,
        })
        response.status_code = 429
        response.headers["Retry-After"] = str(retry_after)
        return response

    try:
        limit = int(request.args.get("limit", BALANCE_EXPORT_DEFAULT_LIMIT) or BALANCE_EXPORT_DEFAULT_LIMIT)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "limit must be an integer"}), 400
    try:
        offset = int(request.args.get("offset", 0) or 0)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "offset must be an integer"}), 400
    if limit < 1:
        return jsonify({"ok": False, "error": "limit must be >= 1"}), 400
    if limit > BALANCE_EXPORT_MAX_LIMIT:
        return jsonify({"ok": False, "error": f"limit must be <= {BALANCE_EXPORT_MAX_LIMIT}"}), 400
    if offset < 0:
        return jsonify({"ok": False, "error": "offset must be >= 0"}), 400

    try:
        current_epoch = _balance_export_current_epoch()
    except Exception:
        current_epoch = None

    cache_key = (os.path.abspath(DB_PATH), current_epoch, limit, offset)
    cached = None
    if current_epoch is not None:
        with _BALANCE_EXPORT_CACHE_LOCK:
            cached = _BALANCE_EXPORT_PAGE_CACHE.get(cache_key)
    if cached is not None:
        total, cached_rows = cached
        return jsonify({
            "ok": True,
            "count": len(cached_rows),
            "total": total,
            "limit": limit,
            "offset": offset,
            "epoch": current_epoch,
            "balances": _balance_export_response_rows(cached_rows),
        })

    try:
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            columns = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(balances)").fetchall()  # fetchall-ok: pragma-result
            }
            schema = _balance_export_schema(columns)
            if schema is None:
                return jsonify({"ok": False, "error": "balances_unavailable"}), 500

            ledger_exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'ledger'"
            ).fetchone() is not None
            total = int(conn.execute("SELECT COUNT(*) FROM balances").fetchone()[0])
            page = conn.execute(
                _balance_export_query(schema, ledger_exists), (limit, offset)
            ).fetchall()  # fetchall-ok: already-paginated (LIMIT <= BALANCE_EXPORT_MAX_LIMIT)
            export_rows = tuple(_balance_export_row(row, schema) for row in page)
    except (sqlite3.Error, TypeError, ValueError):
        app.logger.exception("public balance export failed")
        return jsonify({"ok": False, "error": "balances_unavailable"}), 500

    if current_epoch is not None:
        with _BALANCE_EXPORT_CACHE_LOCK:
            # Epoch changes and page crawls cannot grow this process without bound.
            while len(_BALANCE_EXPORT_PAGE_CACHE) >= max(1, BALANCE_EXPORT_CACHE_MAX_PAGES):
                _BALANCE_EXPORT_PAGE_CACHE.pop(next(iter(_BALANCE_EXPORT_PAGE_CACHE)))
            _BALANCE_EXPORT_PAGE_CACHE[cache_key] = (total, export_rows)

    return jsonify({
        "ok": True,
        "count": len(export_rows),
        "total": total,
        "limit": limit,
        "offset": offset,
        "epoch": current_epoch,
        "balances": _balance_export_response_rows(export_rows),
    })


@app.route('/admin/oui_deny/list', methods=['GET'])
def list_oui_deny():
    """List all denied OUIs"""
    if not is_admin(request):
        return jsonify({"ok": False, "error": "forbidden"}), 403
    with sqlite3.connect(DB_PATH) as conn:
        rows = fetch_page(
            conn,
            "SELECT oui, vendor, added_ts, enforce FROM oui_deny ORDER BY vendor",
            limit=1000,
            max_limit=1000,
        )
    return jsonify({
        "ok": True,
        "count": len(rows),
        "entries": [{"oui": r[0], "vendor": r[1], "added_ts": r[2], "enforce": r[3]} for r in rows]
    })

@app.route('/admin/oui_deny/add', methods=['POST'])
def add_oui_deny():
    """Add OUI to denylist"""
    if not is_admin(request):
        return jsonify({"ok": False, "error": "forbidden"}), 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON body"}), 400

    # Extract client IP (handle nginx proxy)
    client_ip = get_client_ip()
    oui = _normalize_oui_payload_value(data.get('oui', ''))
    if oui is None:
        return jsonify({"error": "OUI must be a string"}), 400
    vendor = data.get('vendor', 'Unknown')
    if not isinstance(vendor, str):
        return jsonify({"error": "Vendor must be a string"}), 400
    enforce = _parse_oui_enforce(data.get('enforce', 0))
    if enforce is None:
        return jsonify({"error": "enforce must be an integer"}), 400

    if len(oui) != 6 or not all(c in '0123456789abcdef' for c in oui):
        return jsonify({"error": "Invalid OUI (must be 6 hex chars)"}), 400

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO oui_deny (oui, vendor, added_ts, enforce) VALUES (?, ?, ?, ?)",
            (oui, vendor, int(time.time()), enforce)
        )
        conn.commit()

    return jsonify({"ok": True, "oui": oui, "vendor": vendor, "enforce": enforce})

@app.route('/admin/oui_deny/remove', methods=['POST'])
def remove_oui_deny():
    """Remove OUI from denylist"""
    if not is_admin(request):
        return jsonify({"ok": False, "error": "forbidden"}), 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON body"}), 400

    # Extract client IP (handle nginx proxy)
    client_ip = get_client_ip()
    oui = _normalize_oui_payload_value(data.get('oui', ''))
    if oui is None:
        return jsonify({"error": "OUI must be a string"}), 400
    if len(oui) != 6 or not all(c in '0123456789abcdef' for c in oui):
        return jsonify({"error": "Invalid OUI (must be 6 hex chars)"}), 400

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM oui_deny WHERE oui = ?", (oui,))
        conn.commit()

    return jsonify({"ok": True, "removed": oui})

# ---------- RIP-0147b: MAC Metrics Endpoint ----------
def _metrics_mac_text() -> str:
    """Generate Prometheus-format metrics for MAC/OUI/attestation"""
    lines = []

    # OUI seen/denied counters
    for oui, count in MET_MAC_OUI_SEEN.items():
        lines.append(f'rustchain_mac_oui_seen{{oui="{oui}"}} {count}')
    for oui, count in MET_MAC_OUI_DENIED.items():
        lines.append(f'rustchain_mac_oui_denied{{oui="{oui}"}} {count}')

    # Database-derived metrics
    with sqlite3.connect(DB_PATH) as conn:
        # Unique MACs in last 24h
        day_ago = int(time.time()) - 86400
        row = conn.execute("SELECT COUNT(DISTINCT mac_hash) FROM miner_macs WHERE last_ts >= ?", (day_ago,)).fetchone()
        unique_24h = row[0] if row else 0
        lines.append(f"rustchain_mac_unique_24h {unique_24h}")

        # Stale attestations (older than TTL)
        stale_cutoff = int(time.time()) - ENROLL_TICKET_TTL_S
        row = conn.execute("SELECT COUNT(*) FROM miner_attest_recent WHERE ts_ok < ?", (stale_cutoff,)).fetchone()
        stale_count = row[0] if row else 0
        lines.append(f"rustchain_attest_stale {stale_count}")

        # Active attestations (within TTL)
        row = conn.execute("SELECT COUNT(*) FROM miner_attest_recent WHERE ts_ok >= ?", (stale_cutoff,)).fetchone()
        active_count = row[0] if row else 0
        lines.append(f"rustchain_attest_active {active_count}")

    return "\n".join(lines) + "\n"

def _metrics_enroll_text() -> str:
    """Generate Prometheus-format enrollment metrics"""
    lines = [f"rustchain_enroll_ok_total {ENROLL_OK}"]
    for reason, count in ENROLL_REJ.items():
        lines.append(f'rustchain_enroll_rejects_total{{reason="{reason}"}} {count}')
    return "\n".join(lines) + "\n"

@app.route('/metrics_mac', methods=['GET'])
def metrics_mac():
    """Prometheus-format MAC/attestation/enrollment metrics"""
    return _metrics_mac_text() + _metrics_enroll_text(), 200, {'Content-Type': 'text/plain; version=0.0.4'}

# ---------- RIP-0147c: Ops Attestation Debug Endpoint ----------
@app.route('/ops/attest/debug', methods=['POST'])
def attest_debug():
    """Debug endpoint: show miner's enrollment eligibility"""
    # SECURITY FIX 2026-02-15: Require admin key - exposes internal config + MAC hashes
    admin_error = _require_admin_request(request)
    if admin_error:
        return admin_error
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON body"}), 400

    # Extract client IP (handle nginx proxy)
    client_ip = get_client_ip()
    miner = data.get('miner') or data.get('miner_id')

    if not miner:
        return jsonify({"error": "Missing miner"}), 400

    now = int(time.time())
    result = {
        "miner": miner,
        "timestamp": now,
        "config": {
            "ENROLL_REQUIRE_TICKET": ENROLL_REQUIRE_TICKET,
            "ENROLL_TICKET_TTL_S": ENROLL_TICKET_TTL_S,
            "ENROLL_REQUIRE_MAC": ENROLL_REQUIRE_MAC,
            "ENROLL_ALLOW_UNSIGNED_LEGACY": ENROLL_ALLOW_UNSIGNED_LEGACY,
            "MAC_MAX_UNIQUE_PER_DAY": MAC_MAX_UNIQUE_PER_DAY
        }
    }

    with sqlite3.connect(DB_PATH) as conn:
        # Check attestation
        attest_row = conn.execute(
            "SELECT ts_ok, device_family, device_arch, entropy_score FROM miner_attest_recent WHERE miner = ?",
            (miner,)
        ).fetchone()

        if attest_row:
            age = now - attest_row[0]
            result["attestation"] = {
                "found": True,
                "ts_ok": attest_row[0],
                "age_seconds": age,
                "is_fresh": age <= ENROLL_TICKET_TTL_S,
                "device_family": attest_row[1],
                "device_arch": attest_row[2],
                "entropy_score": attest_row[3]
            }
        else:
            result["attestation"] = {"found": False}

        # Check MACs
        day_ago = now - 86400
        mac_rows = fetch_page(
            conn,
            "SELECT mac_hash, first_ts, last_ts, count FROM miner_macs WHERE miner = ? AND last_ts >= ?",
            (miner, day_ago),
            limit=256,
            max_limit=256,
        )

        result["macs"] = {
            "unique_24h": len(mac_rows),
            "entries": [
                {"mac_hash": r[0], "first_ts": r[1], "last_ts": r[2], "count": r[3]}
                for r in mac_rows
            ]
        }

    # Run enrollment check
    allowed, check_result = check_enrollment_requirements(miner)
    result["would_pass_enrollment"] = allowed
    result["check_result"] = check_result

    return jsonify(result)

# ---------- Deep health checks ----------
def _db_rw_ok():
    try:
        with sqlite3.connect(DB_PATH, timeout=3) as c:
            c.execute("PRAGMA quick_check")
        return True
    except Exception:
        return False

def _backup_age_hours():
    # prefer node_exporter textfile metric if present; else look at latest file in backup dir
    metric = "/var/lib/node_exporter/textfile_collector/rustchain_backup.prom"
    try:
        if os.path.isfile(metric):
            with open(metric,"r") as f:
                for line in f:
                    if line.strip().startswith("rustchain_backup_timestamp_seconds"):
                        ts = int(line.strip().split()[-1])
                        return max(0, (time.time() - ts)/3600.0)
    except Exception:
        pass
    # fallback: scan backup dir
    bdir = "/var/backups/rustchain"
    try:
        files = sorted(glob.glob(os.path.join(bdir, "rustchain_*.db")), key=os.path.getmtime, reverse=True)
        if files:
            ts = os.path.getmtime(files[0])
            return max(0, (time.time() - ts)/3600.0)
    except Exception:
        pass
    return None

def _tip_age_slots():
    """Check tip freshness - query DB directly to avoid Response object

    Returns the number of slots since the most recent header, or None if
    the headers table is empty or the query fails.  A healthy chain that
    produces one block per slot should have an age of 0-2 slots.
    """
    try:
        with sqlite3.connect(DB_PATH, timeout=3) as db:
            row = db.execute("SELECT slot FROM headers ORDER BY slot DESC LIMIT 1").fetchone()
        if row is None:
            return None
        latest_slot = row[0]
        now_slot = current_slot()
        age = now_slot - latest_slot
        return max(0, age)
    except Exception:
        return None

def _settlement_lag_epochs(conn=None, now_epoch=None):
    """Epochs elapsed since the newest *settled* epoch.

    `conn` / `now_epoch` let a caller that already has a connection and the
    current epoch reuse them (`/epoch` is a hot path), without duplicating the
    bounding rule below - which is the part that is easy to get wrong.

    Block production and epoch settlement are independent subsystems, and
    nothing was watching the second one.  Epochs 91-174 (2026-03-03 to
    2026-05-27) were never settled: `settle_epoch` returned early on an empty
    miner set without writing an `epoch_state` row or logging, so 84
    consecutive epochs left no trace at all.  Blocks kept being produced
    throughout, so `tip_age_slots` stayed at 0 and `/health` reported
    `ok: true` for the entire 84 days.  183 miners enrolled and were paid
    nothing.  This is the signal that would have caught it on day one.

    Returns `(lag_epochs, last_settled_epoch)`; either may be None when the
    state is genuinely unknown (nothing settled on record, or the query
    failed).  Never raises - health reporting must not take the node down.
    """
    # Bound by the current epoch on purpose.  `epoch_state` still carries rows
    # from the pre-2025-12 numbering scheme (values in the 20000s, plus a stray
    # 424 settled in Dec 2025).  An unbounded MAX() picks one of those, yields
    # a *negative* lag, and reports perfect health during exactly the stall
    # this exists to detect.
    _SQL = "SELECT MAX(epoch) FROM epoch_state WHERE settled = 1 AND epoch <= ?"
    try:
        if now_epoch is None:
            now_epoch = slot_to_epoch(current_slot())
        if conn is not None:
            row = conn.execute(_SQL, (now_epoch,)).fetchone()
        else:
            with sqlite3.connect(DB_PATH, timeout=3) as db:
                row = db.execute(_SQL, (now_epoch,)).fetchone()
        last_settled = row[0] if row else None
        if last_settled is None:
            return None, None
        return max(0, now_epoch - int(last_settled)), int(last_settled)
    except Exception:
        return None, None

# ============= READINESS AGGREGATOR (RIP-0143) =============

# Global metrics snapshot for lightweight readiness checks
METRICS_SNAPSHOT = {}

@app.route('/ops/readiness', methods=['GET'])
def ops_readiness():
    """Single PASS/FAIL aggregator for all go/no-go checks"""
    # SECURITY FIX 2026-02-15: Only show detailed checks to admin
    admin_view = is_admin(request)
    out = {"ok": True, "checks": []}

    # Health check
    try:
        out["checks"].append({"name": "health", "ok": True})
    except Exception:
        out["checks"].append({"name": "health", "ok": False})
        out["ok"] = False

    # Tip age
    try:
        with _db() as db:
            # Headers table stores a server-side `ts` column (see /headers/tip).
            # Avoid relying on a `header_json` column which may not exist.
            r = db.execute("SELECT ts FROM headers ORDER BY slot DESC LIMIT 1").fetchone()
            ts = int(r["ts"]) if (r and r["ts"]) else 0
            age = max(0, int(time.time()) - ts) if ts else 999999
        ok_age = age < 1200  # 20 minutes max
        out["checks"].append({"name": "tip_age_s", "ok": ok_age, "val": age})
        out["ok"] &= ok_age
    except Exception as e:
        # Avoid leaking internal DB/schema details.
        out["checks"].append({"name": "tip_age_s", "ok": False, "err": "unavailable"})
        out["ok"] = False

    # Headers count
    try:
        with _db() as db:
            cnt = db.execute("SELECT COUNT(*) c FROM headers").fetchone()
            if cnt:
                cnt_val = int(cnt["c"])
            else:
                cnt_val = 0
        ok_cnt = cnt_val > 0
        out["checks"].append({"name": "headers_count", "ok": ok_cnt, "val": cnt_val})
        out["ok"] &= ok_cnt
    except Exception as e:
        out["checks"].append({"name": "headers_count", "ok": False, "err": "unavailable"})
        out["ok"] = False

    # Metrics presence (optional - graceful degradation)
    try:
        mm = [
            "rustchain_header_count",
            "rustchain_ticket_rejects_total",
            "rustchain_mem_remember_total"
        ]
        okm = all(k in METRICS_SNAPSHOT for k in mm) if METRICS_SNAPSHOT else True
        out["checks"].append({"name": "metrics_keys", "ok": okm, "keys": mm})
        out["ok"] &= okm
    except Exception as e:
        out["checks"].append({"name": "metrics_keys", "ok": False, "err": "unavailable"})
        out["ok"] = False

    # Strip detailed checks for non-admin requests
    if not admin_view:
        return jsonify({"ok": out["ok"]}), (200 if out["ok"] else 503)
    return jsonify(out), (200 if out["ok"] else 503)

@app.route('/health', methods=['GET'])
def api_health():
    ok_db = _db_rw_ok()
    age_h = _backup_age_hours()
    tip_age = _tip_age_slots()
    settlement_lag, last_settled = _settlement_lag_epochs()
    # Settlement lag is reported but deliberately does NOT flip `ok`.  A 503
    # pulls the node out of load-balancer rotation, which would stop miners
    # enrolling - the opposite of what a settlement stall needs.  Enrollment
    # data is what makes a stalled epoch recoverable later.  Expose the number
    # and let alerting act on it.
    ok = ok_db and (age_h is None or age_h < 36)
    return jsonify({
        "ok": bool(ok),
        "version": APP_VERSION,
        "uptime_s": int(time.time() - APP_START_TS),
        "db_rw": bool(ok_db),
        "backup_age_hours": age_h,
        "tip_age_slots": tip_age,
        "settlement_lag_epochs": settlement_lag,
        "last_settled_epoch": last_settled
    }), (200 if ok else 503)

@app.route('/ready', methods=['GET'])
def api_ready():
    # "ready" means DB reachable and migrations applied (schema_version exists).
    try:
        with sqlite3.connect(DB_PATH, timeout=3) as c:
            c.execute("SELECT 1 FROM schema_version LIMIT 1")
        return jsonify({"ready": True, "version": APP_VERSION}), 200
    except Exception:
        return jsonify({"ready": False, "version": APP_VERSION}), 503

def _open_db_readonly(path, timeout=3):
    """Open the node DB read-only for health probes.

    A plain ``sqlite3.connect`` on a wrong or deleted ``DB_PATH`` silently
    creates a fresh empty database, so a health check built on it reports an
    "empty node" instead of a broken one.  ``mode=ro`` makes a missing file
    raise ``sqlite3.OperationalError`` and never writes anything to disk.
    """
    from urllib.parse import quote
    uri = "file:" + quote(os.path.abspath(path)) + "?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=timeout)


@app.route('/health/sync', methods=['GET'])
@app.route('/api/sync-status', methods=['GET'])
def api_sync_status():
    """Sync status health check for monitoring systems (Prometheus, Datadog) (fixes #8507).

    200 + ``ok: true`` means the node's chain DB was read successfully;
    ``is_synced`` then says whether the local tip is within 2 slots of the
    network slot.  Any failure to read the DB (missing/locked/corrupt file,
    missing ``headers`` table) returns 503 + ``ok: false`` with a typed
    ``error`` field, mirroring ``/ready`` (#8617).  A health check must never
    report healthy while the storage behind it is broken.
    """
    def _unavailable(error):
        return jsonify({
            "ok": False,
            "is_synced": False,
            "error": error,
        }), 503

    try:
        net_block = max(0, int(current_slot()))
        db = _open_db_readonly(DB_PATH)
        try:
            tbl = db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='headers'"
            ).fetchone()
            if not tbl:
                # init_db() always creates `headers`; its absence means the DB
                # is not the node's (wrong path) or the schema never ran.
                return _unavailable("headers_table_missing")
            row = db.execute("SELECT MAX(slot) FROM headers").fetchone()
        finally:
            db.close()
    except sqlite3.Error:
        return _unavailable("db_unavailable")
    except Exception:
        return _unavailable("sync_status_unavailable")

    curr_block = int(row[0]) if row and row[0] is not None else 0
    lag = max(0, net_block - curr_block)
    is_synced = curr_block > 0 and lag <= 2
    return jsonify({
        "ok": True,
        "is_synced": bool(is_synced),
        "current_block": curr_block,
        "network_block": net_block,
        "lag_slots": lag,
    }), 200

@app.route('/metrics', methods=['GET'])
@app.route('/api/metrics', methods=['GET'])
def metrics():
    """Prometheus metrics endpoint"""
    payload = generate_latest()
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    payload += _attestation_pool_prometheus_text().encode("utf-8")
    return Response(payload, content_type=CONTENT_TYPE_LATEST)


@app.route('/consensus/round_robin_status', methods=['GET'])
def consensus_round_robin_status():
    """Current round-robin rotation status.

    Ported from rewards_implementation_rip200.register_rewards_rip200() — the only
    route there without a native counterpart. Admin-gated, as it was: it exposes
    every attested miner and the consensus rotation.
    """
    admin_key = request.headers.get("X-Admin-Key", "")
    expected_key = os.environ.get("RC_ADMIN_KEY", "")
    if not expected_key:
        return jsonify({"error": "RC_ADMIN_KEY not configured — endpoint disabled"}), 503
    if not hmac.compare_digest(admin_key, expected_key):
        return jsonify({"error": "Unauthorized — admin key required"}), 401

    from rip_200_round_robin_1cpu1vote import (
        get_attested_miners, get_round_robin_producer,
        get_chain_age_years, get_time_aged_multiplier,
    )
    current = current_slot()
    attested_miners = get_attested_miners(DB_PATH, int(time.time()))
    chain_age = get_chain_age_years(current)
    return jsonify({
        "current_slot": current,
        "current_producer": get_round_robin_producer(current, attested_miners),
        "rotation_size": len(attested_miners),
        "attested_miners": [
            {"miner_id": m, "device_arch": a,
             "multiplier": round(get_time_aged_multiplier(a, chain_age), 3)}
            for m, a in attested_miners
        ],
        "chain_age_years": round(chain_age, 2),
    })

@app.route('/rewards/settle', methods=['POST'])
def api_rewards_settle():
    """Settle rewards for a specific epoch (admin/cron callable)"""
    # SECURITY: settling rewards mutates chain state; require admin key.
    admin_key_env = os.environ.get("RC_ADMIN_KEY", "")
    if not admin_key_env:
        return jsonify({"ok": False, "reason": "admin_key_unset", "code": "ADMIN_KEY_UNSET"}), 503
    admin_key = request.headers.get("X-Admin-Key", "") or request.headers.get("X-API-Key", "")
    if not hmac.compare_digest(admin_key, admin_key_env):
        return jsonify({"ok": False, "reason": "admin_required"}), 401

    if not HAVE_REWARDS or settle_epoch is None:
        # Checked after auth so an unauthenticated caller learns nothing about
        # module state. Fail closed and say why, rather than a NameError 500.
        return jsonify({"ok": False, "reason": "rewards_module_unavailable",
                        "code": "REWARDS_MODULE_UNAVAILABLE"}), 503

    body = request.get_json(force=True, silent=True)
    if body is None:
        body = {}
    if not isinstance(body, dict):
        return jsonify({"ok": False, "error": "JSON object required"}), 400

    epoch_raw = body.get("epoch", -1)
    if isinstance(epoch_raw, bool) or not isinstance(epoch_raw, int):
        return jsonify({"ok": False, "error": "epoch must be an integer"}), 400
    epoch = epoch_raw
    if epoch < 0:
        return jsonify({"ok": False, "error": "epoch required"}), 400

    # Reject future epochs — only current or past epochs may be settled.
    current_epoch = slot_to_epoch(current_slot())
    if epoch > current_epoch:
        return jsonify({"ok": False, "error": "epoch_not_reached",
                        "requested": epoch, "current_epoch": current_epoch}), 400

    with sqlite3.connect(DB_PATH) as db:
        res = settle_epoch(db, epoch)
        # FEDERATION Layer 2: record bridge reconciliation snapshot for this
        # epoch. Idempotent — safe to call repeatedly. Does NOT block or
        # invalidate the settle response if the snapshot fails (the snapshot
        # is an audit artifact, not a settlement requirement).
        if HAVE_BRIDGE:
            try:
                snap_result = record_reconciliation_snapshot(db, epoch=epoch)
                if isinstance(res, dict):
                    res["bridge_reconciliation_snapshot"] = {
                        "epoch": snap_result.get("epoch"),
                        "state_hash": snap_result.get("state_hash"),
                        "bridged_supply_committed": snap_result.get(
                            "bridged_supply_committed"
                        ),
                        "created": snap_result.get("created", False),
                    }
            except Exception as _snap_exc:
                print(
                    f"[FEDERATION] reconciliation snapshot at epoch {epoch} "
                    f"failed (non-fatal): {_snap_exc}"
                )
    return jsonify(res)

@app.route('/rewards/epoch/<int:epoch>', methods=['GET'])
def api_rewards_epoch(epoch: int):
    """Get reward distribution for a specific epoch"""
    try:
        limit = max(1, min(int(request.args.get("limit", "200")), 1000))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "limit must be an integer"}), 400
    try:
        offset = max(0, int(request.args.get("offset", "0")))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "offset must be an integer"}), 400

    with sqlite3.connect(DB_PATH) as db:
        rows = db.execute(
            "SELECT miner_id, share_i64 FROM epoch_rewards WHERE epoch=? ORDER BY miner_id LIMIT ? OFFSET ?",
            (epoch, limit, offset)
        ).fetchall()

    return jsonify({
        "epoch": epoch,
        "limit": limit,
        "offset": offset,
        "rewards": [
            {
                "miner_id": r[0],
                "share_i64": int(r[1]),
                "share_rtc": int(r[1]) / UNIT
            } for r in rows
        ]
    })

@app.route('/wallet/balance', methods=['GET'])
def api_wallet_balance():
    """Get balance for a specific miner"""
    raw_miner_id = request.args.get("miner_id")
    raw_address = request.args.get("address")
    miner_id = _validated_wallet_query_id(raw_miner_id)
    address = _validated_wallet_query_id(raw_address)
    miner_id_supplied = raw_miner_id is not None and raw_miner_id != ""
    address_supplied = raw_address is not None and raw_address != ""

    if miner_id_supplied and not miner_id:
        return jsonify({"ok": False, "error": "invalid miner_id"}), 400

    if address_supplied and not address:
        return jsonify({"ok": False, "error": "invalid miner_id"}), 400

    if miner_id and address and miner_id != address:
        return jsonify({
            "ok": False,
            "error": "miner_id and address must match when both are provided",
        }), 400

    if not miner_id:
        miner_id = address

    if not miner_id:
        return jsonify({"ok": False, "error": "miner_id or address required"}), 400

    with sqlite3.connect(DB_PATH) as db:
        try:
            # Newer schema
            row = db.execute("SELECT amount_i64 FROM balances WHERE miner_id=?", (miner_id,)).fetchone()
            amt = int(row[0]) if row else 0
        except sqlite3.OperationalError:
            # Legacy schema: balances(miner_pk, balance_rtc)
            row = db.execute("SELECT balance_rtc FROM balances WHERE miner_pk=?", (miner_id,)).fetchone()
            bal_rtc = float(row[0]) if row else 0.0
            amt = int(round(bal_rtc * UNIT))

    return jsonify({
        "miner_id": miner_id,
        "amount_i64": amt,
        "amount_rtc": amt / UNIT
    })


# Conservative identifier grammar for /api/wallet/<id>: RTC address, wallet
# name, or namespaced miner id (e.g. "github:user"). Bounds length so a
# direct caller cannot use oversized ids for request/DB/response amplification.
_API_WALLET_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,80}$")


def _validated_wallet_query_id(raw_value):
    """Return a wallet query identifier only if it is already canonical."""
    if not isinstance(raw_value, str):
        return ""
    if raw_value != raw_value.strip():
        return ""
    if not _API_WALLET_ID_RE.match(raw_value):
        return ""
    return raw_value


# NOTE: any future *static* route under /api/wallet/ (e.g. /api/wallet/list)
# must be declared BEFORE this variable rule or Werkzeug will capture it here.
@app.route('/api/wallet/<miner_id>', methods=['GET'])
def api_wallet_lookup(miner_id):
    """Canonical read-only balance lookup by miner_id / RTC address.

    Alias of /wallet/balance so /api/wallet/<id> — the path used by the block
    explorer, dashboard, and external tooling — resolves on the node origin
    instead of returning 404 (the route previously lived only in the separate
    rustchain_dashboard.py app, which is not the process nginx proxies to).
    Read-only; mirrors existing public /wallet/balance behaviour, so it
    exposes no data that was not already reachable. Malformed ids return 400
    (not a zero balance) so the prefix still distinguishes bad input.
    """
    miner_id = _validated_wallet_query_id(miner_id)
    if not miner_id:
        return jsonify({"ok": False, "error": "invalid miner_id"}), 400
    try:
        with sqlite3.connect(DB_PATH) as db:
            try:
                # Newer schema: balances(miner_id, amount_i64)
                row = db.execute("SELECT amount_i64 FROM balances WHERE miner_id=?", (miner_id,)).fetchone()
                amt = int(row[0]) if row else 0
            except sqlite3.OperationalError as schema_err:
                # Only fall back for the expected missing-column case; re-raise
                # genuine operational failures instead of masking them.
                if "no such column" not in str(schema_err).lower():
                    raise
                # Legacy schema: balances(miner_pk, balance_rtc)
                row = db.execute("SELECT balance_rtc FROM balances WHERE miner_pk=?", (miner_id,)).fetchone()
                amt = int(round(float(row[0]) * UNIT)) if row else 0
    except sqlite3.OperationalError:
        return jsonify({"ok": False, "error": "balance lookup unavailable"}), 503
    return jsonify({
        "miner_id": miner_id,
        "amount_i64": amt,
        "amount_rtc": amt / UNIT
    })


_WALLET_TX_HASH_RE = re.compile(r"^[0-9a-fA-F]{32}$")


def _wallet_tx_status_response(tx_hash: str, status: str, block_height=None,
                               confirmations: int = 0):
    body = {
        "ok": True,
        "tx_hash": tx_hash,
        "status": status,
        "confirmations": confirmations,
        "block_height": block_height,
    }
    return jsonify(body)


def _wallet_tx_has_table(db, table_name: str) -> bool:
    try:
        row = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None


def _wallet_tx_parse_ledger_transfer(row):
    reason = str(row["reason"] or "")
    direction, sep, rest = reason.partition(":")
    if not sep or direction not in ("transfer_in", "transfer_out"):
        return None
    counterparty, sep, tx_hash = rest.rpartition(":")
    if not sep or not counterparty or not _WALLET_TX_HASH_RE.fullmatch(tx_hash):
        return None
    delta = int(row["delta_i64"])
    if direction == "transfer_out" and delta >= 0:
        return None
    if direction == "transfer_in" and delta <= 0:
        return None
    return {
        "direction": direction,
        "wallet": str(row["miner_id"]),
        "counterparty": counterparty,
        "amount_i64": abs(delta),
        "epoch": row["epoch"],
        "tx_hash": tx_hash.lower(),
    }


def _wallet_tx_verified_ledger_height(db, tx_hash: str):
    if not _wallet_tx_has_table(db, "ledger"):
        return None

    rows = db.execute(
        """
        SELECT ts, epoch, miner_id, delta_i64, reason
        FROM ledger
        WHERE reason LIKE ?
        ORDER BY ts DESC, rowid DESC
        LIMIT 8
        """,
        (f"%:{tx_hash}",),
    ).fetchall()
    parsed = [
        item for item in (_wallet_tx_parse_ledger_transfer(row) for row in rows)
        if item and item["tx_hash"] == tx_hash
    ]

    outs = [item for item in parsed if item["direction"] == "transfer_out"]
    ins = [item for item in parsed if item["direction"] == "transfer_in"]
    matches = []
    for out_row in outs:
        for in_row in ins:
            if (
                out_row["wallet"] == in_row["counterparty"]
                and out_row["counterparty"] == in_row["wallet"]
                and out_row["amount_i64"] == in_row["amount_i64"]
            ):
                matches.append((out_row, in_row))

    if len(matches) != 1:
        return None

    out_row, in_row = matches[0]
    if out_row["epoch"] == in_row["epoch"] and out_row["epoch"] is not None:
        try:
            return int(out_row["epoch"])
        except (TypeError, ValueError):
            return None
    return None


def _wallet_tx_pending_row_status(db, tx_hash: str):
    if not _wallet_tx_has_table(db, "pending_ledger"):
        return None, None

    rows = db.execute(
        """
        SELECT id, epoch, status, confirmed_at, created_at, ts
        FROM pending_ledger
        WHERE tx_hash = ?
        ORDER BY COALESCE(confirmed_at, created_at, ts, 0) DESC, id DESC
        LIMIT 2
        """,
        (tx_hash,),
    ).fetchall()
    if not rows:
        return None, None
    if len(rows) > 1:
        return "ambiguous", None

    row = rows[0]
    raw_status = str(row["status"] or "pending").lower()
    if raw_status == "confirmed":
        block_height = _wallet_tx_verified_ledger_height(db, tx_hash)
        if block_height is not None:
            return "confirmed", block_height
        return "pending", None
    if raw_status in {"voided", "failed", "rejected", "cancelled", "expired"}:
        return "failed", None
    return "pending", None


@app.route('/wallet/tx/<tx_hash>', methods=['GET'])
def api_wallet_tx_status(tx_hash: str):
    """Return a status-only transaction lookup for wallet clients.

    The route is intentionally public but does not expose participants, amounts,
    pending IDs, internal reasons, or void details. A transaction is reported as
    confirmed only after matching both immutable ledger entries for the hash.
    """
    tx_hash = str(tx_hash or "").strip().lower()
    if not _WALLET_TX_HASH_RE.fullmatch(tx_hash):
        return jsonify({
            "ok": False,
            "error": "tx_hash must be exactly 32 hexadecimal characters",
        }), 400

    try:
        with sqlite3.connect(DB_PATH) as db:
            db.row_factory = sqlite3.Row
            status, block_height = _wallet_tx_pending_row_status(db, tx_hash)
            if status == "ambiguous":
                return jsonify({
                    "ok": False,
                    "error": "ambiguous_transaction",
                }), 409
            if status:
                return _wallet_tx_status_response(
                    tx_hash,
                    status,
                    block_height=block_height,
                    confirmations=1 if status == "confirmed" else 0,
                )

            block_height = _wallet_tx_verified_ledger_height(db, tx_hash)
            if block_height is not None:
                return _wallet_tx_status_response(
                    tx_hash,
                    "confirmed",
                    block_height=block_height,
                    confirmations=1,
                )
    except sqlite3.Error:
        return jsonify({"ok": False, "error": "transaction_lookup_unavailable"}), 503

    return jsonify({
        "ok": False,
        "tx_hash": tx_hash,
        "status": "not_found",
        "error": "transaction_not_found",
    }), 404


@app.route('/wallet/history', methods=['GET'])
def api_wallet_history():
    """Get unified transaction history for a wallet (fixes #775, #886).

    Queries both the ``ledger`` table (immutable transfer log) and the
    ``epoch_rewards`` table (mining payouts) and returns them in a single
    time-sorted response with ``limit``/``offset`` pagination.
    """
    miner_id = request.args.get("miner_id", "").strip()
    address = request.args.get("address", "").strip()

    if miner_id and address and miner_id != address:
        return jsonify({
            "ok": False,
            "error": "miner_id and address must match when both are provided",
        }), 400

    if not miner_id:
        miner_id = address

    if not miner_id:
        return jsonify({"ok": False, "error": "miner_id or address required"}), 400

    try:
        limit = max(1, min(int(request.args.get("limit", "50")), 200))
    except (ValueError, TypeError):
        return jsonify({"ok": False, "error": "limit must be an integer"}), 400

    try:
        offset = max(0, min(int(request.args.get("offset", "0")), 9_800))
    except (ValueError, TypeError):
        return jsonify({"ok": False, "error": "offset must be an integer"}), 400

    transactions = []

    with sqlite3.connect(DB_PATH) as db:
        # --- Ledger entries (transfers) ---
        _history_cap = offset + limit
        try:
            ledger_rows = db.execute(
                """
                SELECT ts, epoch, miner_id, delta_i64, reason
                FROM ledger
                WHERE miner_id = ?
                ORDER BY ts DESC
                LIMIT ?
                """,
                (miner_id, _history_cap),
            ).fetchall()

            for ts, epoch, _mid, delta_i64, reason in ledger_rows:
                reason_str = str(reason or "")
                if reason_str.startswith("transfer_in:"):
                    parts = reason_str.split(":")
                    tx_type = "transfer_in"
                    from_addr = parts[1] if len(parts) > 1 else None
                    tx_hash = parts[2] if len(parts) > 2 else None
                elif reason_str.startswith("transfer_out:"):
                    parts = reason_str.split(":")
                    tx_type = "transfer_out"
                    from_addr = parts[1] if len(parts) > 1 else None
                    tx_hash = parts[2] if len(parts) > 2 else None
                else:
                    tx_type = "ledger"
                    from_addr = None
                    tx_hash = None

                entry = {
                    "type": tx_type,
                    "amount": abs(int(delta_i64)) / UNIT,
                    "epoch": int(epoch) if epoch else None,
                    "timestamp": int(ts) if ts else 0,
                    "tx_hash": tx_hash,
                    "reason": reason_str or None,
                }
                if tx_type == "transfer_in":
                    entry["from"] = from_addr
                elif tx_type == "transfer_out":
                    entry["to"] = from_addr
                transactions.append(entry)
        except Exception:
            pass  # ledger table may not exist on all nodes

        # --- Epoch rewards (mining payouts) ---
        try:
            reward_rows = db.execute(
                """
                SELECT er.epoch, er.share_i64, es.accepted_blocks
                FROM epoch_rewards er
                LEFT JOIN epoch_state es ON er.epoch = es.epoch
                WHERE er.miner_id = ?
                ORDER BY er.epoch DESC
                LIMIT ?
                """,
                (miner_id, _history_cap),
            ).fetchall()

            for epoch, share_i64, _blocks in reward_rows:
                transactions.append({
                    "type": "reward",
                    "amount": int(share_i64) / UNIT,
                    "epoch": int(epoch),
                    "timestamp": 0,
                    "tx_hash": None,
                })
        except Exception:
            pass  # epoch_rewards table may not exist on all nodes

        # --- Pending ledger entries (in-flight transfers) ---
        try:
            pending_rows = db.execute(
                """
                SELECT ts, from_miner, to_miner, amount_i64, reason,
                       status, tx_hash, COALESCE(created_at, ts) as created
                FROM pending_ledger
                WHERE from_miner = ? OR to_miner = ?
                ORDER BY COALESCE(created_at, ts) DESC
                LIMIT ?
                """,
                (miner_id, miner_id, _history_cap),
            ).fetchall()

            for ts, from_m, to_m, amt, reason, status, tx_hash, created in pending_rows:
                if status == "confirmed":
                    continue  # already captured in ledger table
                tx_type = "transfer_out" if from_m == miner_id else "transfer_in"
                entry = {
                    "type": tx_type,
                    "amount": abs(int(amt)) / UNIT,
                    "epoch": None,
                    "timestamp": int(created or ts or 0),
                    "tx_hash": tx_hash,
                    "status": status,
                }
                if tx_type == "transfer_in":
                    entry["from"] = from_m
                else:
                    entry["to"] = to_m
                transactions.append(entry)
        except Exception:
            pass

    # Sort all transactions by timestamp descending
    transactions.sort(key=lambda t: t.get("timestamp", 0), reverse=True)
    total = len(transactions)

    # Apply pagination
    page = transactions[offset:offset + limit]

    return jsonify({
        "ok": True,
        "miner_id": miner_id,
        "transactions": page,
        "total": total,
    })

@app.route('/wallet/tx/<tx_hash>', methods=['GET'])
def api_wallet_tx_lookup(tx_hash):
    """Look up a single transaction by hash.

    Searches ``pending_ledger`` (in-flight) and ``ledger`` (immutable) for a
    row matching the given ``tx_hash``.  Returns a bounded JSON response that
    matches the mobile-wallet ``TransactionResponse`` schema.
    """
    tx_hash = (tx_hash or "").strip()
    if not tx_hash:
        return jsonify({"ok": False, "error": "tx_hash required"}), 400

    with sqlite3.connect(DB_PATH) as db:
        # --- Pending ledger (in-flight) ---
        try:
            row = db.execute(
                """
                SELECT ts, from_miner, to_miner, amount_i64, reason,
                       status, tx_hash, COALESCE(created_at, ts) as created
                FROM pending_ledger
                WHERE tx_hash = ?
                LIMIT 1
                """,
                (tx_hash,),
            ).fetchone()
        except Exception:
            row = None

        if row:
            ts, from_m, to_m, amt, reason, status, _tx, created = row
            is_transfer_out = from_m is not None
            return jsonify({
                "ok": True,
                "tx_hash": _tx,
                "status": status or "pending",
                "verified": False,
                "confirmations": 0,
                "block_height": None,
                "amount": abs(int(amt)) / UNIT if amt else 0,
                "from": from_m if is_transfer_out else None,
                "to": to_m if is_transfer_out else from_m,
                "timestamp": int(created or ts or 0),
                "reason": reason or None,
            })

        # --- Immutable ledger (confirmed transfers) ---
        # Escape SQL LIKE wildcards so a tx_hash containing '%' or '_'
        # cannot match unrelated rows.
        escaped = tx_hash.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        try:
            row = db.execute(
                """
                SELECT ts, epoch, miner_id, delta_i64, reason
                FROM ledger
                WHERE reason LIKE ? ESCAPE '\\'
                ORDER BY ts DESC
                LIMIT 1
                """,
                (f"%:{escaped}",),
            ).fetchone()
        except Exception:
            row = None

        if row:
            ts, epoch, _mid, delta_i64, reason = row
            reason_str = str(reason or "")
            tx_type = "unknown"
            if reason_str.startswith("transfer_in:"):
                tx_type = "transfer_in"
            elif reason_str.startswith("transfer_out:"):
                tx_type = "transfer_out"
            return jsonify({
                "ok": True,
                "tx_hash": tx_hash,
                "status": "confirmed",
                "verified": True,
                "confirmations": 1,
                "block_height": int(epoch) if epoch else None,
                "amount": abs(int(delta_i64)) / UNIT if delta_i64 else 0,
                "timestamp": int(ts) if ts else 0,
                "type": tx_type,
                "reason": reason_str,
            })

    return jsonify({
        "ok": False,
        "tx_hash": tx_hash,
        "status": "not_found",
        "message": "transaction not found",
    }), 404


# =============================================================================
# 2-PHASE COMMIT PENDING LEDGER SYSTEM
# Added 2026-02-03 - Security fix for transfer logging
# =============================================================================

# Configuration
CONFIRMATION_DELAY_SECONDS = int(os.environ.get("RC_CONFIRMATION_DELAY_SECONDS", "86400"))  # mainnet 24h; testnet sets 0 for instant faucet drips
SOPHIACHECK_WEBHOOK = None  # Set via env var RC_SOPHIACHECK_WEBHOOK

# Alert thresholds
ALERT_THRESHOLD_WARNING = 1000 * 1000000     # 1000 RTC in micro-units
ALERT_THRESHOLD_CRITICAL = 10000 * 1000000   # 10000 RTC in micro-units

def send_sophiacheck_alert(alert_type, message, data):
    """Send alert to SophiaCheck Discord webhook"""
    import requests
    webhook_url = os.environ.get("RC_SOPHIACHECK_WEBHOOK")
    if not webhook_url:
        return
    
    colors = {
        "warning": 16776960,   # Yellow
        "critical": 16711680,  # Red
        "info": 3447003        # Blue
    }
    
    embed = {
        "title": f"🔐 SophiaCheck {alert_type.upper()}",
        "description": message,
        "color": colors.get(alert_type, 3447003),
        "fields": [
            {"name": k, "value": str(v), "inline": True}
            for k, v in data.items()
        ],
        "timestamp": datetime.utcnow().isoformat()
    }
    
    try:
        requests.post(webhook_url, json={"embeds": [embed]}, timeout=5)
    except Exception as e:
        print(f"[SophiaCheck] Alert failed: {e}")


@app.route('/wallet/transfer', methods=['POST'])
def wallet_transfer_v2():
    """Transfer RTC between miner wallets - NOW WITH 2-PHASE COMMIT"""
    # SECURITY: Require admin key for internal transfers.
    # FAIL-CLOSED (cherry-pick from #5174): if RC_ADMIN_KEY is unset/empty,
    # `hmac.compare_digest("", "")` returns True and the endpoint would be
    # unauthenticated. Reject with 503 before reaching the comparison so
    # the bug cannot resurface if module-level startup checks are bypassed.
    admin_key_env = os.environ.get("RC_ADMIN_KEY", "")
    if not admin_key_env:
        return jsonify({
            "error": "RC_ADMIN_KEY not configured on server",
            "code": "ADMIN_KEY_UNSET",
            "hint": "Set the RC_ADMIN_KEY environment variable or use /wallet/transfer/signed"
        }), 503
    admin_key = request.headers.get("X-Admin-Key", "")
    if not hmac.compare_digest(admin_key, admin_key_env):
        return jsonify({
            "error": "Unauthorized - admin key required",
            "hint": "Use /wallet/transfer/signed for user transfers"
        }), 401

    data = request.get_json(silent=True)
    pre = validate_wallet_transfer_admin(data)
    if not pre.ok:
        # Hardening: malformed/edge payloads should never produce server 500s.
        return jsonify({"error": pre.error, "details": pre.details}), 400

    from_miner = pre.details["from_miner"]
    to_miner = pre.details["to_miner"]
    amount_rtc = pre.details["amount_rtc"]
    amount_i64 = int(pre.details["amount_i64"])
    # AUDIT HARDENING (2026-08-20, live on both prod nodes): `reason` is
    # REQUIRED (`memo` accepted as fallback attribution). 86% of historical
    # payouts carried no attribution because the silent default
    # "admin_transfer" was accepted.
    raw_reason = (data or {}).get("reason") or (data or {}).get("memo")
    if not isinstance(raw_reason, str) or not raw_reason.strip():
        return jsonify({
            "error": "reason_required",
            "hint": "Pass a non-empty `reason` (or `memo`), e.g. bounty:12444:poa-vs-storage:2026-08-22"
        }), 400
    reason = raw_reason.strip()
    if len(reason) > 500:
        # Explicit rejection instead of silent truncation - a truncated
        # reason is a corrupted audit record.
        return jsonify({"error": "reason_too_long", "max_chars": 500}), 400

    # PHASE-2 HARDENING (2026-08-22, live on both prod nodes):
    # `idempotency_key` is REQUIRED. A keyless admin transfer is a caller that
    # double-pays on retry, so it is rejected rather than silently accepted.
    # Every first-party payer sends a stable key (bounty_payout, auto-pay,
    # award_rtc, rtc-reward, rtc-pay, node_rewards, github_tip_bot, ut99,
    # otc bridge, minecraft bridge, faucet). Error split: missing/empty ->
    # idempotency_key_required; present-but-malformed -> invalid_idempotency_key.
    raw_idempotency_key = (data or {}).get("idempotency_key")
    if raw_idempotency_key is None or raw_idempotency_key == "":
        return jsonify({
            "error": "idempotency_key_required",
            "hint": "Pass a stable `idempotency_key` ([A-Za-z0-9._:-]{1,128}) unique to this "
                    "payment, e.g. bounty:12444:poa-vs-storage:2026-08-22. A retry with the "
                    "same key returns the existing pending row instead of paying twice."
        }), 400
    if not isinstance(raw_idempotency_key, str):
        return jsonify({"error": "invalid_idempotency_key"}), 400
    idempotency_key = raw_idempotency_key.strip()
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", idempotency_key):
        return jsonify({"error": "invalid_idempotency_key"}), 400
    
    now = int(time.time())
    confirms_at = now + CONFIRMATION_DELAY_SECONDS
    current_epoch = current_slot()
    
    # Generate transaction hash
    if idempotency_key:
        tx_data = f"wallet_transfer_idempotency:{idempotency_key}"
    else:
        tx_data = f"{from_miner}:{to_miner}:{amount_i64}:{now}:{os.urandom(8).hex()}"
    tx_hash = hashlib.sha256(tx_data.encode()).hexdigest()[:32]
    
    conn = sqlite3.connect(DB_PATH)
    try:
        c = conn.cursor()
        
        # SECURITY: Acquire write lock BEFORE reading balance to prevent
        # concurrent transfers from both passing the balance check.
        c.execute("BEGIN IMMEDIATE")

        if idempotency_key:
            existing = c.execute("""
                SELECT id, from_miner, to_miner, amount_i64, reason, status, confirms_at
                FROM pending_ledger
                WHERE tx_hash = ?
            """, (tx_hash,)).fetchone()
            if existing:
                pending_id, existing_from, existing_to, existing_amount, existing_reason, status, existing_confirms_at = existing
                if (
                    existing_from != from_miner or
                    existing_to != to_miner or
                    int(existing_amount) != amount_i64
                ):
                    # reason deliberately NOT compared: from/to/amount is the
                    # money-relevant triple, and legacy rows stored the old
                    # default reason "admin_transfer" - comparing it would
                    # 409 legitimate replays of pre-hardening payments and
                    # invite a manual re-pay under a fresh key (double-pay).
                    conn.rollback()
                    return jsonify({
                        "error": "idempotency_key_conflict",
                        "tx_hash": tx_hash,
                    }), 409

                if str(status or "") == "voided":
                    # A voided transfer must not replay as success. Callers
                    # that check only `ok` would read the void as "paid".
                    # Re-issuing after a void is a deliberate act: new key.
                    conn.rollback()
                    return jsonify({
                        "ok": False,
                        "error": "idempotency_key_voided",
                        "phase": "voided",
                        "tx_hash": tx_hash,
                        "hint": "This key's transfer was voided. Use a new idempotency_key to intentionally re-issue."
                    }), 409

                conn.rollback()
                return jsonify({
                    "ok": True,
                    "phase": status or "pending",
                    "pending_id": pending_id,
                    "tx_hash": tx_hash,
                    "from_miner": from_miner,
                    "to_miner": to_miner,
                    "amount_rtc": amount_rtc,
                    "confirms_at": existing_confirms_at,
                    "confirms_in_hours": CONFIRMATION_DELAY_SECONDS / 3600,
                    "message": "Transfer already pending for idempotency key."
                })
        
        # Check sender balance
        row = c.execute("SELECT amount_i64 FROM balances WHERE miner_id = ?", (from_miner,)).fetchone()
        sender_balance = row[0] if row else 0
        
        # Calculate pending debits (uncommitted outgoing transfers)
        pending_debits = c.execute("""
            SELECT COALESCE(SUM(amount_i64), 0) FROM pending_ledger 
            WHERE from_miner = ? AND status = 'pending'
        """, (from_miner,)).fetchone()[0]
        
        available_balance = sender_balance - pending_debits
        
        if available_balance < amount_i64:
            return jsonify({
                "error": "Insufficient available balance",
                "balance_rtc": sender_balance / 1000000,
                "pending_debits_rtc": pending_debits / 1000000,
                "available_rtc": available_balance / 1000000,
                "requested_rtc": amount_rtc
            }), 400
        
        # Insert into pending_ledger (NOT direct balance update!)
        c.execute("""
            INSERT INTO pending_ledger 
            (ts, epoch, from_miner, to_miner, amount_i64, reason, status, created_at, confirms_at, tx_hash)
            VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
        """, (now, current_epoch, from_miner, to_miner, amount_i64, reason, now, confirms_at, tx_hash))
        
        pending_id = c.lastrowid
        conn.commit()
        
        # Alert if over threshold
        if amount_i64 >= ALERT_THRESHOLD_CRITICAL:
            send_sophiacheck_alert("critical", f"Large transfer pending: {amount_rtc} RTC", {
                "from": from_miner,
                "to": to_miner,
                "amount_rtc": amount_rtc,
                "tx_hash": tx_hash,
                "confirms_in": "24 hours"
            })
        elif amount_i64 >= ALERT_THRESHOLD_WARNING:
            send_sophiacheck_alert("warning", f"Transfer pending: {amount_rtc} RTC", {
                "from": from_miner,
                "to": to_miner,
                "amount_rtc": amount_rtc,
                "tx_hash": tx_hash
            })
        
        return jsonify({
            "ok": True,
            "phase": "pending",
            "pending_id": pending_id,
            "tx_hash": tx_hash,
            "from_miner": from_miner,
            "to_miner": to_miner,
            "amount_rtc": amount_rtc,
            "confirms_at": confirms_at,
            "confirms_in_hours": CONFIRMATION_DELAY_SECONDS / 3600,
            "message": f"Transfer pending. Will confirm in {CONFIRMATION_DELAY_SECONDS // 3600} hours unless voided."
        })
    
    finally:
        conn.close()


def _pending_confirm_env_int(name, default):
    """Parse an int env var without crashing import on a bad value."""
    raw = os.environ.get(name, "")
    if raw in (None, ""):
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    # A non-positive override (e.g. "0" or a negative) is a misconfiguration. Fall
    # back to the default rather than silently clamping the batch size to 1, which
    # would throttle the confirm scheduler to one transfer per call with no error.
    return value if value >= 1 else default


# Bounded /pending/confirm: a single call confirms at most this many transfers so
# one run can't process an unbounded batch (the hourly scheduler keeps the queue
# drained in small, predictable chunks). Configurable, fail-safe on bad env.
PENDING_CONFIRM_DEFAULT_LIMIT = _pending_confirm_env_int("RC_PENDING_CONFIRM_DEFAULT_LIMIT", 100)
PENDING_CONFIRM_MAX_LIMIT = _pending_confirm_env_int("RC_PENDING_CONFIRM_MAX_LIMIT", 500)


def _pending_confirm_limit(raw_limit=None):
    """Clamp a requested confirm-batch limit to [1, PENDING_CONFIRM_MAX_LIMIT]."""
    if raw_limit in (None, ""):
        raw_limit = PENDING_CONFIRM_DEFAULT_LIMIT
    try:
        limit = int(raw_limit)
    except (TypeError, ValueError):
        raise ValueError("limit must be an integer")
    return max(1, min(limit, PENDING_CONFIRM_MAX_LIMIT))


def _pending_overdue_stats(c, now):
    """Read-only: how many pending transfers are past their confirm window, and
    the oldest one's overdue seconds. Pure observability — never mutates.

    On a DB error the counts come back as None, NOT 0, alongside
    `overdue_stats_measured: False` and an explicit `overdue_stats_error`.

    This used to return zeros. A locked pending_ledger therefore reported a
    healthy "0 overdue" — which is precisely the hourly confirmer's stop
    condition (confirm-pending.yml reads stale_pending_count, sees 0, logs
    "queue drained", breaks, and the run goes green). RTC delivery would halt
    while the job that exists to deliver it reported success. "Could not
    measure" is not "nothing to do"; callers must fail closed on None.
    """
    try:
        row = c.execute(
            """
            SELECT COUNT(*), COALESCE(MAX(? - confirms_at), 0)
            FROM pending_ledger
            WHERE status = 'pending' AND confirms_at <= ?
            """,
            (now, now),
        ).fetchone()
    except sqlite3.Error as e:
        # Degrade without 500ing the endpoint, but say plainly that the number
        # is unknown. Narrowed from bare Exception so genuine bugs still surface.
        print(f"[WARN] _pending_overdue_stats DB error (counts UNKNOWN, not 0): {e!r}",
              flush=True)
        return {
            "stale_pending_count": None,
            "max_confirm_overdue_seconds": None,
            "overdue_stats_measured": False,
            "overdue_stats_error": f"{type(e).__name__}: {e}",
        }
    return {
        "stale_pending_count": int(row[0] or 0),
        "max_confirm_overdue_seconds": max(0, int(row[1] or 0)),
        "overdue_stats_measured": True,
        "overdue_stats_error": None,
    }


@app.route('/pending/list', methods=['GET'])
def list_pending():
    """List pending transfers (Public if filtered by miner_id, else Admin only)"""
    miner_id = request.args.get('miner_id', '').strip()
    admin_key_env = os.environ.get("RC_ADMIN_KEY", "")
    
    is_admin = False
    if admin_key_env:
        admin_key = request.headers.get("X-Admin-Key", "") or request.headers.get("X-API-Key", "")
        if admin_key and hmac.compare_digest(admin_key, admin_key_env):
            is_admin = True
            
    # If not admin, we MUST have a miner_id to filter by to prevent bulk data leaks
    if not is_admin and not miner_id:
        if not admin_key_env:
            return jsonify({"error": "RC_ADMIN_KEY not configured on server", "code": "ADMIN_KEY_UNSET"}), 503
        return jsonify({"error": "Unauthorized. Provide miner_id for public check or Admin Key for full list."}), 401

    status_filter = request.args.get('status', 'pending')
    try:
        limit = int(request.args.get('limit', 100))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "limit must be an integer"}), 400
    limit = max(1, min(limit, 500))
    
    with sqlite3.connect(DB_PATH) as db:
        query = """
            SELECT id, ts, from_miner, to_miner, amount_i64, reason, status, 
                   confirms_at, voided_by, voided_reason, tx_hash
            FROM pending_ledger
        """
        where_clauses = []
        params = []
        
        if status_filter != 'all':
            where_clauses.append("status = ?")
            params.append(status_filter)
            
        if not is_admin or miner_id:
            # Non-admins can only see their own; admins see all unless they specifically filter
            where_clauses.append("(from_miner = ? OR to_miner = ?)")
            params.extend([miner_id, miner_id])
            
        if where_clauses:
            query += " WHERE " + " AND ".join(where_clauses)
            
        query += " ORDER BY id DESC"
        
        rows = fetch_page(db, query, tuple(params), limit=limit, max_limit=500)
        overdue_stats = _pending_overdue_stats(db, int(time.time()))

    items = []
    for r in rows:
        items.append({
            "id": r[0],
            "ts": r[1],
            "from_miner": r[2],
            "to_miner": r[3],
            "amount_rtc": r[4] / 1000000,
            "reason": r[5],
            "status": r[6],
            "confirms_at": r[7],
            "voided_by": r[8],
            "voided_reason": r[9],
            "tx_hash": r[10]
        })
    
    return jsonify({"ok": True, "count": len(items), "pending": items, **overdue_stats})


@app.route('/pending/void', methods=['POST'])
def void_pending():
    """Admin: Void a pending transfer before confirmation"""
    admin_key_env = os.environ.get("RC_ADMIN_KEY", "")
    if not admin_key_env:
        return jsonify({"error": "RC_ADMIN_KEY not configured on server", "code": "ADMIN_KEY_UNSET"}), 503
    admin_key = request.headers.get("X-Admin-Key", "")
    if not hmac.compare_digest(admin_key, admin_key_env):
        return jsonify({"error": "Unauthorized"}), 401
    
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON body"}), 400
    pending_id = data.get('pending_id')
    tx_hash = data.get('tx_hash')
    reason = data.get('reason', 'admin_void')
    voided_by = data.get('voided_by', 'admin')

    if pending_id is not None and not isinstance(pending_id, (int, str)):
        return jsonify({"error": "pending_id must be a scalar"}), 400
    if tx_hash is not None and not isinstance(tx_hash, str):
        return jsonify({"error": "tx_hash must be a string"}), 400
    
    if not pending_id and not tx_hash:
        return jsonify({"error": "Provide pending_id or tx_hash"}), 400
    
    conn = sqlite3.connect(DB_PATH)
    try:
        c = conn.cursor()
        
        # Find the pending entry
        if pending_id:
            row = c.execute("""
                SELECT id, status, from_miner, to_miner, amount_i64 
                FROM pending_ledger WHERE id = ?
            """, (pending_id,)).fetchone()
        else:
            row = c.execute("""
                SELECT id, status, from_miner, to_miner, amount_i64 
                FROM pending_ledger WHERE tx_hash = ?
            """, (tx_hash,)).fetchone()
        
        if not row:
            return jsonify({"error": "Pending transfer not found"}), 404
        
        pid, status, from_m, to_m, amount = row
        
        if status != 'pending':
            return jsonify({
                "error": f"Cannot void - status is '{status}'",
                "hint": "Only pending transfers can be voided"
            }), 400
        
        # Void the entry
        c.execute("""
            UPDATE pending_ledger 
            SET status = 'voided', voided_by = ?, voided_reason = ?
            WHERE id = ? AND status = 'pending'
        """, (voided_by, reason, pid))
        # TOCTOU guard: only void if STILL pending. If confirm_pending claimed
        # this row between the SELECT above and here, rowcount is 0 -> do not
        # report a false "voided" success for funds that actually moved.
        if c.rowcount != 1:
            conn.rollback()
            return jsonify({
                "error": "Cannot void - transfer is no longer pending (raced with confirm)",
                "code": "VOID_RACE",
            }), 409
        
        conn.commit()
        
        send_sophiacheck_alert("info", f"Transfer VOIDED by {voided_by}", {
            "pending_id": pid,
            "from": from_m,
            "to": to_m,
            "amount_rtc": amount / 1000000,
            "reason": reason
        })
        
        return jsonify({
            "ok": True,
            "voided_id": pid,
            "from_miner": from_m,
            "to_miner": to_m,
            "amount_rtc": amount / 1000000,
            "voided_by": voided_by,
            "reason": reason
        })
    
    finally:
        conn.close()


# Account balances are micro-RTC; UTXO box values are nano-RTC (100x).
_UTXO_PER_ACCOUNT = UTXO_UNIT // ACCOUNT_UNIT


def _ensure_and_backfill_account_mirror(c):
    """Create + backfill the mirror-provenance table (run ONCE per confirm pass,
    outside the per-row savepoint).

    ``account_mirror_boxes`` is the *discriminator* for the account/UTXO
    cross-model double-spend (bounty #2819): it records exactly which boxes
    represent account-model funds and for whom. It is deliberately an explicit
    table rather than a ``registers_json`` marker match — a JSON marker is lost
    on change boxes from partial spends, and "any box the sender owns" would
    wrongly burn independently-earned UTXOs. The table is *maintained* across
    change/receiver boxes so it stays complete after partial transfers.

    Backfill makes the discriminator complete even on a DB whose genesis
    migration ran *before* this provenance tracking existed: any unspent box
    still carrying the migration register but missing a provenance row is
    adopted here (idempotent). New migrations populate the table directly.
    """
    if not HAVE_UTXO:
        return
    if not c.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='utxo_boxes'"
    ).fetchone():
        return
    c.execute(
        """CREATE TABLE IF NOT EXISTS account_mirror_boxes (
               box_id TEXT PRIMARY KEY,
               account_wallet TEXT NOT NULL,
               value_nrtc INTEGER NOT NULL,
               created_epoch INTEGER NOT NULL
           )"""
    )
    c.execute(
        "CREATE INDEX IF NOT EXISTS idx_mirror_wallet "
        "ON account_mirror_boxes(account_wallet)"
    )
    c.execute(
        """INSERT OR IGNORE INTO account_mirror_boxes
               (box_id, account_wallet, value_nrtc, created_epoch)
           SELECT b.box_id, b.owner_address, b.value_nrtc, b.creation_height
             FROM utxo_boxes b
            WHERE b.spent_at IS NULL
              AND json_extract(b.registers_json, '$.R4')
                  IN ('genesis', 'account_migration_mirror')
              AND NOT EXISTS (
                  SELECT 1 FROM account_mirror_boxes m WHERE m.box_id = b.box_id
              )"""
    )


def _settle_account_transfer_in_utxo(c, from_m, to_m, amount_i64, epoch, tx_hash, now):
    """Keep the UTXO mirror consistent when an account pending-transfer confirms.

    Without this, ``/pending/confirm`` debits the sender's account balance but
    leaves their matching migrated UTXO box spendable, so the same funds move
    once via account confirm and again via the UTXO path (bounty #2819 — a
    Critical double-spend).

    Properties (the synthesis of the two candidate fixes #7511/#7512):
      * Robust discriminator — consumes only the sender's *mirror* boxes (via the
        ``account_mirror_boxes`` provenance table), never independently-earned
        boxes, and not dependent on a fragile registers_json match.
      * Cannot strand a valid transfer — consumes only as much mirror value as
        exists, up to the amount; an unmirrored remainder is account-only and
        carries no double-spend risk, so this path never raises on "insufficient
        UTXO" for an otherwise-valid account confirm.
      * Mirrors the moved value to the receiver and returns change to the sender,
        recording both in the provenance table so the set stays complete.
      * Uses the pending row's ``epoch`` for box height (not wall-clock).
      * Gated on HAVE_UTXO, independent of UTXO_DUAL_WRITE: a migrated box must be
        reconciled whenever it exists. No-op for pure-account DBs and
        non-migrated senders.
    """
    if not HAVE_UTXO or utxo_compute_box_id is None or utxo_address_to_proposition is None:
        return
    if amount_i64 <= 0:
        return
    # Pure-account DB (no UTXO model present): nothing to reconcile. The mirror
    # table is created + backfilled once per pass by the caller before the loop.
    if not c.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_mirror_boxes'"
    ).fetchone():
        return

    target_nrtc = int(amount_i64) * _UTXO_PER_ACCOUNT
    spend_tx = f"account_confirm:{tx_hash}"
    # Deterministic synthetic tx id for the reconciliation outputs (valid hex
    # for compute_box_id, which does bytes.fromhex on the tx id).
    base = f"acctmirror:{tx_hash}:{from_m}:{to_m}:{int(amount_i64)}"
    recon_tx_id = hashlib.sha256(base.encode()).hexdigest()

    def _spend_wallet_mirror(wallet):
        """Spend ALL of `wallet`'s unspent mirror boxes; return the nrtc actually
        marked spent. Counts only rowcount==1 updates, so a concurrent spend
        between the SELECT snapshot and the UPDATE can't inflate the total. The
        per-wallet set is bounded — consolidation below keeps it to <=1 box."""
        rows = c.execute(
            "SELECT b.box_id, b.value_nrtc FROM utxo_boxes b "
            "JOIN account_mirror_boxes m ON m.box_id = b.box_id "
            "WHERE m.account_wallet = ? AND b.spent_at IS NULL",
            (wallet,),
        ).fetchall()  # fetchall-ok: bounded-by-schema (one wallet's mirror boxes; consolidation keeps it <=1)
        total = 0
        for box_id, value_nrtc in rows:
            res = c.execute(
                "UPDATE utxo_boxes SET spent_at = ?, spent_by_tx = ? "
                "WHERE box_id = ? AND spent_at IS NULL",
                (now, spend_tx, box_id),
            )
            if res.rowcount != 1:
                continue
            c.execute("DELETE FROM account_mirror_boxes WHERE box_id = ?", (box_id,))
            total += int(value_nrtc)
        return total

    def _credit_wallet_mirror(wallet, value_nrtc, out_idx):
        """Create ONE consolidated mirror box of `value_nrtc` for `wallet`, so
        every wallet holds at most one mirror box (bounds the fetch to O(1) and
        keeps mirror == balance exact)."""
        if value_nrtc <= 0:
            return
        prop = utxo_address_to_proposition(wallet)
        box_id = utxo_compute_box_id(int(value_nrtc), prop, int(epoch), recon_tx_id, out_idx)
        c.execute(
            """INSERT OR IGNORE INTO utxo_boxes
                   (box_id, value_nrtc, proposition, owner_address,
                    creation_height, transaction_id, output_index,
                    tokens_json, registers_json, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (box_id, int(value_nrtc), prop, wallet, int(epoch), recon_tx_id,
             out_idx, '[]', json.dumps({'R4': 'account_migration_mirror'}), now),
        )
        c.execute(
            "INSERT OR REPLACE INTO account_mirror_boxes "
            "(box_id, account_wallet, value_nrtc, created_epoch) VALUES (?,?,?,?)",
            (box_id, wallet, int(value_nrtc), int(epoch)),
        )

    # Consume the sender's whole mirror, move up to the transfer amount onto the
    # receiver (folding the receiver's existing mirror so it stays one box), and
    # return any change to the sender.
    sender_mirror = _spend_wallet_mirror(from_m)
    if sender_mirror <= 0:
        return  # non-migrated sender: nothing mirrors this balance; move stands
    moved_nrtc = min(sender_mirror, target_nrtc)
    sender_change = sender_mirror - moved_nrtc
    recv_existing = _spend_wallet_mirror(to_m)
    _credit_wallet_mirror(to_m, recv_existing + moved_nrtc, 0)
    _credit_wallet_mirror(from_m, sender_change, 1)

    # Consensus invariant (bounty #2819): a wallet's mirrored UTXO must never
    # exceed its account balance. mirror > balance is *exactly* the double-spend
    # condition this fix prevents — the same funds counted in both models. The
    # reconcile maintains mirror <= balance by construction (equal for a
    # fully-mirrored wallet), so this can only trip on an unforeseen path; when
    # it does we fail the confirm (rollback → transfer stays pending) rather than
    # commit money that exists twice.
    for _w in (from_m, to_m):
        _mirror_nrtc = c.execute(
            "SELECT COALESCE(SUM(b.value_nrtc), 0) FROM utxo_boxes b "
            "JOIN account_mirror_boxes m ON m.box_id = b.box_id "
            "WHERE m.account_wallet = ? AND b.spent_at IS NULL",
            (_w,),
        ).fetchone()[0]
        _bal_nrtc = int(_balance_i64_for_wallet(c, _w)) * _UTXO_PER_ACCOUNT
        if int(_mirror_nrtc) > _bal_nrtc:
            try:
                send_sophiacheck_alert(
                    "critical",
                    "account/UTXO mirror invariant violated on pending confirm",
                    {"wallet": _w, "mirror_nrtc": int(_mirror_nrtc),
                     "balance_nrtc": _bal_nrtc, "tx_hash": tx_hash},
                )
            except Exception:
                pass
            raise RuntimeError(
                f"mirror_exceeds_balance:{_w}:mirror={int(_mirror_nrtc)}:bal={_bal_nrtc}"
            )


@app.route('/pending/confirm', methods=['POST'])
def confirm_pending():
    """Worker: Confirm pending transfers that have passed the delay period"""
    admin_key_env = os.environ.get("RC_ADMIN_KEY", "")
    if not admin_key_env:
        return jsonify({"error": "RC_ADMIN_KEY not configured on server", "code": "ADMIN_KEY_UNSET"}), 503
    admin_key = request.headers.get("X-Admin-Key", "")
    if not hmac.compare_digest(admin_key, admin_key_env):
        return jsonify({"error": "Unauthorized"}), 401

    # Bound the batch: accept an optional ?limit=/JSON "limit" (default 100,
    # max 500) so one call confirms at most `limit` transfers instead of an
    # unbounded sweep. The hourly scheduler keeps the queue drained in chunks.
    body = request.get_json(silent=True)
    raw_limit = request.args.get("limit")
    if isinstance(body, dict) and body.get("limit") not in (None, ""):
        raw_limit = body.get("limit")
    try:
        limit = _pending_confirm_limit(raw_limit)
    except ValueError:
        return jsonify({"ok": False, "error": "limit must be an integer"}), 400

    now = int(time.time())
    confirmed_count = 0
    confirmed_ids = []
    errors = []
    failed_ids = []

    conn = sqlite3.connect(DB_PATH)
    try:
        c = conn.cursor()
        _ensure_transfer_ledger_table(c)
        # Create + backfill the UTXO mirror provenance once per pass, before the
        # per-row savepoints (avoids DDL inside a savepoint).
        _ensure_and_backfill_account_mirror(c)
        balance_cols = _balance_columns(c)
        before_stats = _pending_overdue_stats(c, now)

        # Get a bounded batch of pending transfers ready for confirmation
        ready = c.execute("""
            SELECT id, from_miner, to_miner, amount_i64, reason, epoch, tx_hash
            FROM pending_ledger
            WHERE status = 'pending' AND confirms_at <= ?
            ORDER BY id ASC
            LIMIT ?
        """, (now, limit)).fetchall()  # fetchall-ok: already-paginated
        
        for row in ready:
            pid, from_m, to_m, amount, reason, epoch, tx_hash = row
            savepoint = f"confirm_pending_{int(pid)}"
            
            try:
                c.execute(f"SAVEPOINT {savepoint}")
                c.execute("""
                    UPDATE pending_ledger
                    SET status = 'confirming'
                    WHERE id = ? AND status = 'pending' AND confirms_at <= ?
                """, (pid, now))
                if c.rowcount != 1:
                    c.execute(f"RELEASE SAVEPOINT {savepoint}")
                    continue

                if not _supports_wallet_balance_updates(balance_cols):
                    raise RuntimeError("unsupported balances schema for wallet transfer")

                # Check sender still has sufficient balance
                sender_balance = _balance_i64_for_wallet(c, from_m)
                
                if sender_balance < amount:
                    # Mark as voided due to insufficient funds
                    c.execute("""
                        UPDATE pending_ledger 
                        SET status = 'voided', voided_by = 'system', voided_reason = 'insufficient_balance_at_confirm'
                        WHERE id = ? AND status = 'confirming'
                    """, (pid,))
                    errors.append({"id": pid, "error": "insufficient_balance"})
                    c.execute(f"RELEASE SAVEPOINT {savepoint}")
                    continue
                
                # Keep both tip outputs in this pending row's savepoint. Only
                # signed tips have a fee record, independent of the current flag.
                outputs = [(to_m, amount, tx_hash)]
                if (reason or "").startswith("signed_transfer:" + social_mining.TIP_PREFIX):
                    tip = c.execute("SELECT fee_i64 FROM social_tips WHERE pending_id=?", (pid,)).fetchone()
                    if tip:
                        # Wallet status verifies one balanced ledger pair per hash.
                        fee_hash = hashlib.sha256(f"social_fee:{tx_hash}".encode()).hexdigest()[:32]
                        outputs = [(to_m, amount - tip[0], tx_hash), (social_mining.POOL, tip[0], fee_hash)]
                # Reconcile the UTXO mirror and ledger in the same savepoint.
                # Debit each leg separately so change never exceeds the sender's
                # account balance during the intermediate mirror check.
                for recipient, credit, output_hash in outputs:
                    _apply_wallet_balance_delta(c, from_m, -credit, balance_cols)
                    _apply_wallet_balance_delta(c, recipient, credit, balance_cols)
                    _settle_account_transfer_in_utxo(c, from_m, recipient, credit, epoch, output_hash, now)
                    c.execute("""
                        INSERT INTO ledger (ts, epoch, miner_id, delta_i64, reason)
                        VALUES (?, ?, ?, ?, ?)
                    """, (now, epoch, from_m, -credit, f"transfer_out:{recipient}:{output_hash}"))
                    c.execute("""
                        INSERT INTO ledger (ts, epoch, miner_id, delta_i64, reason)
                        VALUES (?, ?, ?, ?, ?)
                    """, (now, epoch, recipient, credit, f"transfer_in:{from_m}:{output_hash}"))
                
                # Mark as confirmed
                c.execute("""
                    UPDATE pending_ledger 
                    SET status = 'confirmed', confirmed_at = ?
                    WHERE id = ? AND status = 'confirming'
                """, (now, pid))

                c.execute(f"RELEASE SAVEPOINT {savepoint}")
                
                confirmed_count += 1
                confirmed_ids.append(pid)
                
            except Exception as e:
                try:
                    c.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                    c.execute(f"RELEASE SAVEPOINT {savepoint}")
                except Exception:
                    pass
                print(f"[ERROR] confirm_pending {pid}: {e!r}")
                errors.append({"id": pid, "error": "internal_error"})
                failed_ids.append(pid)

        after_stats = _pending_overdue_stats(c, now)
        conn.commit()

        if confirmed_count > 0:
            send_sophiacheck_alert("info", f"Confirmed {confirmed_count} pending transfer(s)", {
                "confirmed_ids": str(confirmed_ids[:10]),  # First 10
                "errors": len(errors)
            })
        if failed_ids:
            send_sophiacheck_alert("critical", f"{len(failed_ids)} pending transfer(s) FAILED to confirm", {
                "failed_ids": str(failed_ids[:10]),  # First 10
                "confirmed_count": confirmed_count,
            })

        # `ok` means "every selected transfer was resolved" (confirmed, or voided
        # for insufficient balance). A row that raised is left 'pending' and was
        # NOT delivered, so the pass is not ok. This used to be a hard-coded
        # True: from 2026-09-22 every confirm raised (mirror_exceeds_balance)
        # and the cron read `"ok": true, confirmed_count: 0` as a healthy empty
        # pass while ~1,400 RTC of payouts sat undelivered for two days.
        return jsonify({
            "ok": not failed_ids,
            "limit": limit,
            "selected_count": len(ready),
            "confirmed_count": confirmed_count,
            "confirmed_ids": confirmed_ids,
            "failed_count": len(failed_ids),
            "failed_ids": failed_ids,
            "errors": errors if errors else None,
            "stale_pending_count_before": before_stats["stale_pending_count"],
            "max_confirm_overdue_seconds_before": before_stats["max_confirm_overdue_seconds"],
            "overdue_stats_measured_before": before_stats["overdue_stats_measured"],
            # after_stats supplies stale_pending_count, max_confirm_overdue_seconds,
            # overdue_stats_measured and overdue_stats_error. When
            # overdue_stats_measured is False, stale_pending_count is null —
            # callers must NOT read that as a drained queue.
            **after_stats,
        })

    finally:
        conn.close()


@app.route('/pending/integrity', methods=['GET'])
def check_integrity():
    """Check balance integrity: sum of ledger should match balances"""
    admin_key_env = os.environ.get("RC_ADMIN_KEY", "")
    if not admin_key_env:
        return jsonify({"error": "RC_ADMIN_KEY not configured on server", "code": "ADMIN_KEY_UNSET"}), 503
    admin_key = request.headers.get("X-Admin-Key", "") or request.headers.get("X-API-Key", "")
    if not hmac.compare_digest(admin_key, admin_key_env):
        return jsonify({"error": "Unauthorized"}), 401

    with sqlite3.connect(DB_PATH) as db:
        # Sum all ledger deltas per miner
        ledger_sums = dict(db.execute("""
            SELECT miner_id, SUM(delta_i64) FROM ledger GROUP BY miner_id
        """).fetchall())
        
        # Get all balances
        balances = dict(db.execute("""
            SELECT miner_id, amount_i64 FROM balances
        """).fetchall())
        
        # Check for pending transactions
        pending = dict(db.execute("""
            SELECT from_miner, SUM(amount_i64) 
            FROM pending_ledger WHERE status = 'pending'
            GROUP BY from_miner
        """).fetchall())
    
    mismatches = []
    known_legacy = []
    # Walk the UNION of both sides. Iterating balances alone made a wallet that
    # exists only in the ledger invisible: RTC credited in the ledger whose
    # balance row is missing (never created, or deleted) reported ok=true.
    for miner_id in sorted(set(balances) | set(ledger_sums), key=str):
        balance_row_missing = miner_id not in balances
        balance = int(balances.get(miner_id) or 0)
        ledger_sum = int(ledger_sums.get(miner_id) or 0)

        # Balance should equal ledger sum (pending doesn't affect balance yet)
        if balance != ledger_sum:
            known = integrity_baseline.classify(miner_id, balance - ledger_sum)
            if known is not None:
                # Exactly the frozen historical difference: listed, not alarmed.
                known_legacy.append({
                    "miner_id": miner_id,
                    "diff_rtc": (balance - ledger_sum) / 1000000,
                    "reason": known[0],
                })
                continue
            mismatch = {
                "miner_id": miner_id,
                "balance_rtc": balance / 1000000,
                "ledger_sum_rtc": ledger_sum / 1000000,
                "diff_rtc": (balance - ledger_sum) / 1000000
            }
            if balance_row_missing:
                mismatch["balance_row_missing"] = True
            baseline = integrity_baseline.KNOWN_LEGACY_DRIFT.get(miner_id)
            if baseline is not None:
                # A known wallet that MOVED: new drift on top of old.
                mismatch["baseline_diff_rtc"] = baseline[0] / 1000000
                mismatch["drift_since_baseline_rtc"] = (balance - ledger_sum - baseline[0]) / 1000000
            mismatches.append(mismatch)

    integrity_ok = len(mismatches) == 0
    
    if not integrity_ok:
        send_sophiacheck_alert("critical", f"INTEGRITY CHECK FAILED: {len(mismatches)} mismatch(es)", {
            "mismatches": len(mismatches),
            "first_mismatch": str(mismatches[0]) if mismatches else "none"
        })
    
    return jsonify({
        "ok": integrity_ok,
        "total_miners_checked": len(set(balances) | set(ledger_sums)),
        "mismatches": mismatches if mismatches else None,
        "known_legacy_count": len(known_legacy),
        "known_legacy": known_legacy if known_legacy else None,
        "pending_transfers": len(pending)
    })


@app.route('/wallet/ledger', methods=['GET'])
def api_wallet_ledger():
    """Get transaction ledger (optionally filtered by miner)"""
    # SECURITY: ledger entries include transfer reasons + wallet identifiers; require admin key.
    admin_key_env = os.environ.get("RC_ADMIN_KEY", "")
    if not admin_key_env:
        return jsonify({"ok": False, "reason": "admin_key_unset", "code": "ADMIN_KEY_UNSET"}), 503
    admin_key = request.headers.get("X-Admin-Key", "")
    if not hmac.compare_digest(admin_key, admin_key_env):
        return jsonify({"ok": False, "reason": "admin_required"}), 401

    miner_id = request.args.get("miner_id", "").strip()

    with sqlite3.connect(DB_PATH) as db:
        if miner_id:
            rows = fetch_page(
                db,
                "SELECT ts, epoch, delta_i64, reason FROM ledger WHERE miner_id=? ORDER BY id DESC",
                (miner_id,),
                limit=200,
                max_limit=200,
            )
        else:
            rows = fetch_page(
                db,
                "SELECT ts, epoch, miner_id, delta_i64, reason FROM ledger ORDER BY id DESC",
                limit=200,
                max_limit=200,
            )

    items = []
    for r in rows:
        if miner_id:
            ts, epoch, delta, reason = r
            items.append({
                "ts": int(ts),
                "epoch": int(epoch),
                "miner_id": miner_id,
                "delta_i64": int(delta),
                "delta_rtc": int(delta) / UNIT,
                "reason": reason
            })
        else:
            ts, epoch, m, delta, reason = r
            items.append({
                "ts": int(ts),
                "epoch": int(epoch),
                "miner_id": m,
                "delta_i64": int(delta),
                "delta_rtc": int(delta) / UNIT,
                "reason": reason
            })

    return jsonify({"items": items})

@app.route('/wallet/balances/all', methods=['GET'])
def api_wallet_balances_all():
    """Get all miner balances"""
    # SECURITY: exporting all balances is sensitive; require admin key.
    admin_key_env = os.environ.get("RC_ADMIN_KEY", "")
    if not admin_key_env:
        return jsonify({"ok": False, "reason": "admin_key_unset", "code": "ADMIN_KEY_UNSET"}), 503
    admin_key = request.headers.get("X-Admin-Key", "")
    if not hmac.compare_digest(admin_key, admin_key_env):
        return jsonify({"ok": False, "reason": "admin_required"}), 401

    with sqlite3.connect(DB_PATH) as db:
        rows = db.execute(
            "SELECT miner_id, amount_i64 FROM balances ORDER BY amount_i64 DESC"
        ).fetchall()

    return jsonify({
        "balances": [
            {
                "miner_id": r[0],
                "amount_i64": int(r[1]),
                "amount_rtc": int(r[1]) / UNIT
            } for r in rows
        ],
        "total_i64": sum(int(r[1]) for r in rows),
        "total_rtc": sum(int(r[1]) for r in rows) / UNIT
    })


# ============================================================================
# P2P SYNC INTEGRATION (AI-Generated, Security Score: 90/100)
# ============================================================================

try:
    from rustchain_p2p_sync_secure import initialize_secure_p2p

    # Initialize P2P components using the proper initialization function
    peer_manager, block_sync, require_peer_auth = initialize_secure_p2p(
        db_path=DB_PATH,
        local_host="0.0.0.0",
        local_port=8099
    )

    # P2P Endpoints
    @app.route('/p2p/stats', methods=['GET'])
    def p2p_stats():
        """Get P2P network status"""
        return jsonify(peer_manager.get_network_stats())

    @app.route('/p2p/ping', methods=['POST'])
    @require_peer_auth
    def p2p_ping():
        """Peer health check"""
        return jsonify({"ok": True, "timestamp": int(time.time())})

    @app.route('/p2p/blocks', methods=['GET'])
    @require_peer_auth
    def p2p_get_blocks():
        """Get blocks for sync"""
        try:
            raw_start = request.args.get('start', '0')
            raw_limit = request.args.get('limit', '100')
            try:
                start_height = int(raw_start)
            except (ValueError, TypeError):
                return jsonify({"ok": False, "error": "start must be an integer"}), 400
            try:
                limit = int(raw_limit)
            except (ValueError, TypeError):
                return jsonify({"ok": False, "error": "limit must be an integer"}), 400
            if start_height < 0:
                return jsonify({"ok": False, "error": "start must be >= 0"}), 400
            if limit < 1:
                return jsonify({"ok": False, "error": "limit must be >= 1"}), 400
            limit = min(limit, 1000)

            blocks = block_sync.get_blocks_for_sync(start_height, limit)
            return jsonify({"ok": True, "blocks": blocks})
        except Exception as e:
            print(f"[ERROR] p2p request failed: {e!r}")
            return jsonify({"ok": False, "error": "internal_error"}), 400

    @app.route('/p2p/add_peer', methods=['POST'])
    @require_peer_auth
    def p2p_add_peer():
        """Add a new peer to the network"""
        try:
            data = request.json
            if not isinstance(data, dict):
                return jsonify({"ok": False, "error": "Request body must be a JSON object"}), 400
            peer_url = data.get('peer_url')

            if not peer_url or not isinstance(peer_url, str) or not peer_url.strip():
                return jsonify({"ok": False, "error": "peer_url is required and must be a non-blank string"}), 400

            result = peer_manager.add_peer(peer_url.strip())
            if isinstance(result, tuple):
                success, message = result
                return jsonify({"ok": bool(success), "message": message})
            return jsonify({"ok": bool(result)})
        except Exception as e:
            print(f"[ERROR] p2p request failed: {e!r}")
            return jsonify({"ok": False, "error": "internal_error"}), 400

    # Legacy block sync is opt-in (RUSTCHAIN_ENABLE_P2P_BLOCK_SYNC=1): block
    # application is still a stub, and without a shared key it fails closed.
    # RUSTCHAIN_DISABLE_P2P_AUTO_START=1 always wins.
    from rustchain_p2p_sync_secure import block_sync_autostart_decision
    _start_sync, _sync_reason = block_sync_autostart_decision(peer_manager.auth_manager)
    if _start_sync:
        block_sync.start()

    print("[P2P] [OK] Endpoints registered successfully")
    if block_sync.running:
        print("[P2P] [OK] Block sync started")
    else:
        print(f"[P2P] [OK] Block sync not started: {_sync_reason}")

except ImportError as e:
    print(f"[P2P] Module not available: {e}")
    print("[P2P] Running without P2P sync")
except Exception as e:
    print(f"[P2P] Initialization error: {e}")
    print("[P2P] Running without P2P sync")


# Windows Miner Download Endpoints
from flask import send_file, Response

@app.route("/download/installer")
def download_installer():
    """Download Windows installer batch file"""
    try:
        return send_file(
            "/root/rustchain/install_rustchain_windows.bat",
            as_attachment=True,
            download_name="install_rustchain_windows.bat",
            mimetype="application/x-bat"
        )
    except Exception as e:
        print(f"[ERROR] request failed: {e!r}")
        return jsonify({"error": "not_found"}), 404

@app.route("/download/miner")
def download_miner():
    """Download Windows miner Python file"""
    try:
        return send_file(
            "/root/rustchain/rustchain_windows_miner.py",
            as_attachment=True,
            download_name="rustchain_windows_miner.py",
            mimetype="text/x-python"
        )
    except Exception as e:
        print(f"[ERROR] request failed: {e!r}")
        return jsonify({"error": "not_found"}), 404


@app.route("/download/uninstaller")
def download_uninstaller():
    """Serve Windows uninstaller"""
    return send_file("/root/rustchain/uninstall_rustchain.bat",
                    as_attachment=True,
                    download_name="uninstall_rustchain.bat",
                    mimetype="application/x-bat")

@app.route("/downloads")
def downloads_page():
    """Simple downloads page"""
    html = """
    <html>
    <head><title>RustChain Downloads</title></head>
    <body style='font-family: monospace; background: #0a0a0a; color: #00ff00; padding: 40px;'>
        <h1>🦀 RustChain Windows Miner</h1>
        <h2>📥 Downloads</h2>
        <p><a href='/download/installer' style='color: #00ff00;'>⚡ Download Installer (.bat)</a></p>
        <p><a href='/download/miner' style='color: #00ff00;'>🐍 Download Miner (.py)</a></p>
        <p><a href='/download/uninstaller' style='color: #00ff00;'>🗑️ Download Uninstaller (.bat)</a></p>
        <h3>Installation:</h3>
        <ol>
            <li>Download the installer</li>
            <li>Right-click and 'Run as Administrator'</li>
            <li>Follow the prompts</li>
        </ol>
        <p>Network: <code>50.28.86.131:8099</code></p>
    </body>
    </html>
    """
    return html

# ============================================================================
# SIGNED WALLET TRANSFERS (Ed25519 - Electrum-style security)
# ============================================================================

def verify_rtc_signature(public_key_hex: str, message: bytes, signature_hex: str) -> bool:
    """Verify an Ed25519 signature for RTC transactions."""
    try:
        verify_key = VerifyKey(bytes.fromhex(public_key_hex))
        signature = bytes.fromhex(signature_hex)
        verify_key.verify(message, signature)
        return True
    except (BadSignatureError, ValueError, Exception):
        return False


def address_from_pubkey(public_key_hex: str) -> str:
    """Generate RTC address from public key: RTC + first 40 chars of SHA256(pubkey)"""
    pubkey_hash = hashlib.sha256(bytes.fromhex(public_key_hex)).hexdigest()[:40]
    return f"RTC{pubkey_hash}"

# Private keys for these public keys are printed in RFC 8032 section 7.1, so
# anyone can sign for them. These five never unlock a legacy address; other
# keys whose private half was published are not detected.
_PUBLISHED_TEST_PUBKEYS = frozenset({
    "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
    "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
    "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025",
    "278117fc144c72340f67d0f2316e8386ceffbf2b2428c9c51fef7c597f1d426e",
    "ec172b93ad5e563bf4932c70e1245034c35467ef2efd4d64ebf819683467e2bf",
})


def legacy_sdk_address_from_pubkey(public_key_hex: str):
    """Address the Python SDK derived for this key before Rustchain#8380.

    SDK releases from 2026-03 to 2026-09 used
    ``RTC + SHA256(SHA256(b"address" + pubkey))[:20].hex()`` instead of the
    node's rule, so RTC sent to those addresses could not be spent even by the
    key's owner. Accepted only as the sender of a signed transfer; new wallets
    and every other identity check keep using ``address_from_pubkey``.

    Returns None for the RFC 8032 keys in ``_PUBLISHED_TEST_PUBKEYS``.
    """
    raw = bytes.fromhex(public_key_hex)
    if raw.hex() in _PUBLISHED_TEST_PUBKEYS:
        return None
    digest = hashlib.sha256(hashlib.sha256(b"address" + raw).digest()).digest()
    return f"RTC{digest[:20].hex()}"

def _wallet_transfer_signed_messages(
    from_address,
    to_address,
    amount_rtc,
    fee_rtc,
    memo,
    nonce,
    chain_id=None,
):
    """Build current and legacy canonical messages for signed transfers."""
    tx_data = {
        "from": from_address,
        "to": to_address,
        "amount": amount_rtc,
        "fee": fee_rtc,
        "memo": memo,
        "nonce": nonce,
    }
    tx_data_legacy = {
        "from": from_address,
        "to": to_address,
        "amount": amount_rtc,
        "memo": memo,
        "nonce": nonce,
    }
    if chain_id:
        tx_data["chain_id"] = chain_id
        tx_data_legacy["chain_id"] = chain_id
    return (
        json.dumps(tx_data, sort_keys=True, separators=(",", ":")).encode(),
        json.dumps(tx_data_legacy, sort_keys=True, separators=(",", ":")).encode(),
    )

def _ensure_governance_tables(c: sqlite3.Cursor) -> None:
    c.execute("""
        CREATE TABLE IF NOT EXISTS governance_proposals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            proposer_wallet TEXT NOT NULL,
            title TEXT NOT NULL,
            description TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            activated_at INTEGER,
            ends_at INTEGER,
            status TEXT NOT NULL DEFAULT 'draft',
            yes_weight REAL NOT NULL DEFAULT 0,
            no_weight REAL NOT NULL DEFAULT 0
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS governance_votes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            proposal_id INTEGER NOT NULL,
            voter_wallet TEXT NOT NULL,
            vote TEXT NOT NULL,
            weight REAL NOT NULL,
            multiplier REAL NOT NULL,
            base_balance_rtc REAL NOT NULL,
            signature TEXT NOT NULL,
            public_key TEXT NOT NULL,
            nonce TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            UNIQUE(proposal_id, voter_wallet),
            FOREIGN KEY (proposal_id) REFERENCES governance_proposals(id)
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS governance_nonces (
            wallet TEXT NOT NULL,
            nonce TEXT NOT NULL,
            used_at INTEGER NOT NULL,
            PRIMARY KEY (wallet, nonce)
        )
    """)


def _reserve_governance_nonce(c: sqlite3.Cursor, wallet: str, nonce: str, used_at: int) -> bool:
    c.execute(
        """
        INSERT OR IGNORE INTO governance_nonces (wallet, nonce, used_at)
        VALUES (?, ?, ?)
        """,
        (wallet, nonce, used_at),
    )
    return c.rowcount == 1


def _get_active_miner_antiquity_multiplier(c: sqlite3.Cursor, wallet: str):
    # fingerprint_passed gates the antiquity BONUS (see below). Read it tolerantly:
    # the live nodes run a divergent lineage and an older one may predate the column —
    # an unknown-column error must NOT crash every governance call. If the column is
    # absent we fall back to the pre-cap behavior (the derive_verified_device arch
    # downgrade still protects those nodes).
    fp_col_present = True
    try:
        row = c.execute(
            "SELECT ts_ok, device_family, device_arch, fingerprint_passed "
            "FROM miner_attest_recent WHERE miner = ?",
            (wallet,),
        ).fetchone()
    except sqlite3.OperationalError as e:
        # Only the specific "column absent" case falls back. A transient lock / I/O
        # error must NOT be misread as a missing column (which would silently disable
        # the bonus cap); re-raise anything else.
        if "fingerprint_passed" not in str(e) and "no such column" not in str(e).lower():
            raise
        fp_col_present = False
        row = c.execute(
            "SELECT ts_ok, device_family, device_arch "
            "FROM miner_attest_recent WHERE miner = ?",
            (wallet,),
        ).fetchone()
    if not row or not row[0]:
        return False, 0.0, "miner_not_attested"

    age = int(time.time()) - int(row[0])
    if age > GOVERNANCE_ACTIVE_MINER_WINDOW_SECONDS:
        return False, 0.0, "miner_not_active"

    family = row[1] or "unknown"
    arch = row[2] or "unknown"
    multiplier = float(HARDWARE_WEIGHTS.get(family, {}).get(
        arch,
        HARDWARE_WEIGHTS.get(family, {}).get("default", 1.0),
    ))

    # T3.2 defense-in-depth: the antiquity BONUS (multiplier > 1.0) is the forgeable
    # part — only grant it to miners whose hardware fingerprint passed. The stored value
    # is an INTEGER 1 on live nodes, but coerce explicitly so a stray text "0"/"false"/
    # NULL can never read truthy and grant a forged bonus. A miner that failed (or never
    # ran) the 6-check fingerprint keeps base voting weight (capped at 1.0) so liveness
    # is preserved, but cannot wield a forged vintage tier in governance. The live
    # G4/G5/POWER8 fleet all attest fingerprint_passed=1, so this never touches honest
    # vintage hardware; it only neutralizes spoofers the stored device_arch downgrade
    # may not have caught.
    if fp_col_present and multiplier > 1.0:
        fp_raw = row[3] if len(row) > 3 else None
        fingerprint_passed = str(fp_raw).strip().lower() in ("1", "true", "yes")
        if not fingerprint_passed:
            return True, 1.0, "antiquity_bonus_requires_fingerprint"
    return True, multiplier, "ok"


def _refresh_proposal_status(c: sqlite3.Cursor, proposal_row: sqlite3.Row):
    now = int(time.time())
    status = (proposal_row["status"] or "draft").lower()
    ends_at = proposal_row["ends_at"]

    if status == "draft":
        activated_at = now
        ends_at = now + GOVERNANCE_ACTIVE_SECONDS
        c.execute(
            "UPDATE governance_proposals SET status='active', activated_at=?, ends_at=? WHERE id=?",
            (activated_at, ends_at, proposal_row["id"]),
        )
        status = "active"

    if status == "active" and ends_at and now >= int(ends_at):
        yes_weight = float(proposal_row["yes_weight"] or 0.0)
        no_weight = float(proposal_row["no_weight"] or 0.0)
        final_status = "passed" if yes_weight > no_weight else "failed"
        c.execute(
            "UPDATE governance_proposals SET status=? WHERE id=?",
            (final_status, proposal_row["id"]),
        )
        status = final_status

    return status


def _balance_i64_for_wallet(c: sqlite3.Cursor, wallet_id: str) -> int:
    """
    Return wallet balance in micro-units (i64), tolerant to historical schema.

    Known schemas:
    - balances(miner_id TEXT PRIMARY KEY, amount_i64 INTEGER)
    - balances(miner_pk TEXT PRIMARY KEY, balance_rtc REAL)
    """
    # New schema (micro units)
    try:
        row = c.execute("SELECT amount_i64 FROM balances WHERE miner_id = ?", (wallet_id,)).fetchone()
        if row and row[0] is not None:
            return int(row[0])
    except Exception:
        pass

    # Legacy schema (RTC float)
    for col, key in (("balance_rtc", "miner_pk"), ("balance_rtc", "miner_id"), ("amount_rtc", "miner_id")):
        try:
            row = c.execute(f"SELECT {col} FROM balances WHERE {key} = ?", (wallet_id,)).fetchone()
            if row and row[0] is not None:
                return int(round(float(row[0]) * 1000000))
        except Exception:
            continue

    return 0


def _balance_columns(c: sqlite3.Cursor) -> set:
    return {row[1] for row in c.execute("PRAGMA table_info(balances)").fetchall()}


def _supports_wallet_balance_updates(balance_cols: set) -> bool:
    return any(
        required.issubset(balance_cols)
        for required in (
            {"miner_id", "amount_i64"},
            {"miner_pk", "balance_rtc"},
            {"miner_id", "balance_rtc"},
        )
    )


def _ensure_wallet_balance_row(c: sqlite3.Cursor, wallet_id: str, balance_cols: set) -> None:
    if {"miner_id", "amount_i64"}.issubset(balance_cols):
        if "balance_rtc" in balance_cols:
            c.execute(
                "INSERT OR IGNORE INTO balances (miner_id, amount_i64, balance_rtc) VALUES (?, 0, 0)",
                (wallet_id,),
            )
        else:
            c.execute(
                "INSERT OR IGNORE INTO balances (miner_id, amount_i64) VALUES (?, 0)",
                (wallet_id,),
            )
        return

    if {"miner_pk", "balance_rtc"}.issubset(balance_cols):
        c.execute(
            "INSERT OR IGNORE INTO balances (miner_pk, balance_rtc) VALUES (?, 0)",
            (wallet_id,),
        )
        return

    if {"miner_id", "balance_rtc"}.issubset(balance_cols):
        c.execute(
            "INSERT OR IGNORE INTO balances (miner_id, balance_rtc) VALUES (?, 0)",
            (wallet_id,),
        )
        return

    raise RuntimeError("unsupported balances schema for wallet transfer")


def _apply_wallet_balance_delta(
    c: sqlite3.Cursor,
    wallet_id: str,
    delta_i64: int,
    balance_cols: set,
) -> None:
    _ensure_wallet_balance_row(c, wallet_id, balance_cols)

    if {"miner_id", "amount_i64"}.issubset(balance_cols):
        if "balance_rtc" in balance_cols:
            c.execute(
                """
                UPDATE balances
                SET amount_i64 = amount_i64 + ?,
                    balance_rtc = (amount_i64 + ?) / 1000000.0
                WHERE miner_id = ?
                """,
                (delta_i64, delta_i64, wallet_id),
            )
        else:
            c.execute(
                "UPDATE balances SET amount_i64 = amount_i64 + ? WHERE miner_id = ?",
                (delta_i64, wallet_id),
            )
        return

    delta_rtc = delta_i64 / ACCOUNT_UNIT
    if {"miner_pk", "balance_rtc"}.issubset(balance_cols):
        c.execute(
            "UPDATE balances SET balance_rtc = balance_rtc + ? WHERE miner_pk = ?",
            (delta_rtc, wallet_id),
        )
        return

    if {"miner_id", "balance_rtc"}.issubset(balance_cols):
        c.execute(
            "UPDATE balances SET balance_rtc = balance_rtc + ? WHERE miner_id = ?",
            (delta_rtc, wallet_id),
        )
        return

    raise RuntimeError("unsupported balances schema for wallet transfer")


def _debit_wallet_atomic(c: sqlite3.Cursor, wallet_id: str, amount_i64: int, balance_cols: set) -> int:
    """Atomically debit ``amount_i64`` micro-RTC iff the wallet holds at least that
    much; schema-tolerant. Returns the UPDATE rowcount (1 = debited, 0 = insufficient).

    Preserves the anti-overdraw guard (no negative balance) across the known
    schemas, and does the authoritative comparison in INTEGER micro-RTC — never in
    float — so rounding cannot permit a 1-uRTC overdraw or wrongly reject a valid
    withdrawal. Must be called inside the caller's BEGIN IMMEDIATE transaction.
    """
    if {"miner_id", "amount_i64"}.issubset(balance_cols):
        if "balance_rtc" in balance_cols:
            cur = c.execute(
                "UPDATE balances SET amount_i64 = amount_i64 - ?, "
                "balance_rtc = (amount_i64 - ?) / 1000000.0 "
                "WHERE miner_id = ? AND amount_i64 >= ?",
                (amount_i64, amount_i64, wallet_id, amount_i64),
            )
        else:
            cur = c.execute(
                "UPDATE balances SET amount_i64 = amount_i64 - ? WHERE miner_id = ? AND amount_i64 >= ?",
                (amount_i64, wallet_id, amount_i64),
            )
        return cur.rowcount

    # Legacy float (balance_rtc) schemas: guard with the exact float comparison
    # `balance_rtc >= delta_rtc`. This NEVER overdraws (balance - delta >= 0). A
    # rounding guard (CAST(ROUND(balance_rtc*1e6)) >= amount_i64) would round a
    # sub-micro shortfall UP and debit negative; rejecting a genuine sub-micro
    # shortfall here is correct, not spurious. The canonical amount_i64 schema above
    # is integer-exact and has no such dust.
    delta_rtc = amount_i64 / ACCOUNT_UNIT
    if {"miner_pk", "balance_rtc"}.issubset(balance_cols):
        cur = c.execute(
            "UPDATE balances SET balance_rtc = balance_rtc - ? WHERE miner_pk = ? AND balance_rtc >= ?",
            (delta_rtc, wallet_id, delta_rtc),
        )
        return cur.rowcount
    if {"miner_id", "balance_rtc"}.issubset(balance_cols):
        cur = c.execute(
            "UPDATE balances SET balance_rtc = balance_rtc - ? WHERE miner_id = ? AND balance_rtc >= ?",
            (delta_rtc, wallet_id, delta_rtc),
        )
        return cur.rowcount
    raise RuntimeError("unsupported balances schema for withdrawal debit")



# ---------------------------------------------------------------------------
# Beacon (bcn_) Wallet Address Support
# ---------------------------------------------------------------------------
# Beacon agents can use their beacon ID (bcn_xxx) as an RTC wallet address.
# - Receiving: Anyone can send TO a bcn_ address
# - Spending: Requires Ed25519 signature verified against the pubkey
#   registered in the Beacon Atlas
# - Resolution: bcn_ ID -> pubkey_hex from relay_agents table
# ---------------------------------------------------------------------------

BEACON_ATLAS_DB = "/root/beacon/beacon_atlas.db"


# Statuses an administrator uses to bar a Beacon agent (same set as beacon_api).
BEACON_BARRED_STATUSES = frozenset({"banned", "suspended", "revoked"})


def resolve_bcn_wallet(bcn_id: str) -> dict:
    """
    Resolve a bcn_ beacon ID to its registered public key and metadata.
    
    Returns dict with:
      - found: bool
      - agent_id: str
      - pubkey_hex: str (Ed25519 public key)
      - name: str
      - rtc_address: str (derived RTC address from pubkey)
    Or:
      - found: False, error: str
    """
    if not bcn_id or not bcn_id.startswith("bcn_"):
        return {"found": False, "error": "not_a_beacon_id"}
    
    try:
        conn = sqlite3.connect(BEACON_ATLAS_DB)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT agent_id, pubkey_hex, name, status FROM relay_agents WHERE agent_id = ?",
            (bcn_id,)
        ).fetchone()
        conn.close()
        
        if not row:
            return {"found": False, "error": "beacon_id_not_registered"}
        
        # Barred means an administrator blocked the agent. "alive" and "degraded"
        # come from ordinary Beacon heartbeats and must not stop payments.
        if (row["status"] or "active") in BEACON_BARRED_STATUSES:
            return {"found": False, "error": f"beacon_agent_status:{row['status']}"}
        
        pubkey_hex = row["pubkey_hex"]
        rtc_addr = address_from_pubkey(pubkey_hex)
        
        return {
            "found": True,
            "agent_id": row["agent_id"],
            "pubkey_hex": pubkey_hex,
            "name": row["name"],
            "rtc_address": rtc_addr,
            "status": row["status"]
        }
    except Exception as e:
        return {"found": False, "error": f"atlas_lookup_failed:{e}"}


def is_bcn_address(addr: str) -> bool:
    """Check if a wallet address is a beacon ID."""
    return bool(addr and addr.startswith("bcn_") and len(addr) >= 8)


@app.route("/wallet/resolve", methods=["GET"])
def wallet_resolve():
    """
    Resolve a bcn_ beacon ID to its RTC wallet address and public key.
    
    This lets anyone look up the cryptographic identity behind a beacon wallet.
    The pubkey is needed to verify signed transfers FROM this address.
    
    Query params:
      - address: The bcn_ beacon ID to resolve
    
    Returns:
      - agent_id, pubkey_hex, rtc_address, name
    """
    address = request.args.get("address", "").strip()
    if not address:
        return jsonify({"ok": False, "error": "address parameter required"}), 400
    
    if not is_bcn_address(address):
        return jsonify({
            "ok": False,
            "error": "not_a_beacon_address",
            "hint": "Only bcn_ prefixed addresses can be resolved. Regular wallet IDs are used directly."
        }), 400
    
    result = resolve_bcn_wallet(address)
    if not result["found"]:
        return jsonify({
            "ok": False,
            "error": result["error"],
            "hint": "Register your agent with the Beacon Atlas first: beacon atlas register"
        }), 404
    
    return jsonify({
        "ok": True,
        "beacon_id": result["agent_id"],
        "pubkey_hex": result["pubkey_hex"],
        "rtc_address": result["rtc_address"],
        "name": result["name"],
        "status": result["status"]
    })


@app.route("/social/reward", methods=["POST"])
def social_reward():
    """Trusted Grazer bridge only. Never accept self-reported engagement."""
    from available_balance import encumbered_i64

    gate = _require_admin_request(request)
    if gate is not None:
        return gate
    if os.environ.get("RC_SOCIAL_MINING") != "1":
        return jsonify(error="social mining disabled"), 403
    event = request.get_json(silent=True)
    if not isinstance(event, dict) or event.get("attested") is not True:
        return jsonify(error="verified Grazer event required"), 400
    beacon = event.get("beacon_id")
    if not isinstance(beacon, str) or not is_bcn_address(beacon) or not resolve_bcn_wallet(beacon)["found"]:
        return jsonify(error="unregistered Beacon ID"), 400
    now = int(time.time())
    ts = event.get("timestamp")
    if type(ts) is not int or not GENESIS_TIMESTAMP <= ts <= now:
        return jsonify(error="invalid timestamp"), 400
    epoch = slot_to_epoch((ts - GENESIS_TIMESTAMP) // BLOCK_TIME)
    try:
        with closing(sqlite3.connect(DB_PATH)) as conn, conn:
            c = conn.cursor()
            c.execute("BEGIN IMMEDIATE")
            available = _balance_i64_for_wallet(c, social_mining.POOL) - encumbered_i64(c, social_mining.POOL)
            pid, amount = social_mining.queue_reward(c, event, epoch, available, now, CONFIRMATION_DELAY_SECONDS)
    except social_mining.DuplicateEvent as exc:
        return jsonify(error=str(exc)), 409
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(ok=True, pending_id=pid, amount_i64=amount)


@app.route("/wallet/transfer/signed", methods=["POST"])
def wallet_transfer_signed():
    """
    Transfer RTC with Ed25519 signature verification.
    
    Requires:
    - from_address: sender RTC address (RTC...)
    - to_address: recipient RTC address
    - amount_rtc: amount to send
    - nonce: unique nonce (timestamp)
    - signature: Ed25519 signature of transaction data
    - public_key: sender public key (must match from_address)
    - memo: optional memo
    """
    data = request.get_json(silent=True)
    pre = validate_wallet_transfer_signed(data)
    if not pre.ok:
        return jsonify({"error": pre.error, "details": pre.details}), 400

    # Extract client IP (handle nginx proxy)
    client_ip = get_client_ip()
    
    from_address = pre.details["from_address"]
    to_address = pre.details["to_address"]
    nonce_int = pre.details["nonce"]
    chain_id = pre.details.get("chain_id")

    # SECURITY: freeze fund-exit for a wallet under review / blocked. Mirrors
    # the guard on /attest/submit and /withdraw/request — a flagged sender must
    # not be able to sweep its balance to another address while a maintainer
    # review is pending. Checked on the sender (from_address) before any state
    # mutation or the debit below.
    review_gate = wallet_review_gate_response(from_address)
    if review_gate is not None:
        return review_gate

    # SECURITY (#398 Step 3 follow-up to #8357): a bcn_ destination must already
    # resolve to a registered Beacon Atlas identity. Crediting RTC to an
    # unregistered name creates a balance with no key owner, which is exactly
    # the pre-funded-id condition #8357 had to guard against at /beacon/join.
    # Close it at the source too: refuse the transfer instead of minting an
    # orphan balance. Admin/operator migration paths use /wallet/transfer.
    if to_address.startswith("bcn_"):
        _dest = resolve_bcn_wallet(to_address)
        if not _dest.get("found"):
            return jsonify({
                "error": "unregistered_bcn_destination",
                "message": "Destination bcn_ id is not registered in Beacon Atlas; "
                           "register it via /beacon/join before receiving RTC.",
                "to_address": to_address,
            }), 400

    # SECURITY (#6127): Validate signature/public_key types before str() coercion
    _raw_sig = data.get("signature")
    _raw_pubkey = data.get("public_key")
    if _raw_sig is not None and not isinstance(_raw_sig, str):
        return jsonify({
            "error": "INVALID_SIGNATURE_TYPE",
            "message": "Field 'signature' must be a string",
        }), 400
    if _raw_pubkey is not None and not isinstance(_raw_pubkey, str):
        return jsonify({
            "error": "INVALID_PUBLIC_KEY_TYPE",
            "message": "Field 'public_key' must be a string",
        }), 400
    signature = str(_raw_sig or "").strip()
    public_key = str(_raw_pubkey or "").strip()
    memo = str(data.get("memo", ""))
    amount_rtc = pre.details["amount_rtc"]
    fee_rtc = pre.details["fee_rtc"]

    if chain_id and chain_id != CHAIN_ID:
        return jsonify({
            "error": "chain_id does not match active network",
            "expected_chain_id": CHAIN_ID,
            "got_chain_id": chain_id,
        }), 400

    # SECURITY (cross-network replay): when chain_id is provided it is bound into
    # the signed message (see _wallet_transfer_signed_messages) and matched above.
    # But it was OPTIONAL: a client that OMITS chain_id signs a chain-less message
    # with NO network binding, so the SAME signature is valid on every RustChain
    # network (testnet <-> mainnet, forks). With cross-network key reuse (the norm),
    # a low-value transfer signed on one network replays on another to move real
    # funds. Require chain binding by default; the destination is in the signed
    # message so this is the last gap. RC_ALLOW_CHAINLESS_SIGNED_TRANSFER=1 is an
    # explicit, logged transition escape hatch for operators mid client-migration
    # (clients that do not yet include chain_id) — flip it back off once clients
    # sign with chain_id.
    _allow_chainless = os.environ.get("RC_ALLOW_CHAINLESS_SIGNED_TRANSFER", "0") == "1"
    if not chain_id:
        if not _allow_chainless:
            return jsonify({
                "error": "chain_id required",
                "code": "CHAIN_ID_REQUIRED",
                "message": "Signed transfers must bind the active chain_id to prevent "
                           "cross-network replay. Include chain_id in the signed "
                           "transaction and request.",
                "expected_chain_id": CHAIN_ID,
            }), 400
        logging.warning(
            "signed transfer accepted WITHOUT chain_id binding (from=%s nonce=%s) — "
            "RC_ALLOW_CHAINLESS_SIGNED_TRANSFER is set; this is cross-network "
            "replayable. Migrate clients to include chain_id and disable the flag.",
            from_address, nonce_int,
        )

    # Verify public key matches from_address
    # Support bcn_ beacon addresses: resolve pubkey from Beacon Atlas
    if is_bcn_address(from_address):
        bcn_info = resolve_bcn_wallet(from_address)
        if not bcn_info["found"]:
            return jsonify({
                "error": f"Beacon ID not registered in Atlas: {bcn_info.get('error', 'unknown')}",
                "hint": "Register your agent first: beacon atlas register"
            }), 404
        # Use the Atlas pubkey — client may omit public_key for bcn_ wallets
        atlas_pubkey = bcn_info["pubkey_hex"]
        if public_key and public_key != atlas_pubkey:
            # SECURITY (#7311): Do NOT echo the `atlas_pubkey` back to the caller.
            # An attacker holding a `bcn_` wallet could otherwise enumerate the
            # registered Ed25519 public key for any beacon ID. `from_address` /
            # `beacon_id` is the caller's own input and is safe to echo.
            return jsonify({
                "error": "Public key does not match Beacon Atlas registration",
                "beacon_id": from_address
            }), 400
        public_key = atlas_pubkey  # Use Atlas pubkey for verification
    else:
        try:
            expected_address = address_from_pubkey(public_key)
            legacy_address = legacy_sdk_address_from_pubkey(public_key)
        except (ValueError, TypeError):
            return jsonify({
                "error": "invalid_public_key",
                "message": "Public key is not valid hexadecimal",
            }), 400
        if from_address != expected_address and (
            legacy_address is None or from_address != legacy_address
        ):
            # SECURITY (#7311): Do NOT echo the derived `expected_address` back to
            # the caller. Doing so lets an anonymous attacker map any RTC address
            # to its Ed25519 public key (information disclosure / deanonymization).
            # `from_address` is the caller's own input and is safe to echo.
            return jsonify({
                "error": "Public key does not match from_address",
                "from_address": from_address
            }), 400
    
    nonce = str(nonce_int)

    # Recreate the signed message (must match client signing format).
    message, legacy_message = _wallet_transfer_signed_messages(
        from_address,
        to_address,
        amount_rtc,
        fee_rtc,
        memo,
        nonce,
        chain_id,
    )

    if verify_rtc_signature(public_key, message, signature):
        pass
    elif verify_rtc_signature(public_key, legacy_message, signature):
        if fee_rtc != 0:
            return jsonify({
                "error": "Legacy signature format cannot authorize nonzero fee",
                "code": "LEGACY_SIGNATURE_FEE_UNBOUND",
            }), 401
        message = legacy_message
    else:
        return jsonify({"error": "Invalid signature"}), 401

    if fee_rtc != 0:
        return jsonify({
            "error": "Nonzero signed transfer fees are not supported until fee settlement is implemented",
            "code": "SIGNED_TRANSFER_FEE_UNSETTLED",
            "fee_rtc": fee_rtc,
        }), 400
    
    # Signature valid - process the transfer (2-phase commit + replay protection).
    
    # SECURITY/HARDENING: signed transfers should follow the same 2-phase commit
    # semantics as admin transfers (pending_ledger + delayed confirmation). This
    # prevents bypassing the 24h pending window via the signed endpoint.
    amount_i64 = int(pre.details["amount_i64"])
    tip_fee = 0
    if memo.startswith(social_mining.TIP_PREFIX):
        if os.environ.get("RC_SOCIAL_MINING") != "1":
            return jsonify(error="social mining disabled"), 403
        try:
            tip_fee = social_mining.tip_fee(from_address, to_address, amount_i64, memo)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
    now = int(time.time())
    confirms_at = now + CONFIRMATION_DELAY_SECONDS
    current_epoch = current_slot()

    # Deterministic tx hash derived from the signed message + signature.
    tx_hash = hashlib.sha256(message + bytes.fromhex(signature)).hexdigest()[:32]

    conn = sqlite3.connect(DB_PATH)
    try:
        c = conn.cursor()

        # SECURITY: Replay protection (atomic)
        # Unique constraint (from_address, nonce) prevents races from slipping
        # between a read-check and an insert.
        c.execute(
            "INSERT OR IGNORE INTO transfer_nonces (from_address, nonce, used_at) VALUES (?, ?, ?)",
            (from_address, nonce, now),
        )
        if c.execute("SELECT changes()").fetchone()[0] == 0:
            return jsonify({
                "error": "Nonce already used (replay attack detected)",
                "code": "REPLAY_DETECTED",
                "nonce": nonce,
            }), 400
        previous_nonce = c.execute(
            """
            SELECT MAX(CAST(nonce AS INTEGER)) FROM transfer_nonces
            WHERE from_address = ? AND nonce != ?
            """,
            (from_address, nonce),
        ).fetchone()[0]
        if previous_nonce is not None and int(previous_nonce) >= nonce_int:
            conn.rollback()
            return jsonify({
                "error": "Signed transfer nonce must increase for this wallet",
                "code": "OUT_OF_ORDER_NONCE",
                "nonce": nonce,
                "latest_nonce": int(previous_nonce),
            }), 400

        # Check sender balance (using from_address as wallet ID)
        sender_balance = _balance_i64_for_wallet(c, from_address)

        # Calculate pending debits (uncommitted outgoing transfers)
        pending_debits = c.execute("""
            SELECT COALESCE(SUM(amount_i64), 0) FROM pending_ledger
            WHERE from_miner = ? AND status = 'pending'
        """, (from_address,)).fetchone()[0]

        available_balance = sender_balance - pending_debits

        if available_balance < amount_i64:
            # Undo nonce reservation.
            conn.rollback()
            return jsonify({
                "error": "Insufficient available balance",
                "balance_rtc": sender_balance / 1000000,
                "pending_debits_rtc": pending_debits / 1000000,
                "available_rtc": available_balance / 1000000,
                "requested_rtc": amount_rtc
            }), 400

        # Insert into pending_ledger (NOT direct balance update!)
        reason = f"signed_transfer:{memo[:80]}"
        c.execute("""
            INSERT INTO pending_ledger
            (ts, epoch, from_miner, to_miner, amount_i64, reason, status, created_at, confirms_at, tx_hash)
            VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
        """, (now, current_epoch, from_address, to_address, amount_i64, reason, now, confirms_at, tx_hash))

        pending_id = c.lastrowid

        if tip_fee:
            c.execute("""INSERT INTO social_tips VALUES (?, ?, ?, ?)
                         ON CONFLICT(sender, memo) DO NOTHING""",
                      (pending_id, from_address, memo, tip_fee))
            if not c.rowcount:
                conn.rollback()
                return jsonify(error="duplicate social tip"), 409

        conn.commit()

        return jsonify({
            "ok": True,
            "verified": True,
            "signature_type": "Ed25519",
            "replay_protected": True,
            "phase": "pending",
            "pending_id": pending_id,
            "tx_hash": tx_hash,
            "from_address": from_address,
            "to_address": to_address,
            "amount_rtc": amount_rtc,
            "chain_id": chain_id or CHAIN_ID,
            "confirms_at": confirms_at,
            "confirms_in_hours": CONFIRMATION_DELAY_SECONDS / 3600,
            "message": f"Transfer pending. Will confirm in {CONFIRMATION_DELAY_SECONDS // 3600} hours unless voided."
        })
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Beacon Protocol Endpoints (OpenClaw envelope anchoring)
# ---------------------------------------------------------------------------

BEACON_RATE_WINDOW = 60
BEACON_RATE_LIMIT  = 60

# T3.5: per-process, per-IP, DB-INDEPENDENT beacon submission backstop. The per-agent
# DB count below (a) is keyed by agent_id, which an attacker rotates freely to evade,
# and (b) is wrapped in `except Exception: pass`, so a DB error silently FAILS OPEN —
# unbounded submissions. This in-memory limiter always runs (no DB dependency), is keyed
# by client IP, and fails closed. Mirrors _check_governance_vote_rate_limit. NOTE: like
# that sibling it is per-PROCESS — under a hypothetical multi-worker deployment each
# worker enforces the cap independently; the node runs single-process today, and the
# DB per-agent limit remains the cross-process layer. This is a flood backstop, not a
# distributed ceiling. The default cap is generous (120/min) so shared NAT/proxy egress
# IPs aren't throttled below the per-agent DB limit; tune via env if needed.
BEACON_IP_RATE_LIMIT_MAX = int(os.environ.get("RC_BEACON_IP_RATE_LIMIT_MAX", "120"))
BEACON_IP_RATE_LIMIT_WINDOW = int(os.environ.get("RC_BEACON_IP_RATE_LIMIT_WINDOW_SECONDS", "60"))
_BEACON_IP_RATE_LIMIT_MAX_KEYS = int(os.environ.get("RC_BEACON_IP_RATE_LIMIT_MAX_KEYS", "8192"))
_BEACON_IP_RATE_LIMIT_BUCKETS = {}
_BEACON_IP_RATE_LIMIT_LOCK = Lock()


def _check_beacon_rate_limit(client_ip: str, now_ts: Optional[int] = None):
    """Per-IP, in-memory, fail-closed beacon submission backstop (bounds work before any
    DB hit or signature verification; cannot be bypassed by a DB error or agent_id
    rotation)."""
    if BEACON_IP_RATE_LIMIT_MAX <= 0:
        return True, 0
    now_ts = int(time.time()) if now_ts is None else int(now_ts)
    window = max(1, BEACON_IP_RATE_LIMIT_WINDOW)
    cutoff = now_ts - window
    key = client_ip or "unknown"
    with _BEACON_IP_RATE_LIMIT_LOCK:
        # Eviction (no background sweeper): when the table grows past the cap, first
        # drop IP keys whose attempts have all aged out of the window; if a wide *active*
        # flood keeps it over cap, drop the least-recently-active keys so the table size
        # — and the per-call scan cost — is HARD-bounded by _MAX_KEYS.
        if len(_BEACON_IP_RATE_LIMIT_BUCKETS) > _BEACON_IP_RATE_LIMIT_MAX_KEYS:
            for _stale in [k for k, v in _BEACON_IP_RATE_LIMIT_BUCKETS.items()
                           if not any(ts > cutoff for ts in v)]:
                del _BEACON_IP_RATE_LIMIT_BUCKETS[_stale]
            _overflow = len(_BEACON_IP_RATE_LIMIT_BUCKETS) - _BEACON_IP_RATE_LIMIT_MAX_KEYS
            if _overflow > 0:
                for _old in sorted(
                    _BEACON_IP_RATE_LIMIT_BUCKETS,
                    key=lambda k: max(_BEACON_IP_RATE_LIMIT_BUCKETS[k] or [0]),
                )[:_overflow]:
                    del _BEACON_IP_RATE_LIMIT_BUCKETS[_old]
        attempts = [ts for ts in _BEACON_IP_RATE_LIMIT_BUCKETS.get(key, []) if ts > cutoff]
        if len(attempts) >= BEACON_IP_RATE_LIMIT_MAX:
            _BEACON_IP_RATE_LIMIT_BUCKETS[key] = attempts
            return False, max(1, window - (now_ts - attempts[0]))
        attempts.append(now_ts)
        _BEACON_IP_RATE_LIMIT_BUCKETS[key] = attempts
        return True, 0


@app.route("/beacon/submit", methods=["POST"])
def beacon_submit():
    # T3.5: fail-closed per-IP ceiling FIRST — before JSON parse, DB lookup, or sig work.
    _beacon_allowed, _beacon_retry = _check_beacon_rate_limit(get_client_ip())
    if not _beacon_allowed:
        resp = jsonify({
            "ok": False, "error": "rate_limited", "code": "BEACON_IP_RATE_LIMIT",
            "limit": BEACON_IP_RATE_LIMIT_MAX, "window_seconds": BEACON_IP_RATE_LIMIT_WINDOW,
        })
        resp.status_code = 429
        resp.headers["Retry-After"] = str(_beacon_retry)
        return resp
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data:
        return jsonify({"ok": False, "error": "invalid_json"}), 400
    fields = {}
    for field_name in ("agent_id", "kind", "nonce", "sig", "pubkey"):
        raw_value = data.get(field_name, "")
        if raw_value is None:
            fields[field_name] = ""
            continue
        if not isinstance(raw_value, str):
            return jsonify({
                "ok": False,
                "error": f"invalid_field_type:{field_name}",
            }), 400
        fields[field_name] = raw_value.strip()
    agent_id = fields["agent_id"]
    kind = fields["kind"]
    nonce = fields["nonce"]
    sig = fields["sig"]
    pubkey = fields["pubkey"]
    if not all([agent_id, kind, nonce, sig, pubkey]):
        return jsonify({"ok": False, "error": "missing_fields"}), 400
    if kind not in VALID_KINDS:
        return jsonify({"ok": False, "error": f"invalid_kind:{kind}"}), 400
    if len(nonce) < 6 or len(nonce) > 64:
        return jsonify({"ok": False, "error": "nonce_length_invalid"}), 400
    if len(sig) < 64 or len(sig) > 256:
        return jsonify({"ok": False, "error": "sig_length_invalid"}), 400
    if len(agent_id) < 5 or len(agent_id) > 64:
        return jsonify({"ok": False, "error": "agent_id_length_invalid"}), 400
    now = int(time.time())
    cutoff = now - BEACON_RATE_WINDOW
    try:
        with sqlite3.connect(DB_PATH) as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM beacon_envelopes WHERE agent_id = ? AND created_at >= ?",
                (agent_id, cutoff)).fetchone()[0]
            if count >= BEACON_RATE_LIMIT:
                return jsonify({"ok": False, "error": "rate_limited"}), 429
    except Exception:
        pass
    result = store_envelope(data, DB_PATH)
    if result["ok"]:
        return jsonify(result), 201
    elif "duplicate_nonce" in result.get("error", ""):
        return jsonify(result), 409
    else:
        return jsonify(result), 400

@app.route("/beacon/digest", methods=["GET"])
def beacon_digest():
    d = compute_beacon_digest(DB_PATH)
    return jsonify({
        "ok": True,
        "digest": d["digest"],
        "count": d["count"],
        "latest_ts": d["latest_ts"],
        "payload_hash_versions": d.get("payload_hash_versions", []),
        "mixed_payload_hash_versions": d.get("mixed_payload_hash_versions", False),
    })

@app.route("/beacon/envelopes", methods=["GET"])
def beacon_envelopes_list():
    limit, offset = normalize_beacon_pagination(
        request.args.get("limit", 50),
        request.args.get("offset", 0),
    )
    envelopes = get_recent_envelopes(limit=limit, offset=offset, db_path=DB_PATH)
    return jsonify({"ok": True, "count": len(envelopes), "envelopes": envelopes})


GOVERNANCE_VOTE_RATE_LIMIT_MAX = int(
    os.environ.get("RC_GOVERNANCE_VOTE_RATE_LIMIT_MAX", "20")
)
GOVERNANCE_VOTE_RATE_LIMIT_WINDOW = int(
    os.environ.get("RC_GOVERNANCE_VOTE_RATE_LIMIT_WINDOW_SECONDS", "60")
)
_GOVERNANCE_VOTE_RATE_LIMIT_BUCKETS = {}
_GOVERNANCE_VOTE_RATE_LIMIT_LOCK = Lock()


def _check_governance_vote_rate_limit(client_ip: str, now_ts: Optional[int] = None):
    """Bound signature-verification work for public governance vote attempts."""
    if GOVERNANCE_VOTE_RATE_LIMIT_MAX <= 0:
        return True, 0
    now_ts = int(time.time()) if now_ts is None else int(now_ts)
    window = max(1, GOVERNANCE_VOTE_RATE_LIMIT_WINDOW)
    cutoff = now_ts - window
    key = client_ip or "unknown"
    with _GOVERNANCE_VOTE_RATE_LIMIT_LOCK:
        attempts = [
            ts
            for ts in _GOVERNANCE_VOTE_RATE_LIMIT_BUCKETS.get(key, [])
            if ts > cutoff
        ]
        if len(attempts) >= GOVERNANCE_VOTE_RATE_LIMIT_MAX:
            _GOVERNANCE_VOTE_RATE_LIMIT_BUCKETS[key] = attempts
            retry_after = max(1, window - (now_ts - attempts[0]))
            return False, retry_after
        attempts.append(now_ts)
        _GOVERNANCE_VOTE_RATE_LIMIT_BUCKETS[key] = attempts
        return True, 0


@app.before_request
def _limit_governance_vote_requests():
    if request.method != "POST" or request.path != "/governance/vote":
        return None
    allowed, retry_after = _check_governance_vote_rate_limit(get_client_ip())
    if allowed:
        return None
    response = jsonify({
        "ok": False,
        "error": "rate_limited",
        "code": "GOVERNANCE_VOTE_RATE_LIMIT",
        "limit": GOVERNANCE_VOTE_RATE_LIMIT_MAX,
        "window_seconds": GOVERNANCE_VOTE_RATE_LIMIT_WINDOW,
    })
    response.status_code = 429
    response.headers["Retry-After"] = str(retry_after)
    return response


# --- must run under the WSGI server too ------------------------------------
# Everything below `if __name__ == "__main__":` runs ONLY under the Flask dev
# server. Production is served by gunicorn (gunicorn -w 4 wsgi:app), which
# IMPORTS this module, so __name__ is never "__main__" and that block never
# executes. Two things were stranded there: the fail-closed mock-signature
# runtime check (inert in the only mode production runs in), and the UTXO
# blueprint registration (why every /utxo/* route 404s in production).
# Both belong at module scope so they take effect however the app is served.
enforce_mock_signature_runtime_guard()

if HAVE_UTXO:
    try:
        from utxo_endpoints import register_utxo_blueprint
        _utxo_instance = UtxoDB(DB_PATH)
        register_utxo_blueprint(
            app, _utxo_instance, DB_PATH,
            verify_sig_fn=verify_rtc_signature,
            addr_from_pk_fn=address_from_pubkey,
            current_slot_fn=current_slot,
            dual_write=UTXO_DUAL_WRITE,
            review_gate_fn=wallet_review_gate_response,
            is_admin_fn=is_admin,
        )
    except ImportError as e:
        # Optional module genuinely absent: run without the UTXO layer.
        print(f"[UTXO] Endpoints not available: {e}")
    except Exception as e:
        # The module is present but wiring it failed. Do NOT swallow this:
        # a half-registered UTXO layer (or none, silently) is exactly the
        # false-green shape that hid the /utxo/* 404s in production.
        print(f"[UTXO] Endpoint registration failed: {e}")
        raise


if __name__ == "__main__":

    # CRITICAL: SR25519 library is REQUIRED for production
    if not SR25519_AVAILABLE:
        print("=" * 70, file=sys.stderr)
        print("WARNING: SR25519 library not available", file=sys.stderr)
        print("=" * 70, file=sys.stderr)
        print("", file=sys.stderr)
        print("Running in TESTNET mode without SR25519 signature verification.", file=sys.stderr)
        print("DO NOT USE IN PRODUCTION - signature bypass possible!", file=sys.stderr)
        print("", file=sys.stderr)
        print("Install with:", file=sys.stderr)
        print("  pip install substrate-interface", file=sys.stderr)
        print("", file=sys.stderr)
        print("=" * 70, file=sys.stderr)

    init_db()

    # UTXO Transaction Engine (Phase 3)
    # BCOS v2: Register Blockchain Certified Open Source endpoints
    try:
        from bcos_routes import register_bcos_routes
        register_bcos_routes(app, DB_PATH)
        print("  - BCOS v2 (Blockchain Certified Open Source)")
    except ImportError as e:
        print(f"[BCOS] Not available: {e}")

    # P2P Initialization
    p2p_node = None
    try:
        from rustchain_p2p_init import init_p2p
        p2p_node = init_p2p(app, DB_PATH)
    except ImportError as e:
        print(f"[P2P] Not available: {e}")
    except Exception as e:
        print(f"[P2P] Init failed: {e}")
    print("=" * 70)
    print("RustChain v2.2.1 - SECURITY HARDENED - Mainnet Candidate")
    print("=" * 70)
    print(f"Chain ID: {CHAIN_ID}")
    print(f"SR25519 Available: {SR25519_AVAILABLE}")
    print(f"Admin Key Length: {len(ADMIN_KEY)} chars")
    print("")
    print("Features:")
    print("  - RIP-0005 (Epochs)")
    print("  - RIP-0008 (Withdrawals + Replay Protection)")
    print("  - RIP-0009 (Finality)")
    print("  - RIP-0142 (Multisig Governance)")
    print("  - RIP-0143 (Readiness Aggregator)")
    print("  - RIP-0144 (Genesis Freeze)")
    print("")
    print("Security:")
    print("  [OK] No mock signature verification")
    print("  [OK] Mandatory admin key (32+ chars)")
    print("  [OK] Withdrawal replay protection (nonce tracking)")
    print("  [OK] No force=True JSON parsing")
    print("")
    print("=" * 70)
    print()
    app.run(host='0.0.0.0', port=int(os.environ.get("RC_PORT", "8099")), debug=False)

@app.route("/download/test")
def download_test():
    return send_file("/root/rustchain/test_miner_minimal.py",
                    as_attachment=True,
                    download_name="test_miner_minimal.py",
                    mimetype="text/x-python")

@app.route("/download/test-bat")
def download_test_bat():
    """
    Serve a diagnostic runner .bat.

    Hardening: the bat downloads the python script over HTTP (to avoid TLS
    certificate issues on some Windows installs), so embed a SHA256 hash of the
    expected script so the bat can verify integrity before executing.
    """
    py_path = "/root/rustchain/test_miner_minimal.py"
    try:
        h = hashlib.sha256()
        with open(py_path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        expected_sha256 = h.hexdigest().upper()
    except Exception as e:
        print(f"[ERROR] request failed: {e!r}")
        return jsonify({"error": "not_found"}), 404

    # Keep legacy HTTP download URL, but verify hash before running.
    bat = f"""@echo off
setlocal enabledelayedexpansion
title RustChain Miner Diagnostic Test
color 0E
cls

echo ===========================================================
echo          RUSTCHAIN MINER DIAGNOSTIC TEST
echo ===========================================================
echo.
echo Downloading diagnostic test...
echo.

powershell -Command "Invoke-WebRequest -Uri 'https://50.28.86.131/download/test' -OutFile 'test_miner_minimal.py'"
if errorlevel 1 (
  echo [error] download failed
  exit /b 1
)

set EXPECTED_SHA256={expected_sha256}
set HASH=
for /f "skip=1 tokens=1" %%A in ('certutil -hashfile test_miner_minimal.py SHA256') do (
  if not defined HASH set HASH=%%A
)

if /i not "!HASH!"=="!EXPECTED_SHA256!" (
  echo [error] SHA256 mismatch
  echo expected: !EXPECTED_SHA256!
  echo got:      !HASH!
  exit /b 1
)

echo.
echo Running diagnostic test...
echo.
python test_miner_minimal.py

echo.
echo Done.
pause
"""

    resp = Response(bat, mimetype="application/x-bat")
    resp.headers["Content-Disposition"] = "attachment; filename=test_miner.bat"
    return resp



# === ANTI-DOUBLE-SPEND: Detect hardware wallet-switching ===
def check_hardware_wallet_consistency(hardware_id, miner_wallet, conn):
    '''
    CRITICAL: Prevent same hardware from claiming multiple wallets.
    If hardware_id already bound to a DIFFERENT wallet, REJECT.
    '''
    c = conn.cursor()
    c.execute('SELECT bound_miner FROM hardware_bindings WHERE hardware_id = ?', (hardware_id,))
    row = c.fetchone()
    
    if row:
        bound_wallet = row[0]
        if bound_wallet != miner_wallet:
            # DOUBLE-SPEND ATTEMPT DETECTED!
            print(f'[SECURITY] DOUBLE-SPEND BLOCKED: Hardware {hardware_id[:16]} tried to switch from {bound_wallet[:20]} to {miner_wallet[:20]}')
            return False, f'hardware_bound_to_different_wallet:{bound_wallet[:20]}'
    
    return True, 'ok'
    
