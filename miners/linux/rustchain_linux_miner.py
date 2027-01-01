#!/usr/bin/env python3
"""
RustChain Local Miner
With RIP-PoA Hardware Fingerprint Attestation + Serial Binding v2.0
"""
import warnings
# warnings.filterwarnings('ignore', message='Unverified HTTPS request')  # No longer needed — TLS verification enabled

import os, sys, json, time, hashlib, uuid, math, requests, socket, subprocess, platform, statistics, re, logging
from datetime import datetime

# ── Ed25519 signing (GPT-5.4 audit finding #2) ──
# If miner_crypto.py + PyNaCl are available, sign every attestation with
# Ed25519 over the canonical JSON of the full payload, and sign every
# enrollment with the 3-field MAC server expects. Server-side acceptance:
# PR #6426 (canonical-JSON) + the existing 3-field MAC path for enrollment.
# Without signing, miner falls back to legacy sha512 / unsigned — server
# accepts with WARNING but offers no wallet-hijack protection.
try:
    from miner_crypto import (  # noqa: F401
        address_from_pubkey,
        canonical_json,
        generate_keypair,
        get_or_create_keypair,
        sign_payload,
    )
    from miner_crypto import NACL_AVAILABLE
    # miner_crypto imports fine without PyNaCl; only claim crypto when it loaded.
    CRYPTO_AVAILABLE = bool(NACL_AVAILABLE)
except ImportError:
    CRYPTO_AVAILABLE = False
    address_from_pubkey = canonical_json = None
    generate_keypair = get_or_create_keypair = sign_payload = None

# Import fingerprint checks
try:
    from fingerprint_checks import validate_all_checks
    FINGERPRINT_AVAILABLE = True
except ImportError:
    FINGERPRINT_AVAILABLE = False
    print("[WARN] fingerprint_checks.py not found - fingerprint attestation disabled")

# Import Warthog dual-mining sidecar
try:
    from warthog_sidecar import WarthogSidecar
    WARTHOG_AVAILABLE = True
except ImportError:
    WARTHOG_AVAILABLE = False

NODE_URL = "https://rustchain.org"  # Use HTTPS via nginx
BLOCK_TIME = 600  # 10 minutes
NETWORK_RETRY_ATTEMPTS = 3
NETWORK_RETRY_BASE_DELAY = 2

# Attestation retry policy. The node allows 10 fingerprint submissions per
# hardware ID per hour and answers 409 REPLAY_ATTACK_BLOCKED (with
# details.retry_after_seconds) once that is used up. A failed attestation used
# to be retried on every 60 s enroll cycle regardless.
ATTESTATION_TTL = 580            # local re-attest interval (s)
ATTEST_BACKOFF_BASE = 30         # first retry after a failed attestation (s)
ATTEST_BACKOFF_MAX = 900         # cap for exponential backoff (s)
ATTEST_RETRY_AFTER_MAX = 3600    # longest node retry hint we honour (s)
ATTEST_MAX_PER_HOUR = 8          # local budget, below the node's 10/hour
MICRO_UNITS_PER_RTC = 1_000_000

# TLS verification: use pinned cert if available, else system CA bundle
_CERT_PATH = os.path.expanduser("~/.rustchain/node_cert.pem")
TLS_VERIFY = _CERT_PATH if os.path.exists(_CERT_PATH) else True


def _parse_lscpu_model(output):
    for line in output.splitlines():
        key, _, value = line.partition(":")
        if key.strip().lower() == "model name" and value.strip():
            return value.strip()
    return ""


def _parse_free_memory_gb(output):
    for line in output.splitlines():
        parts = line.split()
        if parts and parts[0].lower().rstrip(":") == "mem" and len(parts) > 1:
            try:
                return int(parts[1])
            except ValueError:
                return None
    return None


def _parse_int_output(output):
    try:
        return int(str(output).strip())
    except (TypeError, ValueError):
        return None


def _parse_memory_bytes_to_gb(output):
    memory_bytes = _parse_int_output(output)
    if memory_bytes is None or memory_bytes <= 0:
        return None
    return max(1, round(memory_bytes / (1024 ** 3)))


def _parse_wmic_value(output, key):
    prefix = f"{key}="
    for line in str(output or "").splitlines():
        line = line.strip()
        if line.lower().startswith(prefix.lower()):
            return line[len(prefix):].strip()
    return ""


def _parse_ioreg_serial(output):
    for line in str(output or "").splitlines():
        if "IOPlatformSerialNumber" not in line:
            continue
        _, _, value = line.partition("=")
        serial = value.strip().strip('"')
        if serial and serial.lower() != "none":
            return serial
    return ""


def _linux_miner_platform_warning(system):
    if system in ("Linux", "Darwin"):
        return ""
    system_name = system or "unknown"
    return (
        f"{system_name} is not a primary supported platform for this Linux miner; "
        "hardware probes may be incomplete, so CPU, serial, and fingerprint results "
        "can be degraded. Use a native Linux runtime for reliable attestation."
    )


def _safe_id_part(value):
    slug = re.sub(r"[^a-zA-Z0-9_.:-]+", "-", str(value or "").strip().lower()).strip("-")
    return slug or "unknown"


def _miner_id_from_hw(hw_info):
    arch = _safe_id_part(hw_info.get("arch") or hw_info.get("machine") or "linux")
    hostname = _safe_id_part(hw_info.get("hostname") or socket.gethostname())
    return f"{arch}-{hostname}"


def _finite_float(value):
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _wallet_balance_rtc(data):
    if not isinstance(data, dict):
        return None

    value = _finite_float(data.get("amount_rtc"))
    if value is not None:
        return value

    value = _finite_float(data.get("amount_i64"))
    if value is not None:
        return value / MICRO_UNITS_PER_RTC

    for key in ("balance_rtc", "rtc_balance", "balance", "amount"):
        value = _finite_float(data.get(key))
        if value is not None:
            return value

    for key in ("balance_i64", "balance_urtc"):
        value = _finite_float(data.get(key))
        if value is not None:
            return value / MICRO_UNITS_PER_RTC

    return None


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


def _request_with_network_retry(method, url, action, retries=NETWORK_RETRY_ATTEMPTS,
                                base_delay=NETWORK_RETRY_BASE_DELAY, sleep_func=None,
                                **kwargs):
    """Run an HTTP request with bounded retries for transient network failures."""
    if sleep_func is None:
        sleep_func = time.sleep

    for attempt in range(1, retries + 1):
        try:
            return method(url, **kwargs)
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
            print(
                "[WARN] Cannot connect to bootstrap node while {} "
                "(attempt {}/{}): {}".format(action, attempt, retries, exc)
            )
            if attempt >= retries:
                print("[ERROR] Cannot connect to bootstrap node.")
                print("[ERROR] Check network connectivity and the RustChain node URL, then retry.")
                return None
            delay = base_delay * (2 ** (attempt - 1))
            print("[WARN] Retrying in {}s...".format(delay))
            sleep_func(delay)
        except requests.exceptions.RequestException as exc:
            print("[ERROR] Network request failed while {}: {}".format(action, exc))
            return None
    return None


def data_notice(node_url):
    """What this miner sends. Shown at every start, before anything is sent."""
    return "\n".join([
        "WHAT THIS MINER SENDS",
        "  To {}, about every 10 minutes while it runs:".format(node_url),
        "    - wallet name and miner ID (it contains the computer's name)",
        "    - this computer's name (hostname) and network card (MAC) addresses",
        "    - hardware serial number, or the system's machine ID if there is none",
        "    - processor, cores and memory",
        "    - timing test results, and signs of a virtual machine",
        "    - only if you give a Warthog address: that address and its balance, node and",
        "      pool figures, and whether BzMiner runs. The pool is asked about the address",
        "  The node uses this to give each physical computer one vote.",
        "  Wallet names are public. The node also sees your IP address.",
        "  One test asks 169.254.169.254, the cloud metadata address, whether this",
        "  is a cloud machine.",
        "  When you stop it, it asks for your balance once and sends nothing more.",
    ])


def get_linux_serial():
    """Get hardware serial number for Linux systems"""
    # Try various sources
    serial_sources = [
        "/sys/class/dmi/id/product_serial",
        "/sys/class/dmi/id/board_serial",
        "/sys/class/dmi/id/chassis_serial",
    ]
    for path in serial_sources:
        try:
            with open(path, 'r') as f:
                serial = f.read().strip()
                if serial and serial not in ['', 'None', 'To Be Filled By O.E.M.', 'Default string']:
                    return serial
        except:
            pass

    # Fallback to machine-id (stable across reboots)
    try:
        with open('/etc/machine-id', 'r') as f:
            return f.read().strip()[:16]  # First 16 chars
    except:
        pass

    return None


def get_macos_serial():
    """Get hardware serial number for macOS systems."""
    try:
        result = subprocess.run(
            ["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            serial = _parse_ioreg_serial(result.stdout)
            if serial:
                return serial
    except Exception:
        pass

    return None


def get_hardware_serial(system=None):
    system = system or platform.system()
    if system == "Darwin":
        return get_macos_serial()
    return get_linux_serial()


class LocalMiner:
    # Attestation backoff state. Class-level defaults keep helpers working on
    # instances built without __init__ (tests do this); __init__ sets them too.
    _attest_failures = 0
    _next_attest_at = 0.0
    _last_attest_retry_after = None

    def __init__(self, wallet=None, wart_address=None, wart_pool=None,
                 bzminer_path=None, manage_bzminer=False, verbose=False, show_payload=False,
                 persist_key=True):
        self.node_url = NODE_URL
        self.hw_info = {}
        self.enrolled = False
        self.attestation_valid_until = 0
        self._attest_failures = 0
        self._next_attest_at = 0.0
        self._attest_submissions = []  # wall-clock times of /attest/submit calls
        self._last_attest_retry_after = None
        self.last_entropy = {}
        self.fingerprint_data = {}

        # Ed25519 keypair — generated/loaded once per install. Used to sign
        # /attest/submit (canonical JSON) and /epoch/enroll (3-field MAC).
        # Persisted via miner_crypto.get_or_create_keypair so reinstall
        # preserves identity.
        self.keypair = {}
        self.public_key = ""
        if CRYPTO_AVAILABLE:
            try:
                if persist_key:
                    self.keypair = get_or_create_keypair()
                else:
                    self.keypair = generate_keypair()
                    if verbose:
                        print("[CRYPTO] Using ephemeral keypair for dry-run; not saving miner_key.json")
                self.public_key = self.keypair.get("public_key", "")
            except Exception as e:
                if not persist_key:
                    if verbose:
                        print(f"[WARN] Ed25519 crypto unavailable ({e}); falling back to legacy unsigned mode for dry-run")
                    self.keypair = {}
                    self.public_key = ""
                else:
                    print(f"[ERROR] Ed25519 crypto failed during real execution: {e}")
                    raise
        self.wallet = wallet or (
            address_from_pubkey(self.public_key)
            if self.public_key and address_from_pubkey
            else self._gen_wallet()
        )
        self.fingerprint_passed = False
        self.verbose = verbose
        self.show_payload = show_payload

        # Warthog dual-mining sidecar
        self.warthog = None
        if WARTHOG_AVAILABLE and wart_address:
            self.warthog = WarthogSidecar(
                wart_address=wart_address,
                pool_url=wart_pool,
                bzminer_path=bzminer_path,
                manage_bzminer=manage_bzminer,
            )

        self.serial = get_hardware_serial()
        print("="*70)
        print("RustChain Local Linux Miner")
        print("RIP-PoA Hardware Fingerprint + Serial Binding v2.0")
        if self.warthog:
            print("+ Warthog Dual-Mining Sidecar ACTIVE")
        print("="*70)
        print(f"Node: {self.node_url}")
        print(f"Wallet: {self.wallet}")
        print(f"Serial present: {'yes' if self.serial else 'no'}")
        platform_warning = _linux_miner_platform_warning(platform.system())
        if platform_warning:
            print(f"[WARN] {platform_warning}")
        print("="*70)
        print(data_notice(self.node_url))
        print("="*70)

        # Run initial fingerprint check
        if FINGERPRINT_AVAILABLE:
            self._run_fingerprint_checks()

    def _get(self, path, action, **kwargs):
        return _request_with_network_retry(
            requests.get,
            f"{self.node_url}{path}",
            action,
            **kwargs,
        )

    def _post(self, path, action, **kwargs):
        return _request_with_network_retry(
            requests.post,
            f"{self.node_url}{path}",
            action,
            **kwargs,
        )

    def check_node_connectivity(self):
        """Verify the configured RustChain node is reachable before mining."""
        resp = self._get("/health", "checking bootstrap connectivity", timeout=10, verify=TLS_VERIFY)
        if resp is None:
            return False
        if resp.status_code != 200:
            print(f"[ERROR] Bootstrap node health check failed: HTTP {resp.status_code}")
            return False
        return True

    def _run_fingerprint_checks(self):
        """Run 6 hardware fingerprint checks for RIP-PoA"""
        print("\n[FINGERPRINT] Running 6 hardware fingerprint checks...")
        try:
            passed, results = validate_all_checks()
            self.fingerprint_passed = passed
            self.fingerprint_data = {"checks": results, "all_passed": passed}
            if passed:
                print("[FINGERPRINT] All checks PASSED - eligible for full rewards")
            else:
                failed = [k for k, v in results.items() if not v.get("passed")]
                print(f"[FINGERPRINT] FAILED checks: {failed}")
                print("[FINGERPRINT] WARNING: May receive reduced/zero rewards")
        except Exception as e:
            print(f"[FINGERPRINT] Error running checks: {e}")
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
                print(f"[FINGERPRINT] Transient failure {sorted(failed)}; retrying ({attempt}/{attempts})")

    def _gen_wallet(self):
        data = f"linux-miner-{platform.machine()}-{uuid.uuid4().hex}-{time.time()}"
        return hashlib.sha256(data.encode()).hexdigest()[:38] + "RTC"

    def _miner_id(self):
        return _miner_id_from_hw(self.hw_info)

    def _run_cmd(self, args):
        try:
            return subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, timeout=10).stdout.strip()
        except:
            return ""

    def _get_mac_addresses(self):
        """Return list of real MAC addresses present on the system."""
        macs = []
        if platform.system() == "Darwin":
            try:
                output = subprocess.run(
                    ["networksetup", "-listallhardwareports"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=5,
                ).stdout.splitlines()
                current_port = ""
                stable_ports = {"ethernet", "wi-fi", "wifi"}
                for line in output:
                    if line.startswith("Hardware Port:"):
                        current_port = line.split(":", 1)[1].strip().lower()
                    elif line.startswith("Ethernet Address:") and current_port in stable_ports:
                        mac = line.split(":", 1)[1].strip().lower()
                        if mac and mac != "00:00:00:00:00:00" and mac not in macs:
                            macs.append(mac)
                if macs:
                    return macs[:3]
            except Exception:
                pass

        # Try `ip -o link`
        # Virtual interface prefixes that should be filtered out
        _VIRT_PREFIXES = ("docker", "br-", "veth", "tailscale", "ts-", "virbr",
                          "vnet", "tun", "tap", "wg", "bond", "dummy", "lo")
        try:
            output = subprocess.run(
                ["ip", "-o", "link"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=5,
            ).stdout.splitlines()
            for line in output:
                m = re.search(r"^\d+:\s+(\S+?):", line)
                if m:
                    iface = m.group(1)
                    if any(iface.startswith(p) for p in _VIRT_PREFIXES):
                        continue
                m = re.search(r"link/(?:ether|loopback)\s+([0-9a-f:]{17})", line, re.IGNORECASE)
                if m:
                    mac = m.group(1).lower()
                    if mac != "00:00:00:00:00:00":
                        macs.append(mac)
        except Exception:
            pass

        # Fallback to ifconfig
        if not macs:
            _VIRT_PREFIXES = ("docker", "br-", "veth", "tailscale", "ts-",
                              "virbr", "vnet", "tun", "tap", "wg", "bond",
                              "dummy", "lo")
            try:
                output = subprocess.run(
                    ["ifconfig", "-a"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=5,
                ).stdout.splitlines()
                current_iface = ""
                for line in output:
                    m = re.match(r"^(\S+?):", line)
                    if m:
                        current_iface = m.group(1).lower()
                        if any(current_iface.startswith(p) for p in _VIRT_PREFIXES):
                            current_iface = ""
                        continue
                    if current_iface:
                        m = re.search(r"(?:ether|HWaddr)\s+([0-9a-f:]{17})", line, re.IGNORECASE)
                        if m:
                            mac = m.group(1).lower()
                            if mac != "00:00:00:00:00:00" and mac not in macs:
                                macs.append(mac)
            except Exception:
                pass

        return (macs[:3] if macs else ["00:00:00:00:00:01"])

    def _collect_entropy(self, cycles: int = 48, inner_loop: int = 25000):
        """
        Collect simple timing entropy by measuring tight CPU loops.
        Returns summary statistics the node can score.
        """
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

    def _get_hw_info(self):
        """Collect hardware info"""
        system = platform.system()
        machine = platform.machine().lower()
        hw = {
            "platform": system,
            "machine": platform.machine(),
            "hostname": socket.gethostname(),
            "family": "x86",
            "arch": "modern",  # Less than 10 years old
            "serial": get_hardware_serial(system),  # Hardware serial for v2 binding
            "probe_warning": _linux_miner_platform_warning(system)
        }

        # Detect architecture family from platform.machine() FIRST
        # Non-x86 devices must report their real architecture
        if machine in ('aarch64', 'arm64'):
            hw["family"] = "ARM"
            hw["arch"] = "aarch64"
        elif machine in ('armv7l', 'armv6l', 'armhf', 'arm'):
            hw["family"] = "ARM"
            hw["arch"] = "armv7"
        elif machine in ('ppc', 'ppc64', 'ppc64le', 'powerpc', 'powerpc64'):
            hw["family"] = "PowerPC"
            hw["arch"] = "powerpc"
        elif machine in ('sparc', 'sparc64', 'sun4u', 'sun4v'):
            hw["family"] = "SPARC"
            hw["arch"] = "sparc"
        elif machine in ('mips', 'mips64', 'mipsel', 'mips64el'):
            hw["family"] = "MIPS"
            hw["arch"] = "mips"
        elif machine in ('riscv64', 'riscv32', 'riscv'):
            hw["family"] = "RISC-V"
            hw["arch"] = "riscv"
        elif machine in ('m68k',):
            hw["family"] = "M68K"
            hw["arch"] = "68000"
        elif machine in ('ia64',):
            hw["family"] = "IA-64"
            hw["arch"] = "itanium"
        elif machine in ('s390', 's390x'):
            hw["family"] = "S390"
            hw["arch"] = "s390"
        elif machine.startswith('sh'):
            hw["family"] = "SuperH"
            hw["arch"] = machine

        # Get CPU
        if system == "Darwin":
            cpu = (self._run_cmd(["sysctl", "-n", "machdep.cpu.brand_string"]) or "").strip()
        elif system == "Windows":
            cpu = (
                _parse_wmic_value(self._run_cmd(["wmic", "cpu", "get", "Name", "/value"]), "Name")
                or platform.processor()
                or ""
            ).strip()
        else:
            cpu = _parse_lscpu_model(self._run_cmd(["lscpu"]))
        hw["cpu"] = cpu or "Unknown"

        # Get cores
        if system == "Darwin":
            cores = _parse_int_output(self._run_cmd(["sysctl", "-n", "hw.ncpu"]))
        elif system == "Windows":
            cores = _parse_int_output(
                _parse_wmic_value(
                    self._run_cmd(["wmic", "cpu", "get", "NumberOfLogicalProcessors", "/value"]),
                    "NumberOfLogicalProcessors",
                )
            )
        else:
            cores = _parse_int_output(self._run_cmd(["nproc"]))
        hw["cores"] = cores or os.cpu_count() or 1

        # Get memory
        if system == "Darwin":
            mem = _parse_memory_bytes_to_gb(self._run_cmd(["sysctl", "-n", "hw.memsize"]))
        elif system == "Windows":
            mem = _parse_memory_bytes_to_gb(
                _parse_wmic_value(
                    self._run_cmd(["wmic", "computersystem", "get", "TotalPhysicalMemory", "/value"]),
                    "TotalPhysicalMemory",
                )
            )
        else:
            mem = _parse_free_memory_gb(self._run_cmd(["free", "-g"]))
        hw["memory_gb"] = mem if mem is not None else 32

        # Get MACs (ensures PoA signal uses real hardware data)
        macs = self._get_mac_addresses()
        hw["macs"] = macs
        hw["mac"] = macs[0]

        self.hw_info = hw
        return hw

    def attest(self):
        """Hardware attestation"""
        print(f"\n🔐 [{datetime.now().strftime('%H:%M:%S')}] Attesting...")
        self._last_attest_retry_after = None

        self._get_hw_info()

        try:
            # Get challenge (verify=TLS_VERIFY for self-signed certs)
            resp = self._post(
                "/attest/challenge",
                "requesting attestation challenge",
                json={},
                timeout=10,
                verify=TLS_VERIFY,
            )
            if resp is None:
                return False
            if resp.status_code != 200:
                print(f"❌ Challenge failed: {resp.status_code}")
                self._last_attest_retry_after = _retry_after_from_response(resp)
                return False

            challenge = resp.json()
            nonce = challenge.get("nonce")
            print(f"✅ Got challenge nonce")

        except Exception as e:
            print(f"❌ Challenge error: {e}")
            return False

        # Collect entropy just before signing the report
        entropy = self._collect_entropy()
        self.last_entropy = entropy

        # Measure fresh for every attestation; reusing the startup result
        # looked like a frozen profile to the node's temporal consistency check.
        if FINGERPRINT_AVAILABLE:
            self._refresh_fingerprint_checks()

        # Submit attestation with fingerprint data
        attestation = {
            "miner": self.wallet,
            "miner_id": self._miner_id(),
            "nonce": nonce,
            "report": {
                "nonce": nonce,
                "commitment": hashlib.sha256(
                    (nonce + self.wallet + json.dumps(entropy, sort_keys=True)).encode()
                ).hexdigest(),
                "derived": entropy,
                "entropy_score": entropy.get("variance_ns", 0.0)
            },
            "device": {
                "family": self.hw_info["family"],
                "arch": self.hw_info["arch"],
                "model": self.hw_info.get("cpu", "Unknown"),
                "cpu": self.hw_info["cpu"],
                "cores": self.hw_info["cores"],
                "memory_gb": self.hw_info["memory_gb"],
                "serial": self.hw_info.get("serial"),  # Hardware serial for v2 binding
                "machine": self.hw_info.get("machine", platform.machine()),
            },
            "signals": {
                "macs": self.hw_info.get("macs", [self.hw_info["mac"]]),
                "hostname": self.hw_info["hostname"]
            },
            # RIP-PoA hardware fingerprint attestation
            "fingerprint": self.fingerprint_data,
            # Warthog dual-mining proof (None if sidecar not active)
            "warthog": self.warthog.collect_proof() if self.warthog else None
        }

        # ── Ed25519 signature ──
        # Sign the exact canonical JSON payload before adding signature fields.
        # The full-payload binding is required before hardware measurements can
        # affect vintage reward weight.
        if CRYPTO_AVAILABLE and self.keypair:
            try:
                attestation["signature"] = sign_payload(
                    canonical_json(attestation), self.keypair["private_key"]
                )
                attestation["public_key"] = self.public_key
                attestation["signature_type"] = "canonical_json"
            except Exception as exc:
                logging.warning(
                    "attestation signing failed; falling through unsigned: %s", exc
                )

        try:
            self._attest_submission_log().append(time.time())
            resp = self._post(
                "/attest/submit",
                "submitting attestation",
                json=attestation,
                timeout=30,
                verify=TLS_VERIFY,
            )
            if resp is None:
                return False

            if resp.status_code == 200:
                result = resp.json()
                if result.get("ok"):
                    self.attestation_valid_until = time.time() + ATTESTATION_TTL
                    print(f"[PASS] Attestation accepted!")
                    print(f"   CPU: {self.hw_info['cpu']}")
                    print(f"   Arch: {self.hw_info.get('machine', 'x86_64')}/{self.hw_info.get('arch', 'modern')}")

                    # Show fingerprint status with details
                    if self.fingerprint_passed:
                        print(f"   Fingerprint: PASSED")
                    else:
                        print(f"   Fingerprint: FAILED")
                        # Extract failure reasons from fingerprint_data
                        if self.fingerprint_data:
                            checks = self.fingerprint_data.get("checks", {})
                            failed_checks = []
                            for name, check in checks.items():
                                if not check.get("passed", True):
                                    reason = check.get("data", {})
                                    if name == "anti_emulation":
                                        vm_indicators = reason.get("vm_indicators", [])
                                        failed_checks.append(f"VM/Container detected: {vm_indicators}")
                                    else:
                                        failed_checks.append(f"{name}: {reason}")
                            if failed_checks:
                                for fc in failed_checks[:3]:  # Show up to 3 reasons
                                    print(f"      -> {fc}")
                        print(f"   [!] WARNING: VMs/containers receive minimal rewards (1 billionth of real hardware)")
                    return True
                else:
                    print(f"❌ Rejected: {result}")
            else:
                print(f"❌ HTTP {resp.status_code}: {resp.text[:200]}")
                self._last_attest_retry_after = _retry_after_from_response(resp)

        except Exception as e:
            print(f"❌ Error: {e}")

        return False

    def _attest_submission_log(self):
        """Wall-clock times of recent /attest/submit calls (per instance)."""
        return self.__dict__.setdefault("_attest_submissions", [])

    def _attestation_allowed(self, now=None):
        """Gate every attestation attempt on backoff and the hourly budget."""
        now = time.time() if now is None else now
        if now < self._next_attest_at:
            print(f"⏳ Attestation backoff: next attempt in {int(self._next_attest_at - now)}s")
            return False
        recent = [t for t in self._attest_submission_log() if now - t < 3600]
        self._attest_submissions = recent
        if len(recent) >= ATTEST_MAX_PER_HOUR:
            self._next_attest_at = recent[0] + 3600
            print(f"⏳ Attestation budget ({ATTEST_MAX_PER_HOUR}/hour) used; "
                  f"next attempt in {int(self._next_attest_at - now)}s")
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
        print(f"⏳ Attestation failed ({self._attest_failures} in a row); next attempt in {int(delay)}s")

    def try_attest(self):
        """Attest if backoff and the hourly budget allow it. Returns True on success."""
        if not self._attestation_allowed():
            return False
        ok = self.attest()
        self._record_attest_outcome(ok)
        return ok

    def enroll(self):
        """Enroll in epoch"""
        if time.time() >= self.attestation_valid_until:
            print(f"📝 Attestation expired, re-attesting...")
            if not self.try_attest():
                return False

        print(f"\n📝 [{datetime.now().strftime('%H:%M:%S')}] Enrolling...")

        # Fetch current epoch so we can sign the enrollment. Server expects
        # 3-field MAC (miner_pubkey|miner_id|epoch) verified against the
        # SAME Ed25519 key used during attestation (cross-checked via
        # signing_pubkey column in miner_attest_recent). Race with epoch
        # rollover is mild — server returns invalid_enrollment_signature on
        # mismatch and the miner retries on next cycle.
        current_epoch = None
        try:
            ep_resp = requests.get(
                f"{self.node_url}/epoch", timeout=10, verify=TLS_VERIFY
            )
            if ep_resp.ok:
                current_epoch = ep_resp.json().get("epoch")
        except Exception:
            pass

        miner_id = self._miner_id()
        payload = {
            "miner_pubkey": self.wallet,
            "miner_id": miner_id,
            "device": {
                "family": self.hw_info["family"],
                "arch": self.hw_info["arch"]
            },
            # Include the hardware fingerprint in the enrollment too. The node's
            # per-epoch rotating-check (evaluate_rotating_fingerprint_checks)
            # reads the fingerprint from the ENROLL body; without it active_ratio
            # is 0 and the enrolled weight collapses to 0 even for real hardware
            # that already passed attestation. (Node aliases simd_identity ->
            # simd_bias itself, so no client-side rename is needed.)
            "fingerprint": self.fingerprint_data
        }

        # Ed25519-sign the enrollment if we have a keypair AND a fresh epoch.
        if CRYPTO_AVAILABLE and self.keypair and current_epoch is not None:
            enroll_message = f"{self.wallet}|{miner_id}|{current_epoch}"
            try:
                payload["signature"] = sign_payload(
                    enroll_message.encode(), self.keypair["private_key"]
                )
                payload["public_key"] = self.public_key
            except Exception:
                pass  # Best-effort; server still accepts unsigned with warning

        try:
            resp = self._post(
                "/epoch/enroll",
                "enrolling miner",
                json=payload,
                timeout=30,
                verify=TLS_VERIFY,
            )
            if resp is None:
                return False

            if resp.status_code == 200:
                result = resp.json()
                if result.get("ok"):
                    self.enrolled = True
                    weight = result.get('weight', 1.0)
                    hw_weight = result.get('hw_weight', weight)
                    fingerprint_failed = result.get('fingerprint_failed', False)

                    print(f"[OK] Enrolled!")
                    print(f"   Epoch: {result.get('epoch')}")
                    print(f"   Weight: {weight}x")

                    # Warning for VM/container users (they still earn, just very little)
                    if fingerprint_failed or weight < 0.001:
                        print("")
                        print("=" * 60)
                        print("[!] VM/CONTAINER DETECTED - MINIMAL REWARDS")
                        print("=" * 60)
                        print("   Your fingerprint check failed, indicating you are")
                        print("   running in a virtual machine or container.")
                        print("")
                        print("   Hardware weight would be: {:.1f}x".format(hw_weight))
                        print("   Actual weight assigned:   {:.9f}x".format(weight))
                        print("")
                        print("   VMs/containers CAN mine, but earn ~1 billionth")
                        print("   of what real hardware earns per epoch.")
                        print("   Run on real hardware for meaningful rewards.")
                        print("=" * 60)
                        print("")

                    return True
                else:
                    print(f"❌ Failed: {result}")
            else:
                error_data = resp.json() if resp.headers.get('content-type') == 'application/json' else {}
                print(f"❌ HTTP {resp.status_code}: {error_data.get('error', resp.text[:200])}")

        except Exception as e:
            print(f"❌ Error: {e}")

        return False

    def check_balance(self):
        """Check balance"""
        try:
            resp = self._get(
                "/wallet/balance",
                "checking wallet balance",
                params={"miner_id": self.wallet},
                timeout=10,
                verify=TLS_VERIFY,
            )
            if resp is None:
                return 0
            if resp.status_code == 200:
                result = resp.json()
                balance = _wallet_balance_rtc(result)
                if balance is None:
                    print("[WARN] Invalid wallet balance response")
                    return 0
                print(f"\n💰 Balance: {balance} RTC")
                return balance
        except Exception as e:
            print(f"[WARN] Balance check failed: {e}")
        return 0


    def dry_run(self):
        """Preview miner setup without attesting/enrolling/mining."""
        print("\n[DRY-RUN] RustChain Linux Miner preflight")
        print("[DRY-RUN] No mining or network state will be modified")

        if self.verbose:
            print("[DRY-RUN] Verbose mode: ON")
            print(f"[DRY-RUN] Node URL: {self.node_url}")
            print(f"[DRY-RUN] API endpoint: {self.node_url}/health")
            print(f"[DRY-RUN] TLS verify: {True}")

        self._get_hw_info()
        if self.hw_info.get("probe_warning"):
            print(f"[DRY-RUN] Platform warning: {self.hw_info['probe_warning']}")
        print(f"[DRY-RUN] Node URL: {self.node_url}")
        print(f"[DRY-RUN] Wallet: {self.wallet}")
        print(f"[DRY-RUN] Hostname: {self.hw_info.get('hostname')}")
        print(f"[DRY-RUN] CPU: {self.hw_info.get('cpu')}")
        print(f"[DRY-RUN] Cores: {self.hw_info.get('cores')}")
        print(f"[DRY-RUN] Memory(GB): {self.hw_info.get('memory_gb')}")
        print(f"[DRY-RUN] MAC count: {len(self.hw_info.get('macs', []))}")
        print(f"[DRY-RUN] Serial present: {'yes' if self.hw_info.get('serial') else 'no'}")

        if FINGERPRINT_AVAILABLE:
            if not self.fingerprint_data:
                self._run_fingerprint_checks()
            print(f"[DRY-RUN] Fingerprint checks available: yes")
            print(f"[DRY-RUN] Fingerprint pass status: {self.fingerprint_passed}")
        else:
            print("[DRY-RUN] Fingerprint checks available: no")

        # Optional health probe (read-only)
        try:
            url = f"{self.node_url}/health"
            if self.verbose:
                print(f"[DRY-RUN] GET {url}")
                print(f"[DRY-RUN] Headers: {{'User-Agent': 'RustChain-Miner/2.2.1'}}")
            r = self._get("/health", "running dry-run health probe", timeout=8, verify=TLS_VERIFY)
            if r is None:
                return True
            print(f"[DRY-RUN] Health probe: HTTP {r.status_code}")
            if self.verbose:
                print(f"[DRY-RUN] Response headers: {dict(r.headers)}")
            if r.ok:
                data = r.json()
                print(f"[DRY-RUN] Node version: {data.get('version', 'n/a')}")
                if self.show_payload:
                    import json
                    print(f"[DRY-RUN] Response body: {json.dumps(data, indent=2)}")
        except Exception as e:
            print(f"[DRY-RUN] Health probe failed: {e}")
            if self.verbose:
                import traceback
                traceback.print_exc()

        print("[DRY-RUN] Next real steps would be: attest -> enroll -> mine loop")
        return True

    def mine(self):
        """Start mining"""
        print(f"\n⛏️  Starting mining...")
        print(f"Block time: {BLOCK_TIME//60} minutes")
        print(f"Press Ctrl+C to stop\n")

        if not self.check_node_connectivity():
            print("[ERROR] Miner startup aborted before mining began.")
            return 1

        # Save wallet
        with open("/tmp/local_miner_wallet.txt", "w") as f:
            f.write(self.wallet)
        print(f"💾 Wallet saved to: /tmp/local_miner_wallet.txt\n")

        cycle = 0

        try:
            while True:
                cycle += 1
                print(f"\n{'='*70}")
                print(f"Cycle #{cycle} - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
                print(f"{'='*70}")

                if self.enroll():
                    print(f"⏳ Mining for {BLOCK_TIME//60} minutes...")

                    for i in range(BLOCK_TIME // 30):
                        time.sleep(30)
                        elapsed = (i + 1) * 30
                        remaining = BLOCK_TIME - elapsed
                        print(f"   ⏱️  {elapsed}s elapsed, {remaining}s remaining...")

                    self.check_balance()

                else:
                    print("❌ Enrollment failed. Retrying in 60s...")
                    time.sleep(60)

        except KeyboardInterrupt:
            print(f"\n\n⛔ Mining stopped")
            print(f"   Wallet: {self.wallet}")
            self.check_balance()
            return 0

def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description="RustChain Miner with optional Warthog dual-mining")
    parser.add_argument("--version", "-v", action="version", version="RustChain Miner v2.2.1-rip200")
    parser.add_argument("--wallet", help="Wallet address")
    # Warthog dual-mining options
    parser.add_argument("--wart-address", help="Warthog wallet address (wart1q...) to enable dual-mining")
    parser.add_argument("--wart-pool", help="Warthog mining pool API URL")
    parser.add_argument("--bzminer-path", help="Path to BzMiner binary")
    parser.add_argument("--manage-bzminer", action="store_true", help="Auto-start/stop BzMiner")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run preflight checks only; print hardware fingerprint info; do not start mining",
    )
    parser.add_argument("--verbose", action="store_true", help="Enable verbose output showing API endpoints, headers, and response details")
    parser.add_argument("--show-payload", action="store_true", help="Show request payload in dry-run mode")
    args = parser.parse_args(argv)

    miner = LocalMiner(
        wallet=args.wallet,
        wart_address=args.wart_address,
        wart_pool=args.wart_pool,
        bzminer_path=args.bzminer_path,
        manage_bzminer=args.manage_bzminer,
        verbose=args.verbose,
        show_payload=args.show_payload,
        persist_key=not args.dry_run,
    )
    if args.dry_run:
        result = miner.dry_run()
    else:
        result = miner.mine()

    return 0 if result in (None, True) else int(result)


if __name__ == "__main__":
    sys.exit(main())
