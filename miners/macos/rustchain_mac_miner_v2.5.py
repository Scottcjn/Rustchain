#!/usr/bin/env python3
"""
RustChain Mac Universal Miner v2.5.0
Supports: Apple Silicon (M1/M2/M3), Intel Mac, PowerPC (G4/G5)
With RIP-PoA Hardware Fingerprint Attestation + Serial Binding v2.0
+ Embedded TLS Proxy Fallback for Legacy Macs (Tiger/Leopard)

New in v2.5:
  - Auto-detect TLS capability: try HTTPS direct, fall back to HTTP proxy
  - Proxy auto-discovery on LAN (192.168.0.160:8089)
  - Python 3.7+ compatible (no walrus, no f-string =)
  - Persistent launchd/cron integration helpers
  - Sleep-resistant: re-attest on wake automatically
"""
import os
import sys
import json
import time
import base64
import glob
import hashlib
import platform
import subprocess
import statistics
import re
import socket
import signal
from datetime import datetime

# Color helper stubs (no-op if terminal doesn't support ANSI)
def info(msg): return msg
def warning(msg): return msg
def success(msg): return msg
def error(msg): return msg

# Attempt to import requests; provide instructions if missing. Keep import
# side-effect free so tests can load helper functions on minimal systems.
try:
    import requests
except ImportError:
    requests = None
    REQUESTS_IMPORT_ERROR = "'requests' module not found. Install with: pip3 install requests --user"
else:
    REQUESTS_IMPORT_ERROR = None

try:
    from nacl.signing import SigningKey
    SIGNING_BACKEND = "pynacl"
except Exception:
    # Old PowerPC Macs often cannot install PyNaCl (no ssl module for pip,
    # no ppc wheel). Fall back to the bundled pure-Python Ed25519 signer.
    try:
        from ed25519_pure import SigningKey
        SIGNING_BACKEND = "pure-python"
    except ImportError:
        SigningKey = None
        SIGNING_BACKEND = None
SIGNING_AVAILABLE = SigningKey is not None

# Import fingerprint checks
try:
    from fingerprint_checks import validate_all_checks
    FINGERPRINT_AVAILABLE = True
except ImportError:
    FINGERPRINT_AVAILABLE = False
    print(warning("[WARN] fingerprint_checks.py not found - fingerprint attestation disabled"))

# Import CPU architecture detection
try:
    from cpu_architecture_detection import detect_cpu_architecture, calculate_antiquity_multiplier
    CPU_DETECTION_AVAILABLE = True
except ImportError:
    CPU_DETECTION_AVAILABLE = False

MINER_VERSION = "2.5.0"
NODE_URL = os.environ.get("RUSTCHAIN_NODE", "https://rustchain.org")
# No default proxy. The previous default pointed at a private lab address
# (192.168.0.160), which on anyone else's LAN is whatever machine happens to
# hold that IP. The miner would hand its full attestation, including hardware
# serial, MAC addresses, hostname and wallet, in cleartext to a stranger.
PROXY_URL = os.environ.get("RUSTCHAIN_PROXY", "")

# Verification is ON. Old PowerPC Macs genuinely cannot complete a modern
# TLS handshake, and the escape hatch for them is an explicit opt-out that
# the operator chooses, not a silent default that ships to everyone.
TLS_VERIFY = os.environ.get("RUSTCHAIN_TLS_VERIFY", "1") not in ("0", "false", "False")
BLOCK_TIME = 600  # 10 minutes
LOTTERY_CHECK_INTERVAL = 10

ATTESTATION_TTL = 580  # Re-attest 20s before expiry

# Attestation retry policy. The node allows 10 fingerprint submissions per
# hardware ID per hour and answers 409 REPLAY_ATTACK_BLOCKED (with
# details.retry_after_seconds) once that is used up, so a miner that retries
# on every 10 s loop locks itself out for the rest of the window.
ATTEST_BACKOFF_BASE = 30         # first retry after a failed attestation (s)
ATTEST_BACKOFF_MAX = 900         # cap for exponential backoff (s)
ATTEST_RETRY_AFTER_MAX = 3600    # longest node retry hint we honour (s)
ATTEST_MAX_PER_HOUR = 8          # local budget, below the node's 10/hour


def _retry_after_from_response(resp):
    """Seconds the node asked us to wait (Retry-After header or JSON hint), or None."""
    candidates = []
    try:
        candidates.append(resp.headers.get("Retry-After"))
    except Exception:
        pass
    try:
        body = resp.json()
    except Exception:
        body = None
    if isinstance(body, dict):
        for container in (body.get("details"), body.get("data"), body):
            if isinstance(container, dict):
                candidates.append(container.get("retry_after_seconds"))
                candidates.append(container.get("retry_after"))
    for value in candidates:
        if isinstance(value, bool) or value is None:
            continue
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            continue
        if seconds > 0:
            return seconds
    return None


def _rtc_address_from_public_key(public_key_hex):
    return "RTC" + hashlib.sha256(bytes.fromhex(public_key_hex)).hexdigest()[:40]


def _canonical_attestation_bytes(attestation):
    """Return the exact full-payload bytes verified by the node."""
    return json.dumps(
        attestation, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


# DER tag bytes for the Ed25519 algorithm OID (1.3.101.112).
_ED25519_OID_DER = b"\x06\x03\x2b\x65\x70"


def _extract_pkcs8_ed25519_seed(der):
    """Extract the 32-byte Ed25519 seed from a PKCS#8 DER blob.

    Requires the Ed25519 OID to be present before taking the final ``04 20``
    seed, so a stray ``04 20`` in arbitrary data can't be mistaken for a key
    (which would silently load the wrong key)."""
    if len(der) == 32:
        return der
    if _ED25519_OID_DER not in der:
        raise ValueError("not an Ed25519 PKCS#8 key (algorithm OID missing)")
    marker = b"\x04\x20"
    idx = der.rfind(marker)
    if idx != -1 and idx + 34 <= len(der):
        return der[idx + 2:idx + 34]
    raise ValueError("unsupported Ed25519 private key format")


def _wallet_private_seed(wallet_data):
    raw_hex = wallet_data.get("private_key_hex")
    if isinstance(raw_hex, str) and len(raw_hex.strip()) == 64:
        return bytes.fromhex(raw_hex.strip())

    der_b64 = wallet_data.get("private_key_pkcs8_der_b64")
    if isinstance(der_b64, str) and der_b64.strip():
        return _extract_pkcs8_ed25519_seed(base64.b64decode(der_b64))

    pem = wallet_data.get("private_key_pkcs8_pem")
    if isinstance(pem, str) and pem.strip():
        body = "".join(line.strip() for line in pem.splitlines() if not line.startswith("-----"))
        return _extract_pkcs8_ed25519_seed(base64.b64decode(body))

    raise ValueError("wallet file does not contain a supported private key")


def _find_wallet_file(wallet, explicit_path=None):
    if explicit_path:
        path = os.path.expanduser(explicit_path)
        with open(path) as f:
            return path, json.load(f)

    env_path = os.environ.get("RUSTCHAIN_WALLET_FILE")
    if env_path:
        path = os.path.expanduser(env_path)
        with open(path) as f:
            return path, json.load(f)

    seen = set()
    for path in glob.glob(os.path.expanduser("~/.rustchain/wallets/*.json")):
        if path in seen:
            continue
        seen.add(path)
        try:
            with open(path) as f:
                data = json.load(f)
        except Exception:
            continue
        if data.get("address") == wallet:
            return path, data
    return None, None


def _load_wallet_signing_key(wallet, wallet_file=None):
    if not SIGNING_AVAILABLE:
        return None, None, None

    path, data = _find_wallet_file(wallet, wallet_file)
    if not data:
        return None, None, None

    seed = _wallet_private_seed(data)
    signing_key = SigningKey(seed)
    public_key_hex = signing_key.verify_key.encode().hex()
    expected_pub = data.get("public_key_hex")
    if expected_pub and expected_pub.lower() != public_key_hex:
        raise ValueError("wallet public key does not match private key")
    if data.get("address") and data.get("address") != _rtc_address_from_public_key(public_key_hex):
        raise ValueError("wallet address does not match public key")
    if wallet and wallet != _rtc_address_from_public_key(public_key_hex):
        raise ValueError("configured wallet address does not match wallet file")
    return signing_key, public_key_hex, path


ATTEST_KEY_DIR = os.path.expanduser("~/.rustchain/attest_keys")


def _attest_key_path(wallet, key_dir=None):
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", wallet)
    return os.path.join(key_dir or ATTEST_KEY_DIR, safe + ".json")


def _load_or_create_attest_key(wallet, key_dir=None):
    """Per-install Ed25519 key for signing attestations of a NAMED wallet.

    RTC... wallets sign with the wallet's own key (_load_wallet_signing_key).
    A named wallet such as "g5-selena-179" has no wallet key, so the miner
    keeps its own: generated once, saved owner-only, reused on every run.
    The node pins the first key it sees for a miner, so this file must
    survive restarts; deleting it locks the miner out until an admin resets
    the pin. Used only for /attest/submit, never for header submission.
    """
    if not SIGNING_AVAILABLE or not wallet or wallet.startswith("RTC"):
        return None, None, None
    path = _attest_key_path(wallet, key_dir)
    if os.path.exists(path):
        with open(path) as f:
            data = json.load(f)
        if data.get("wallet") != wallet:
            raise ValueError("attestation key file belongs to another wallet")
        signing_key = SigningKey(bytes.fromhex(data["seed_hex"]))
        public_key_hex = signing_key.verify_key.encode().hex()
        if public_key_hex != data.get("public_key_hex", "").lower():
            raise ValueError("attestation key file public key does not match its seed")
        return signing_key, public_key_hex, path

    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    signing_key = SigningKey(os.urandom(32))
    public_key_hex = signing_key.verify_key.encode().hex()
    record = {
        "wallet": wallet,
        "seed_hex": signing_key.encode().hex(),
        "public_key_hex": public_key_hex,
        "created": datetime.now().isoformat(),
    }
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(record, f)
    return signing_key, public_key_hex, path


# ── Transport Layer (HTTPS direct or HTTP proxy) ────────────────────

class NodeTransport:
    """Handles communication with the RustChain node.

    Tries HTTPS directly first. If TLS fails (old Python/OpenSSL on
    Tiger/Leopard), falls back to the HTTP proxy on the NAS.
    """

    def __init__(self, node_url, proxy_url):
        if requests is None:
            raise RuntimeError(REQUESTS_IMPORT_ERROR)
        self.node_url = node_url.rstrip("/")
        self.proxy_url = proxy_url.rstrip("/") if proxy_url else None
        self.use_proxy = False
        self._probe_transport()

    def _probe_transport(self):
        """Test if we can reach the node directly via HTTPS.

        Uses the same TLS_VERIFY setting as every later request
        (self.get/self.post): certificates are verified unless the operator
        sets RUSTCHAIN_TLS_VERIFY=0.
        """
        try:
            r = requests.get(
                self.node_url + "/health",
                timeout=10, verify=TLS_VERIFY
            )
            if r.status_code == 200:
                print(success("[TRANSPORT] Direct HTTPS to node: OK"))
                self.use_proxy = False
                return
        except requests.exceptions.SSLError:
            print(warning("[TRANSPORT] TLS failed (legacy OpenSSL?) - trying proxy..."))
        except Exception as e:
            print(warning("[TRANSPORT] Direct connection failed: {} - trying proxy...".format(e)))

        # Try the proxy
        if self.proxy_url:
            try:
                r = requests.get(
                    self.proxy_url + "/health",
                    timeout=10
                )
                if r.status_code == 200:
                    print(success("[TRANSPORT] HTTP proxy at {}: OK".format(self.proxy_url)))
                    self.use_proxy = True
                    return
            except Exception as e:
                print(warning("[TRANSPORT] Proxy {} also failed: {}".format(self.proxy_url, e)))

        # Last resort: try direct without verify (may work on some old systems)
        print(warning("[TRANSPORT] Falling back to direct HTTPS with TLS verification"))
        self.use_proxy = False

    @property
    def base_url(self):
        if self.use_proxy:
            return self.proxy_url
        return self.node_url

    def get(self, path, **kwargs):
        """GET request through whichever transport works."""
        kwargs.setdefault("timeout", 15)
        kwargs.setdefault("verify", TLS_VERIFY)
        url = self.base_url + path
        return requests.get(url, **kwargs)

    def post(self, path, **kwargs):
        """POST request through whichever transport works."""
        kwargs.setdefault("timeout", 15)
        kwargs.setdefault("verify", TLS_VERIFY)
        url = self.base_url + path
        return requests.post(url, **kwargs)


# ── Hardware Detection ──────────────────────────────────────────────

def _clean_hardware_identifier(value):
    value = str(value or "").strip()
    invalid = {
        "",
        "none",
        "unknown",
        "not available",
        "not specified",
        "to be filled by o.e.m.",
        "system serial number",
    }
    if value.lower() in invalid:
        return None
    return value


def _extract_system_profiler_value(output, field):
    prefix = "{}:".format(field).lower()
    for line in str(output or "").splitlines():
        stripped = line.strip()
        if stripped.lower().startswith(prefix):
            return _clean_hardware_identifier(stripped.split(":", 1)[1])
    return None


def _dedupe_macs(macs, limit=3):
    filtered = []
    for mac in macs:
        mac = (mac or "").strip().lower()
        if mac and mac != "00:00:00:00:00:00" and mac not in filtered:
            filtered.append(mac)
            if len(filtered) >= limit:
                break
    return filtered


def _parse_networksetup_macs(output):
    macs = []
    current_port = ""
    stable_ports = ("ethernet", "wi-fi", "wifi")

    for raw_line in output.splitlines():
        line = raw_line.strip()
        if line.startswith("Hardware Port:"):
            current_port = line.split(":", 1)[1].strip().lower()
        elif line.startswith("Ethernet Address:") and current_port in stable_ports:
            macs.append(line.split(":", 1)[1].strip())

    return _dedupe_macs(macs)


def _parse_ifconfig_macs(output):
    return _dedupe_macs(
        re.findall(r'ether\s+([0-9a-f:]{17})', output, re.IGNORECASE)
    )


def get_mac_addresses():
    """Return stable macOS hardware MACs without noisy bridge/adapter entries."""
    try:
        result = subprocess.run(
            ['networksetup', '-listallhardwareports'],
            capture_output=True, text=True, timeout=5
        )
        macs = _parse_networksetup_macs(result.stdout)
        if macs:
            return macs
    except Exception:
        pass

    try:
        result = subprocess.run(['ifconfig', '-a'], capture_output=True, text=True, timeout=5)
        macs = _parse_ifconfig_macs(result.stdout)
        if macs:
            return macs
    except Exception:
        pass

    return ["00:00:00:00:00:00"]
def _extract_ioreg_serial(output):
    for line in str(output or "").splitlines():
        if 'IOPlatformSerialNumber' not in line:
            continue
        match = re.search(r'"IOPlatformSerialNumber"\s*=\s*"([^"]+)"', line)
        if match:
            return _clean_hardware_identifier(match.group(1))
    return None


def get_mac_identity():
    """Return macOS hardware identity with serial and UUID kept distinct."""
    serial = None
    hardware_uuid = None

    try:
        result = subprocess.run(
            ['system_profiler', 'SPHardwareDataType'],
            capture_output=True, text=True, timeout=10
        )
        serial = _extract_system_profiler_value(result.stdout, "Serial Number")
        hardware_uuid = _extract_system_profiler_value(result.stdout, "Hardware UUID")
    except Exception:
        pass

    if not serial:
        for args in (
            ['ioreg', '-d2', '-c', 'IOPlatformExpertDevice'],
            ['ioreg', '-l'],
        ):
            try:
                result = subprocess.run(
                    args,
                    capture_output=True, text=True, timeout=10
                )
                serial = _extract_ioreg_serial(result.stdout)
                if serial:
                    break
            except Exception:
                pass

    return {
        "serial": serial,
        "hardware_uuid": hardware_uuid,
        "serial_present": bool(serial),
        "serial_source": "serial_number" if serial else ("hardware_uuid_fallback" if hardware_uuid else "missing"),
    }


def data_notice(node_url):
    """What this miner sends. Shown at every start, before anything is sent."""
    return "\n".join([
        "WHAT THIS MINER SENDS",
        "  To {}, about every 10 minutes while it runs:".format(node_url),
        "    - wallet name and miner ID (it contains the computer's name)",
        "    - this computer's name (hostname) and network card (MAC) addresses",
        "    - hardware serial number",
        "    - computer model, processor, cores and memory",
        "    - timing test results, and signs of a virtual machine",
        "  About every 10 seconds it also sends the wallet name, to ask whether",
        "  it is its turn. The full list goes sooner if the node asks for it again.",
        "  The node uses this to give each physical computer one vote.",
        "  Wallet names are public. The node also sees your IP address.",
        "  One test asks 169.254.169.254, the cloud metadata address, whether this",
        "  is a cloud machine.",
        "  Stop the miner and it sends nothing more.",
    ])


def get_mac_serial():
    """Get true Mac hardware serial number, not a UUID fallback."""
    return get_mac_identity()["serial"]


def detect_hardware():
    """Auto-detect Mac hardware architecture."""
    machine = platform.machine().lower()
    identity = get_mac_identity()

    hw_info = {
        "family": "unknown",
        "arch": "unknown",
        "model": "Mac",
        "cpu": "unknown",
        "cores": os.cpu_count() or 1,
        "memory_gb": 4,
        "hostname": platform.node(),
        "mac": "00:00:00:00:00:00",
        "macs": [],
        "serial": identity["serial"],
        "hardware_uuid": identity["hardware_uuid"],
        "serial_present": identity["serial_present"],
        "serial_source": identity["serial_source"],
    }

    macs = get_mac_addresses()
    hw_info["macs"] = macs
    hw_info["mac"] = macs[0]

    # Get memory
    try:
        result = subprocess.run(['sysctl', '-n', 'hw.memsize'],
                               capture_output=True, text=True, timeout=5)
        hw_info["memory_gb"] = int(result.stdout.strip()) // (1024**3)
    except Exception:
        pass

    # Apple Silicon Detection (M1/M2/M3/M4)
    if machine == 'arm64':
        hw_info["family"] = "Apple Silicon"
        try:
            result = subprocess.run(['sysctl', '-n', 'machdep.cpu.brand_string'],
                                   capture_output=True, text=True, timeout=5)
            brand = result.stdout.strip()
            hw_info["cpu"] = brand

            if 'M4' in brand:
                hw_info["arch"] = "M4"
            elif 'M3' in brand:
                hw_info["arch"] = "M3"
            elif 'M2' in brand:
                hw_info["arch"] = "M2"
            elif 'M1' in brand:
                hw_info["arch"] = "M1"
            else:
                hw_info["arch"] = "apple_silicon"
        except Exception:
            hw_info["arch"] = "apple_silicon"
            hw_info["cpu"] = "Apple Silicon"

    # Intel Mac Detection
    elif machine == 'x86_64':
        hw_info["family"] = "x86_64"
        try:
            result = subprocess.run(['sysctl', '-n', 'machdep.cpu.brand_string'],
                                   capture_output=True, text=True, timeout=5)
            cpu_brand = result.stdout.strip()
            hw_info["cpu"] = cpu_brand

            if CPU_DETECTION_AVAILABLE:
                cpu_info = calculate_antiquity_multiplier(cpu_brand)
                hw_info["arch"] = cpu_info.architecture
                hw_info["cpu_vendor"] = cpu_info.vendor
                hw_info["cpu_year"] = cpu_info.microarch_year
                hw_info["cpu_generation"] = cpu_info.generation
                hw_info["is_server"] = cpu_info.is_server
            else:
                cpu_lower = cpu_brand.lower()
                if 'core 2' in cpu_lower or 'core(tm)2' in cpu_lower:
                    hw_info["arch"] = "core2"
                elif 'xeon' in cpu_lower and ('e5-16' in cpu_lower or 'e5-26' in cpu_lower):
                    hw_info["arch"] = "ivy_bridge"
                elif 'i7-3' in cpu_lower or 'i5-3' in cpu_lower or 'i3-3' in cpu_lower:
                    hw_info["arch"] = "ivy_bridge"
                elif 'i7-2' in cpu_lower or 'i5-2' in cpu_lower or 'i3-2' in cpu_lower:
                    hw_info["arch"] = "sandy_bridge"
                elif 'i7-9' in cpu_lower and '900' in cpu_lower:
                    hw_info["arch"] = "nehalem"
                elif 'i7-4' in cpu_lower or 'i5-4' in cpu_lower:
                    hw_info["arch"] = "haswell"
                elif 'pentium' in cpu_lower:
                    hw_info["arch"] = "pentium4"
                else:
                    hw_info["arch"] = "modern"
        except Exception:
            hw_info["arch"] = "modern"
            hw_info["cpu"] = "Intel Mac"

    # PowerPC Detection (for vintage Macs)
    elif machine in ('ppc', 'ppc64', 'powerpc', 'powerpc64', 'Power Macintosh'):
        hw_info["family"] = "PowerPC"
        try:
            result = subprocess.run(['system_profiler', 'SPHardwareDataType'],
                                   capture_output=True, text=True, timeout=10)
            output = result.stdout.lower()

            if 'g5' in output or 'powermac11' in output:
                hw_info["arch"] = "G5"
                hw_info["cpu"] = "PowerPC G5"
            elif 'g4' in output or 'powermac3' in output or 'powerbook' in output:
                hw_info["arch"] = "G4"
                hw_info["cpu"] = "PowerPC G4"
            elif 'g3' in output:
                hw_info["arch"] = "G3"
                hw_info["cpu"] = "PowerPC G3"
            else:
                hw_info["arch"] = "G4"
                hw_info["cpu"] = "PowerPC"
        except Exception:
            hw_info["arch"] = "G4"
            hw_info["cpu"] = "PowerPC G4"

    # Get model name
    try:
        result = subprocess.run(['system_profiler', 'SPHardwareDataType'],
                               capture_output=True, text=True, timeout=10)
        for line in result.stdout.split('\n'):
            if 'Model Name' in line or 'Model Identifier' in line:
                hw_info["model"] = line.split(':')[1].strip()
                break
    except Exception:
        pass

    return hw_info


def collect_entropy(cycles=48, inner_loop=25000):
    """Collect timing entropy for hardware attestation."""
    samples = []
    for _ in range(cycles):
        start = time.perf_counter_ns()
        acc = 0
        for j in range(inner_loop):
            acc ^= (j * 31) & 0xFFFFFFFF
        duration = time.perf_counter_ns() - start
        samples.append(duration)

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


def add_binding_entropy_aliases(fingerprint_data):
    """Add node-side hardware-binding aliases to local fingerprint output."""
    checks = fingerprint_data.get("checks", {}) if isinstance(fingerprint_data, dict) else {}

    cache_data = checks.get("cache_timing", {}).get("data", {})
    if "L1" not in cache_data and cache_data.get("l1_ns"):
        cache_data["L1"] = cache_data["l1_ns"]
    if "L2" not in cache_data and cache_data.get("l2_ns"):
        cache_data["L2"] = cache_data["l2_ns"]

    thermal_data = checks.get("thermal_drift", {}).get("data", {})
    if "ratio" not in thermal_data and thermal_data.get("drift_ratio"):
        thermal_data["ratio"] = thermal_data["drift_ratio"]

    jitter_data = checks.get("instruction_jitter", {}).get("data", {})
    if "cv" not in jitter_data:
        cvs = []
        for prefix in ("int", "fp", "branch"):
            avg = float(jitter_data.get("{}_avg_ns".format(prefix), 0) or 0)
            stdev = float(jitter_data.get("{}_stdev".format(prefix), 0) or 0)
            if avg > 0 and stdev > 0:
                cvs.append(stdev / avg)
        if cvs:
            jitter_data["cv"] = sum(cvs) / len(cvs)

    return fingerprint_data


def attach_serial_binding_status(fingerprint_data, hw_info):
    """Record whether Serial Binding v2.0 has a true hardware serial."""
    if not isinstance(fingerprint_data, dict):
        fingerprint_data = {}
    checks = fingerprint_data.setdefault("checks", {})
    serial = _clean_hardware_identifier(hw_info.get("serial"))
    hardware_uuid = _clean_hardware_identifier(hw_info.get("hardware_uuid"))
    passed = bool(serial)
    checks["serial_binding"] = {
        "passed": passed,
        "data": {
            "serial_present": passed,
            "serial_source": hw_info.get("serial_source") or ("serial_number" if passed else "missing"),
            "hardware_uuid_fallback_present": bool(hardware_uuid and not serial),
        },
    }
    fingerprint_data["serial_binding_passed"] = passed
    fingerprint_data["all_passed"] = bool(fingerprint_data.get("all_passed")) and passed
    return fingerprint_data


# ── Miner Class ─────────────────────────────────────────────────────

class MacMiner:
    # Attestation backoff state. Class-level defaults keep helpers working on
    # instances built without __init__ (tests do this); __init__ sets them too.
    _attest_failures = 0
    _next_attest_at = 0.0
    _last_attest_retry_after = None

    def __init__(self, miner_id=None, wallet=None, node_url=None, proxy_url=None, wallet_file=None):
        self.hw_info = detect_hardware()
        self.fingerprint_data = {}
        self.fingerprint_passed = False

        # Generate miner_id from hardware
        if miner_id:
            self.miner_id = miner_id
        else:
            stable_id = self.hw_info.get('serial') or self.hw_info.get('hardware_uuid') or 'unknown'
            hw_hash = hashlib.sha256(
                "{}-{}".format(
                    self.hw_info['hostname'],
                    stable_id
                ).encode()
            ).hexdigest()[:8]
            arch = self.hw_info['arch'].lower().replace(' ', '_')
            self.miner_id = "{}-{}-{}".format(arch, self.hw_info['hostname'][:10], hw_hash)

        # Generate wallet address
        if wallet:
            self.wallet = wallet
        else:
            wallet_hash = hashlib.sha256(
                "{}-rustchain".format(self.miner_id).encode()
            ).hexdigest()[:38]
            family = self.hw_info['family'].lower().replace(' ', '_')
            self.wallet = "{}_{}RTC".format(family, wallet_hash)

        self.signing_key = None
        self.signing_pubkey_hex = None
        self.wallet_file = None
        try:
            self.signing_key, self.signing_pubkey_hex, self.wallet_file = _load_wallet_signing_key(
                self.wallet,
                wallet_file=wallet_file,
            )
        except Exception as e:
            print(warning("[SIGNING] Wallet signing key unavailable: {}".format(e)))

        # Named wallets (not RTC...) sign attestations with a local per-install key.
        self.attest_key = None
        self.attest_pubkey_hex = None
        if not self.signing_key:
            try:
                self.attest_key, self.attest_pubkey_hex, attest_key_path = _load_or_create_attest_key(
                    self.wallet
                )
                if self.attest_key:
                    print(success("[SIGNING] Attestations signed with {} key {} ({})".format(
                        SIGNING_BACKEND, self.attest_pubkey_hex[:16], attest_key_path)))
            except Exception as e:
                print(warning("[SIGNING] Attestation key unavailable, attesting unsigned: {}".format(e)))

        # Set up transport (HTTPS direct or HTTP proxy)
        node_url = node_url or NODE_URL
        proxy_url = proxy_url or PROXY_URL
        # NodeTransport contacts the node at once, so say what is sent first.
        target = node_url
        if proxy_url:
            target = "{} (or through your proxy {})".format(node_url, proxy_url)
        print(data_notice(target))
        self.transport = NodeTransport(node_url, proxy_url)

        self.attestation_valid_until = 0
        self._attest_failures = 0
        self._next_attest_at = 0.0
        self._attest_submissions = []  # wall-clock times of /attest/submit calls
        self._last_attest_retry_after = None
        self.shares_submitted = 0
        self.shares_accepted = 0
        self.last_entropy = {}
        self.shutdown_requested = False
        self._last_system_time = time.monotonic()

        self._print_banner()
        if self.signing_key:
            print(success("[SIGNING] Ed25519 wallet key loaded for header signing"))
        elif self.wallet.startswith("RTC"):
            print(warning("[SIGNING] No Ed25519 wallet key loaded; header submissions may be rejected"))

        # Run initial fingerprint check
        if FINGERPRINT_AVAILABLE:
            self._run_fingerprint_checks()

    def request_shutdown(self, signum=None, frame=None):
        """Request a graceful miner shutdown from SIGTERM/SIGINT."""
        if not self.shutdown_requested:
            print("\n\nShutting down miner...")
        self.shutdown_requested = True

    def sleep_until_shutdown(self, seconds, interval=1.0):
        """Sleep in short checkpoints so signal-driven shutdown returns promptly."""
        deadline = time.monotonic() + seconds
        while not self.shutdown_requested:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(interval, remaining))

    def _run_fingerprint_checks(self):
        """Run hardware fingerprint checks for RIP-PoA."""
        print(info("\n[FINGERPRINT] Running hardware fingerprint checks..."))
        try:
            passed, results = validate_all_checks()
            self.fingerprint_data = add_binding_entropy_aliases(
                {"checks": results, "all_passed": passed}
            )
            self.fingerprint_data = attach_serial_binding_status(
                self.fingerprint_data,
                self.hw_info,
            )
            self.fingerprint_passed = bool(self.fingerprint_data.get("all_passed"))
            if self.fingerprint_passed:
                print(success("[FINGERPRINT] All checks PASSED - eligible for full rewards"))
            else:
                failed = [k for k, v in self.fingerprint_data.get("checks", {}).items() if not v.get("passed")]
                print(warning("[FINGERPRINT] FAILED checks: {}".format(failed)))
                print(warning("[FINGERPRINT] WARNING: May receive reduced/zero rewards"))
        except Exception as e:
            print(error("[FINGERPRINT] Error running checks: {}".format(e)))
            self.fingerprint_passed = False
            self.fingerprint_data = {"error": str(e), "all_passed": False}

    _TRANSIENT_FINGERPRINT_CHECKS = frozenset({
        "clock_drift", "cache_timing", "thermal_drift", "instruction_jitter",
    })

    def _refresh_fingerprint_checks(self, attempts: int = 3):
        """Measure fresh for this attestation instead of reusing startup data.

        A single measurement reused for the life of the process looks like a
        frozen profile to the node's temporal consistency check. Timing checks
        can flake under load, so retry those; deterministic failures
        (emulation, SIMD, serial binding) return immediately.
        """
        for attempt in range(1, attempts + 1):
            self._run_fingerprint_checks()
            if self.fingerprint_passed:
                return
            data = self.fingerprint_data if isinstance(self.fingerprint_data, dict) else {}
            checks = data.get("checks")
            if not isinstance(checks, dict):
                return
            failed = {
                name for name, result in checks.items()
                if not (result.get("passed") if isinstance(result, dict) else bool(result))
            }
            if not failed or not failed.issubset(self._TRANSIENT_FINGERPRINT_CHECKS):
                return
            if attempt < attempts:
                print(warning("[FINGERPRINT] Transient failure {}; retrying ({}/{})".format(
                    sorted(failed), attempt, attempts)))

    def _print_banner(self):
        print("=" * 70)
        print("RustChain Mac Miner v{} - Serial Binding + Fingerprint".format(MINER_VERSION))
        print("=" * 70)
        print("Miner ID:    {}".format(self.miner_id))
        print("Wallet:      {}".format(self.wallet))
        print("Transport:   {}".format(
            "PROXY ({})".format(self.transport.proxy_url) if self.transport.use_proxy
            else "DIRECT ({})".format(self.transport.node_url)
        ))
        print("Serial:      {}".format(self.hw_info.get('serial', 'N/A')))
        if not self.hw_info.get("serial_present"):
            print("Serial Bind: missing real serial ({})".format(self.hw_info.get("serial_source", "missing")))
        print("-" * 70)
        print("Hardware:    {} / {}".format(self.hw_info['family'], self.hw_info['arch']))
        print("Model:       {}".format(self.hw_info['model']))
        print("CPU:         {}".format(self.hw_info['cpu']))
        print("Cores:       {}".format(self.hw_info['cores']))
        print("Memory:      {} GB".format(self.hw_info['memory_gb']))
        print("-" * 70)
        weight = self._get_expected_weight()
        print("Expected Weight: {}x (Proof of Antiquity)".format(weight))
        print("=" * 70)

    def _get_expected_weight(self):
        """Calculate expected PoA weight."""
        arch = self.hw_info['arch'].lower()
        family = self.hw_info['family'].lower()

        if family == 'powerpc':
            if arch == 'g3': return 3.0
            if arch == 'g4': return 2.5
            if arch == 'g5': return 2.0
        elif 'apple' in family or 'silicon' in family:
            if arch in ('m1', 'm2', 'm3', 'm4', 'apple_silicon'):
                return 1.2
        elif family == 'x86_64':
            if arch == 'core2': return 1.5
            return 1.0

        return 1.0

    def _detect_sleep_wake(self):
        """Detect if the machine slept (large time jump)."""
        now = time.monotonic()
        gap = now - self._last_system_time
        self._last_system_time = now
        # If more than 2x the check interval elapsed, we probably slept
        if gap > LOTTERY_CHECK_INTERVAL * 3:
            return True
        return False

    def _attestation_miner_id(self):
        if self.signing_key and self.wallet.startswith("RTC"):
            return self.wallet
        return self.miner_id

    def attest(self):
        """Complete hardware attestation with fingerprint."""
        ts = datetime.now().strftime('%H:%M:%S')
        print(info("\n[{}] Attesting hardware...".format(ts)))
        self._last_attest_retry_after = None

        try:
            resp = self.transport.post("/attest/challenge", json={}, timeout=15)
            if resp.status_code != 200:
                print(error("  ERROR: Challenge failed ({})".format(resp.status_code)))
                self._last_attest_retry_after = _retry_after_from_response(resp)
                return False

            challenge = resp.json()
            nonce = challenge.get("nonce", "")
            print(success("  Got challenge nonce: {}...".format(nonce[:16])))

        except Exception as e:
            print(error("  ERROR: Challenge error: {}".format(e)))
            return False

        # Collect entropy
        entropy = collect_entropy()
        self.last_entropy = entropy

        # Measure fresh for every attestation; reusing the startup result
        # looked like a frozen profile to the node's temporal consistency check.
        if FINGERPRINT_AVAILABLE:
            self._refresh_fingerprint_checks()

        # Build attestation payload
        commitment = hashlib.sha256(
            (nonce + self.wallet + json.dumps(entropy, sort_keys=True)).encode()
        ).hexdigest()
        attest_miner_id = self._attestation_miner_id()

        attestation = {
            "miner": self.wallet,
            "miner_id": attest_miner_id,
            "client_miner_id": self.miner_id,
            "nonce": nonce,
            "report": {
                "nonce": nonce,
                "commitment": commitment,
                "derived": entropy,
                "entropy_score": entropy.get("variance_ns", 0.0)
            },
            "device": {
                "family": self.hw_info["family"],
                "arch": self.hw_info["arch"],
                "model": self.hw_info["model"],
                "cpu": self.hw_info["cpu"],
                "cores": self.hw_info["cores"],
                "memory_gb": self.hw_info["memory_gb"],
                "serial": self.hw_info.get("serial")
            },
            "signals": {
                "macs": self.hw_info.get("macs", [self.hw_info["mac"]]),
                "hostname": self.hw_info["hostname"]
            },
            "fingerprint": self.fingerprint_data,
            "miner_version": MINER_VERSION,
        }

        attest_key = self.signing_key or getattr(self, "attest_key", None)
        if attest_key:
            attestation["public_key"] = (
                self.signing_pubkey_hex if self.signing_key else self.attest_pubkey_hex
            )
            sign_message = _canonical_attestation_bytes(
                {
                    key: value
                    for key, value in attestation.items()
                    if key != "public_key"
                }
            )
            attestation["signature"] = attest_key.sign(sign_message).signature.hex()
            attestation["signature_type"] = "canonical_json"

        try:
            self._attest_submission_log().append(time.time())
            resp = self.transport.post("/attest/submit", json=attestation, timeout=30)

            if resp.status_code == 200:
                result = resp.json()
                if result.get("ok"):
                    self.attestation_valid_until = time.time() + ATTESTATION_TTL
                    print(success("  SUCCESS: Attestation accepted!"))
                    if self.fingerprint_passed:
                        print(success("  Fingerprint: PASSED"))
                    else:
                        print(warning("  Fingerprint: FAILED (reduced rewards)"))
                    return True
                else:
                    print(warning("  WARNING: {}".format(result)))
                    return False
            else:
                print(error("  ERROR: HTTP {}: {}".format(resp.status_code, resp.text[:200])))
                self._last_attest_retry_after = _retry_after_from_response(resp)
                return False

        except Exception as e:
            print(error("  ERROR: {}".format(e)))
            return False

    def _attest_submission_log(self):
        """Wall-clock times of recent /attest/submit calls (per instance)."""
        return self.__dict__.setdefault("_attest_submissions", [])

    def _attestation_allowed(self, now=None):
        """Gate every attestation attempt on backoff and the hourly budget."""
        now = time.time() if now is None else now
        if now < self._next_attest_at:
            return False
        recent = [t for t in self._attest_submission_log() if now - t < 3600]
        self._attest_submissions = recent
        if len(recent) >= ATTEST_MAX_PER_HOUR:
            self._next_attest_at = recent[0] + 3600
            print(warning("  Attestation budget ({}/hour) used; next attempt in {}s".format(
                ATTEST_MAX_PER_HOUR, int(self._next_attest_at - now))))
            return False
        return True

    def _record_attest_outcome(self, ok, now=None):
        """Reset backoff on success; otherwise schedule the next attempt."""
        now = time.time() if now is None else now
        if ok:
            self._attest_failures = 0
            self._next_attest_at = 0.0
            return
        self._attest_failures += 1
        delay = min(ATTEST_BACKOFF_MAX, ATTEST_BACKOFF_BASE * (2 ** (self._attest_failures - 1)))
        retry_after = self._last_attest_retry_after
        if retry_after:
            delay = max(delay, min(retry_after, ATTEST_RETRY_AFTER_MAX))
        self._next_attest_at = now + delay
        print(warning("  Attestation failed ({} in a row); next attempt in {}s".format(
            self._attest_failures, int(delay))))

    def try_attest(self, reason=None):
        """Attest if backoff and the hourly budget allow it. Returns True on success."""
        if not self._attestation_allowed():
            return False
        if reason:
            ts = datetime.now().strftime('%H:%M:%S')
            print("[{}] {}".format(ts, reason))
        ok = self.attest()
        self._record_attest_outcome(ok)
        return ok

    def check_eligibility(self):
        """Check lottery eligibility."""
        try:
            resp = self.transport.get(
                "/lottery/eligibility",
                params={"miner_id": self.wallet},
                timeout=10,
            )
            if resp.status_code == 200:
                return resp.json()
            return {"eligible": False, "reason": "HTTP {}".format(resp.status_code)}
        except Exception as e:
            return {"eligible": False, "reason": str(e)}

    def submit_header(self, slot):
        """Submit header for slot."""
        try:
            chain_miner_id = self.wallet
            message = "slot:{}:miner:{}:ts:{}".format(slot, chain_miner_id, int(time.time()))
            message_hex = message.encode().hex()
            if self.signing_key:
                sig_data = self.signing_key.sign(message.encode()).signature.hex()
                pubkey = self.signing_pubkey_hex
            else:
                sig_data = hashlib.sha512(
                    "{}{}".format(message, self.wallet).encode()
                ).hexdigest()
                pubkey = self.wallet

            header_payload = {
                "miner_id": chain_miner_id,
                "header": {
                    "slot": slot,
                    "miner": chain_miner_id,
                    "timestamp": int(time.time())
                },
                "message": message_hex,
                "signature": sig_data,
                "pubkey": pubkey
            }

            resp = self.transport.post(
                "/headers/ingest_signed",
                json=header_payload,
                timeout=15,
            )

            self.shares_submitted += 1

            if resp.status_code == 200:
                result = resp.json()
                if result.get("ok"):
                    self.shares_accepted += 1
                    return True, result
                return False, result
            return False, {"error": "HTTP {}".format(resp.status_code)}

        except Exception as e:
            return False, {"error": str(e)}

    def run(self):
        """Main mining loop with sleep-wake detection."""
        ts = datetime.now().strftime('%H:%M:%S')
        print("\n[{}] Starting miner...".format(ts))

        # Initial attestation (backed off; see try_attest)
        while not self.shutdown_requested and not self.try_attest():
            self.sleep_until_shutdown(max(1.0, self._next_attest_at - time.time()))
        if self.shutdown_requested:
            print("Miner stopped gracefully.")
            return

        last_slot = 0
        status_counter = 0

        while not self.shutdown_requested:
            try:
                # Detect sleep/wake — force re-attest
                if self._detect_sleep_wake():
                    ts = datetime.now().strftime('%H:%M:%S')
                    print("\n[{}] Sleep/wake detected - re-attesting...".format(ts))
                    self.attestation_valid_until = 0

                # Re-attest if expired (subject to backoff / hourly budget)
                if time.time() > self.attestation_valid_until:
                    self.try_attest()

                # Check eligibility
                eligibility = self.check_eligibility()
                slot = eligibility.get("slot", 0)

                if eligibility.get("eligible"):
                    ts = datetime.now().strftime('%H:%M:%S')
                    print("\n[{}] ELIGIBLE for slot {}!".format(ts, slot))

                    if slot != last_slot:
                        ok, result = self.submit_header(slot)
                        if ok:
                            print("  Header ACCEPTED! Slot {}".format(slot))
                        else:
                            print("  Header rejected: {}".format(result))
                        last_slot = slot
                else:
                    reason = eligibility.get("reason", "unknown")
                    if reason == "not_attested":
                        # Only re-attest once our attestation has expired, and
                        # only through the backoff gate. Re-attesting on every
                        # 10 s loop exhausts the node's per-hour limit and
                        # gets the miner 409 REPLAY_ATTACK_BLOCKED.
                        remaining = self.attestation_valid_until - time.time()
                        if remaining <= 0:
                            self.try_attest("Not attested - re-attesting...")
                        elif status_counter == 0:
                            ts = datetime.now().strftime('%H:%M:%S')
                            print("[{}] Node reports not_attested; local attestation valid "
                                  "for {}s more, re-attesting at expiry".format(ts, int(remaining)))

                # Status every ~60 seconds
                status_counter += 1
                if status_counter >= (60 // LOTTERY_CHECK_INTERVAL):
                    ts = datetime.now().strftime('%H:%M:%S')
                    print("[{}] Slot {} | Submitted: {} | Accepted: {}".format(
                        ts, slot, self.shares_submitted, self.shares_accepted
                    ))
                    status_counter = 0

                self.sleep_until_shutdown(LOTTERY_CHECK_INTERVAL)

            except KeyboardInterrupt:
                self.request_shutdown()
                break
            except Exception as e:
                ts = datetime.now().strftime('%H:%M:%S')
                print("[{}] Error: {}".format(ts, e))
                self.sleep_until_shutdown(30)
        print("Miner stopped gracefully. Submitted: {} | Accepted: {}".format(
            self.shares_submitted, self.shares_accepted
        ))


if __name__ == "__main__":
    import argparse

    if requests is None:
        print("[ERROR] {}".format(REQUESTS_IMPORT_ERROR))
        sys.exit(1)

    parser = argparse.ArgumentParser(description="RustChain Mac Miner v{}".format(MINER_VERSION))
    parser.add_argument("--version", "-v", action="version",
                        version="rustchain-mac-miner {}".format(MINER_VERSION))
    parser.add_argument("--miner-id", "-m", help="Custom miner ID")
    parser.add_argument("--wallet", "-w", help="Custom wallet address")
    parser.add_argument("--wallet-file", help="Wallet JSON containing the Ed25519 signing key")
    parser.add_argument("--node", "-n", default=NODE_URL, help="Node URL (default: {})".format(NODE_URL))
    parser.add_argument("--proxy", "-p", default=PROXY_URL,
                        help="HTTP proxy URL for legacy Macs (default: {})".format(PROXY_URL))
    parser.add_argument("--no-proxy", action="store_true",
                        help="Disable proxy fallback (HTTPS only)")
    args = parser.parse_args()

    node = args.node
    proxy = None if args.no_proxy else args.proxy

    miner = MacMiner(
        miner_id=args.miner_id,
        wallet=args.wallet,
        wallet_file=args.wallet_file,
        node_url=node,
        proxy_url=proxy,
    )
    signal.signal(signal.SIGTERM, miner.request_shutdown)
    signal.signal(signal.SIGINT, miner.request_shutdown)
    miner.run()
