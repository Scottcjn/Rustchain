#!/usr/bin/env python3
"""
RIP-PoA Hardware Fingerprint Validation
========================================
Core Fingerprint Checks for RTC Reward Approval
ALL MUST PASS for antiquity multiplier rewards

Checks:
1. Clock-Skew & Oscillator Drift
2. Cache Timing Fingerprint
3. SIMD Unit Identity
4. Thermal Drift Entropy
5. Instruction Path Jitter
6. Device-Age Oracle Fields (Historicity Attestation)
7. Anti-Emulation Behavioral Checks
8. ROM Fingerprint (retro platforms only; optional)
"""

import hashlib
import os
import platform
import statistics
import subprocess
import sys
import time
from typing import Dict, List, Optional, Tuple

# Import ROM fingerprint database if available
try:
    from rom_fingerprint_db import (
        identify_rom,
        is_known_emulator_rom,
        compute_file_hash,
        detect_platform_roms,
        get_real_hardware_rom_signature,
    )
    ROM_DB_AVAILABLE = True
except ImportError:
    ROM_DB_AVAILABLE = False

def check_clock_drift(samples: int = 200) -> Tuple[bool, Dict]:
    """Check 1: Clock-Skew & Oscillator Drift"""
    intervals = []
    reference_ops = 5000

    for i in range(samples):
        data = "drift_{}".format(i).encode()
        start = time.perf_counter_ns()
        for _ in range(reference_ops):
            hashlib.sha256(data).digest()
        elapsed = time.perf_counter_ns() - start
        intervals.append(elapsed)
        if i % 50 == 0:
            time.sleep(0.001)

    mean_ns = statistics.mean(intervals)
    stdev_ns = statistics.stdev(intervals)
    cv = stdev_ns / mean_ns if mean_ns > 0 else 0

    drift_pairs = [intervals[i] - intervals[i-1] for i in range(1, len(intervals))]
    drift_stdev = statistics.stdev(drift_pairs) if len(drift_pairs) > 1 else 0

    data = {
        "mean_ns": int(mean_ns),
        "stdev_ns": int(stdev_ns),
        "cv": round(cv, 6),
        "drift_stdev": int(drift_stdev),
    }

    valid = True
    if cv < 0.0001:
        valid = False
        data["fail_reason"] = "synthetic_timing"
    elif drift_stdev == 0:
        valid = False
        data["fail_reason"] = "no_drift"

    return valid, data


def check_cache_timing(iterations: int = 100) -> Tuple[bool, Dict]:
    """Check 2: Cache Timing Fingerprint (L1/L2/L3 Latency)"""
    l1_size = 8 * 1024
    l2_size = 128 * 1024
    l3_size = 4 * 1024 * 1024

    def measure_access_time(buffer_size: int, accesses: int = 1000) -> float:
        buf = bytearray(buffer_size)
        for i in range(0, buffer_size, 64):
            buf[i] = i % 256
        start = time.perf_counter_ns()
        for i in range(accesses):
            _ = buf[(i * 64) % buffer_size]
        elapsed = time.perf_counter_ns() - start
        return elapsed / accesses

    l1_times = [measure_access_time(l1_size) for _ in range(iterations)]
    l2_times = [measure_access_time(l2_size) for _ in range(iterations)]
    l3_times = [measure_access_time(l3_size) for _ in range(iterations)]

    l1_avg = statistics.mean(l1_times)
    l2_avg = statistics.mean(l2_times)
    l3_avg = statistics.mean(l3_times)

    l2_l1_ratio = l2_avg / l1_avg if l1_avg > 0 else 0
    l3_l2_ratio = l3_avg / l2_avg if l2_avg > 0 else 0

    data = {
        "l1_ns": round(l1_avg, 2),
        "l2_ns": round(l2_avg, 2),
        "l3_ns": round(l3_avg, 2),
        "l2_l1_ratio": round(l2_l1_ratio, 3),
        "l3_l2_ratio": round(l3_l2_ratio, 3),
    }

    valid = True
    if l2_l1_ratio < 1.01 and l3_l2_ratio < 1.01:
        valid = False
        data["fail_reason"] = "no_cache_hierarchy"
    elif l1_avg == 0 or l2_avg == 0 or l3_avg == 0:
        valid = False
        data["fail_reason"] = "zero_latency"

    return valid, data


def check_simd_identity() -> Tuple[bool, Dict]:
    """Check 3: SIMD Unit Identity (SSE/AVX/AltiVec/NEON)"""
    flags = []
    arch = platform.machine().lower()

    try:
        with open("/proc/cpuinfo", "r") as f:
            for line in f:
                if "flags" in line.lower() or "features" in line.lower():
                    parts = line.split(":")
                    if len(parts) > 1:
                        flags = parts[1].strip().split()
                        break
    except Exception:
        pass

    if not flags and platform.system() != "Windows":
        try:
            result = subprocess.run(
                ["sysctl", "-a"],
                capture_output=True, text=True, timeout=5
            )
            for line in result.stdout.split("\n"):
                if "feature" in line.lower() or "altivec" in line.lower():
                    flags.append(line.split(":")[-1].strip())
        except Exception:
            pass

    # Windows: /proc/cpuinfo and sysctl are absent. Get the same SIMD signal
    # from the kernel (IsProcessorFeaturePresent) — a real, non-editable source.
    if not flags and platform.system() == "Windows":
        flags = _windows_simd_flags()
        if not flags and arch in ("amd64", "x86_64", "x86"):
            # Any 64-bit x86 Windows CPU guarantees an SSE/SSE2 baseline; record
            # it so the check still reflects real capability if the kernel query
            # was unavailable (e.g. locked-down process token).
            flags = ["sse", "sse2"]

    has_sse = any("sse" in f.lower() for f in flags)
    has_avx = any("avx" in f.lower() for f in flags)
    has_altivec = any("altivec" in f.lower() for f in flags) or "ppc" in arch
    has_neon = any("neon" in f.lower() for f in flags) or "arm" in arch

    data = {
        "arch": arch,
        "simd_flags_count": len(flags),
        "has_sse": has_sse,
        "has_avx": has_avx,
        "has_altivec": has_altivec,
        "has_neon": has_neon,
        "sample_flags": flags[:10] if flags else [],
    }

    valid = has_sse or has_avx or has_altivec or has_neon or len(flags) > 0
    if not valid:
        data["fail_reason"] = "no_simd_detected"

    return valid, data


def check_thermal_drift(samples: int = 50) -> Tuple[bool, Dict]:
    """Check 4: Thermal Drift Entropy"""
    cold_times = []
    for i in range(samples):
        start = time.perf_counter_ns()
        for _ in range(10000):
            hashlib.sha256("cold_{}".format(i).encode()).digest()
        cold_times.append(time.perf_counter_ns() - start)

    for _ in range(100):
        for __ in range(50000):
            hashlib.sha256(b"warmup").digest()

    hot_times = []
    for i in range(samples):
        start = time.perf_counter_ns()
        for _ in range(10000):
            hashlib.sha256("hot_{}".format(i).encode()).digest()
        hot_times.append(time.perf_counter_ns() - start)

    cold_avg = statistics.mean(cold_times)
    hot_avg = statistics.mean(hot_times)
    cold_stdev = statistics.stdev(cold_times)
    hot_stdev = statistics.stdev(hot_times)
    drift_ratio = hot_avg / cold_avg if cold_avg > 0 else 0

    data = {
        "cold_avg_ns": int(cold_avg),
        "hot_avg_ns": int(hot_avg),
        "cold_stdev": int(cold_stdev),
        "hot_stdev": int(hot_stdev),
        "drift_ratio": round(drift_ratio, 4),
    }

    valid = True
    if cold_stdev == 0 and hot_stdev == 0:
        valid = False
        data["fail_reason"] = "no_thermal_variance"

    return valid, data


def check_instruction_jitter(samples: int = 100) -> Tuple[bool, Dict]:
    """Check 5: Instruction Path Jitter"""
    def measure_int_ops(count: int = 10000) -> float:
        start = time.perf_counter_ns()
        x = 1
        for i in range(count):
            x = (x * 7 + 13) % 65537
        return time.perf_counter_ns() - start

    def measure_fp_ops(count: int = 10000) -> float:
        start = time.perf_counter_ns()
        x = 1.5
        for i in range(count):
            x = (x * 1.414 + 0.5) % 1000.0
        return time.perf_counter_ns() - start

    def measure_branch_ops(count: int = 10000) -> float:
        start = time.perf_counter_ns()
        x = 0
        for i in range(count):
            if i % 2 == 0:
                x += 1
            else:
                x -= 1
        return time.perf_counter_ns() - start

    int_times = [measure_int_ops() for _ in range(samples)]
    fp_times = [measure_fp_ops() for _ in range(samples)]
    branch_times = [measure_branch_ops() for _ in range(samples)]

    int_avg = statistics.mean(int_times)
    fp_avg = statistics.mean(fp_times)
    branch_avg = statistics.mean(branch_times)

    int_stdev = statistics.stdev(int_times)
    fp_stdev = statistics.stdev(fp_times)
    branch_stdev = statistics.stdev(branch_times)

    data = {
        "int_avg_ns": int(int_avg),
        "fp_avg_ns": int(fp_avg),
        "branch_avg_ns": int(branch_avg),
        "int_stdev": int(int_stdev),
        "fp_stdev": int(fp_stdev),
        "branch_stdev": int(branch_stdev),
    }

    valid = True
    if int_stdev == 0 and fp_stdev == 0 and branch_stdev == 0:
        valid = False
        data["fail_reason"] = "no_jitter"

    return valid, data


def _read_text_file(path: str, max_bytes: int = 1024 * 64) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read(max_bytes)
    except Exception:
        return None


def _run_cmd(args: List[str], timeout_s: int = 5) -> Optional[str]:
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout_s)
        if result.returncode != 0:
            return None
        return result.stdout.strip()
    except Exception:
        return None


def _windows_registry_value(subkey_path: str, value_name: str):
    """
    Read a single value from HKEY_LOCAL_MACHINE. Windows only.
    winreg is imported lazily so this module still loads on Linux/macOS.
    Returns the raw value (str / int / list) or None.
    """
    try:
        import winreg  # noqa: WPS433 (lazy, Windows-only)
    except Exception:
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, subkey_path) as key:
            val, _ = winreg.QueryValueEx(key, value_name)
            return val
    except Exception:
        return None


def _windows_cpu_identity() -> Dict[str, str]:
    """
    Read real CPU identity from the Windows registry (populated by the kernel
    at boot from CPUID, not user-writable in normal operation).

    Key: HKLM\\HARDWARE\\DESCRIPTION\\System\\CentralProcessor\\0
      ProcessorNameString -> "AMD Ryzen 7 7700X 8-Core Processor"
      Identifier          -> "AMD64 Family 25 Model 97 Stepping 2"
      VendorIdentifier    -> "AuthenticAMD"
    """
    import re

    base = r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
    out: Dict[str, str] = {}

    name = _windows_registry_value(base, "ProcessorNameString")
    ident = _windows_registry_value(base, "Identifier")
    vendor = _windows_registry_value(base, "VendorIdentifier")

    if name:
        out["cpu_model"] = str(name).strip()
    if ident:
        ident_s = str(ident).strip()
        out["identifier"] = ident_s
        mf = re.search(r"Family\s+(\d+)", ident_s)
        mm = re.search(r"Model\s+(\d+)", ident_s)
        ms = re.search(r"Stepping\s+(\d+)", ident_s)
        if mf:
            out["cpu_family"] = mf.group(1)
        if mm:
            out["model"] = mm.group(1)
        if ms:
            out["stepping"] = ms.group(1)
    if vendor:
        out["vendor"] = str(vendor).strip()

    return out


def _windows_simd_flags() -> List[str]:
    """
    Detect SIMD features on Windows via the kernel's IsProcessorFeaturePresent().
    This queries the OS/CPU directly (not a string a miner can edit), so it is a
    trustworthy hardware signal analogous to /proc/cpuinfo flags on Linux.

    PF_* constants: https://learn.microsoft.com/windows/win32/api/processthreadsapi/nf-processthreadsapi-isprocessorfeaturepresent
    """
    flags: List[str] = []
    try:
        import ctypes  # stdlib

        k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        pf_map = {
            6: "sse",       # PF_XMMI_INSTRUCTIONS_AVAILABLE
            10: "sse2",     # PF_XMMI64_INSTRUCTIONS_AVAILABLE
            13: "sse3",     # PF_SSE3_INSTRUCTIONS_AVAILABLE
            36: "ssse3",    # PF_SSSE3_INSTRUCTIONS_AVAILABLE
            37: "sse4_1",   # PF_SSE4_1_INSTRUCTIONS_AVAILABLE
            38: "sse4_2",   # PF_SSE4_2_INSTRUCTIONS_AVAILABLE
            39: "avx",      # PF_AVX_INSTRUCTIONS_AVAILABLE
            40: "avx2",     # PF_AVX2_INSTRUCTIONS_AVAILABLE
            41: "avx512f",  # PF_AVX512F_INSTRUCTIONS_AVAILABLE
        }
        for code, fname in pf_map.items():
            try:
                if k32.IsProcessorFeaturePresent(code):
                    flags.append(fname)
            except Exception:
                pass
    except Exception:
        pass
    return flags


def _windows_bios_info() -> Dict[str, str]:
    """
    Read firmware age signals from Windows.

    Registry key: HKLM\\HARDWARE\\DESCRIPTION\\System\\BIOS
      BIOSReleaseDate / SystemBiosDate -> firmware date (e.g. "09/12/2023")
      BIOSVersion / SystemBiosVersion  -> firmware version string(s)

    Falls back to Win32_BIOS via PowerShell only if the registry can't provide it.
    """
    out: Dict[str, str] = {}
    base = r"HARDWARE\DESCRIPTION\System\BIOS"

    date = (_windows_registry_value(base, "BIOSReleaseDate")
            or _windows_registry_value(base, "SystemBiosDate"))
    ver = (_windows_registry_value(base, "BIOSVersion")
           or _windows_registry_value(base, "SystemBiosVersion"))

    if date:
        out["bios_date"] = str(date).strip()
    if ver:
        # SystemBiosVersion is a REG_MULTI_SZ (list of strings).
        if isinstance(ver, (list, tuple)):
            ver = " ".join(str(x) for x in ver if str(x).strip())
        out["bios_version"] = str(ver).strip()

    # Last-resort fallback: WMI/CIM via PowerShell.
    if not out.get("bios_date"):
        ps_date = _run_cmd([
            "powershell", "-NoProfile", "-Command",
            "(Get-CimInstance Win32_BIOS).ReleaseDate.ToString('yyyy-MM-dd')",
        ])
        if ps_date:
            out["bios_date"] = ps_date.strip()
    if not out.get("bios_version"):
        ps_ver = _run_cmd([
            "powershell", "-NoProfile", "-Command",
            "(Get-CimInstance Win32_BIOS).SMBIOSBIOSVersion",
        ])
        if ps_ver:
            out["bios_version"] = ps_ver.strip()

    return out


def _parse_linux_cpuinfo(cpuinfo_text: str) -> Dict[str, str]:
    out: Dict[str, str] = {}

    # Common keys across x86, ARM, PPC Linux.
    key_map = {
        "model name": "cpu_model",
        "processor": "processor",
        "cpu": "cpu_model",
        "hardware": "hardware",
        "cpu family": "cpu_family",
        "model": "model",
        "stepping": "stepping",
        "flags": "flags",
        "features": "flags",
    }

    for raw in cpuinfo_text.splitlines():
        if ":" not in raw:
            continue
        k, v = raw.split(":", 1)
        k = k.strip().lower()
        v = v.strip()
        if k in key_map and v:
            # Prefer first seen for most fields; flags can be long but first is fine.
            out.setdefault(key_map[k], v)

    return out


def _estimate_release_year(cpu_model: str) -> Tuple[Optional[int], Dict]:
    """
    Best-effort mapping. Keep it conservative: only return a year when we're confident.
    """
    import re

    cpu_l = (cpu_model or "").lower()
    details: Dict = {"matched": None}

    # Apple Silicon
    m = re.search(r"apple\s+m(\d)\b", cpu_l)
    if m:
        gen = int(m.group(1))
        # Approximate launch years.
        year_map = {1: 2020, 2: 2022, 3: 2023, 4: 2025}
        details["matched"] = f"apple_m{gen}"
        return year_map.get(gen), details

    # Intel Core i3/i5/i7/i9 model numbers: i7-4770, i5-6500, i9-13900, etc.
    m = re.search(r"i[3579]-\s*(\d{4,5})", cpu_l)
    if m:
        num = m.group(1)
        # Handle 10th/11th gen 4-digit mobile parts like 10510U/1165G7:
        # treat the first 2 digits as the generation when >= 10.
        if len(num) == 5:
            gen_digits = num[:2]
        elif len(num) == 4:
            # 4-digit model numbers are usually 2nd-9th gen desktop parts (e.g. 4770 -> gen4),
            # but can also be 10th/11th gen mobile parts (e.g. 10510U/1165G7).
            first2 = int(num[:2])
            gen_digits = num[:2] if 10 <= first2 <= 14 else num[:1]
        else:
            gen_digits = num[:1]
        try:
            gen = int(gen_digits)
        except ValueError:
            gen = None

        # Rough mapping of Intel Core generation to year (launch year, not exact SKU).
        intel_gen_year = {
            2: 2011,
            3: 2012,
            4: 2013,
            5: 2014,
            6: 2015,
            7: 2016,
            8: 2017,
            9: 2018,
            10: 2019,
            11: 2021,
            12: 2021,
            13: 2022,
            14: 2023,
        }
        if gen is not None and gen in intel_gen_year:
            details["matched"] = f"intel_core_gen{gen}"
            return intel_gen_year[gen], details

    # AMD Ryzen: 1700/2600/3600/5600/7600 etc.
    m = re.search(r"ryzen\s+\d\s+(\d{4})", cpu_l)
    if m:
        sku = m.group(1)
        series = int(sku[0])  # 1/2/3/4/5/7/8...
        ryzen_year = {
            1: 2017,
            2: 2018,
            3: 2019,
            4: 2022,
            5: 2020,
            6: 2021,
            7: 2022,
            8: 2024,
            9: 2025,
        }
        if series in ryzen_year:
            details["matched"] = f"amd_ryzen_{series}xxx"
            return ryzen_year[series], details

    # Vintage families (best-effort)
    if "g5" in cpu_l:
        details["matched"] = "ppc_g5_family"
        return 2003, details
    if "powerpc" in cpu_l or "ppc" in cpu_l or "g4" in cpu_l:
        details["matched"] = "ppc_g4_family"
        return 1999, details
    if "sparc" in cpu_l or "ultrasparc" in cpu_l:
        details["matched"] = "sparc_family"
        return 1995, details

    return None, details


def check_device_age_oracle() -> Tuple[bool, Dict]:
    """
    Check 6: Device-Age Oracle Fields (Historicity Attestation)

    Collect CPU + firmware age signals and flag obvious spoofing attempts (new CPU pretending to be old).
    """
    arch = platform.machine().lower()

    cpuinfo_text = _read_text_file("/proc/cpuinfo") or ""
    cpuinfo = _parse_linux_cpuinfo(cpuinfo_text) if cpuinfo_text else {}

    cpu_model = cpuinfo.get("cpu_model") or cpuinfo.get("processor") or ""
    flags_raw = (cpuinfo.get("flags") or "").lower()
    flags = flags_raw.split() if flags_raw else []

    # macOS fallback
    if not cpu_model and platform.system() != "Windows":
        cpu_model = _run_cmd(["sysctl", "-n", "machdep.cpu.brand_string"]) or ""

    # Windows fallback: registry-backed CPU identity + firmware date.
    win_bios: Dict[str, str] = {}
    if platform.system() == "Windows":
        win_id = _windows_cpu_identity()
        if not cpu_model:
            cpu_model = win_id.get("cpu_model", "")
        # Fill CPUID-derived fields the Linux path would have gotten from cpuinfo.
        if not cpuinfo.get("cpu_family"):
            cpuinfo["cpu_family"] = win_id.get("cpu_family")
        if not cpuinfo.get("model"):
            cpuinfo["model"] = win_id.get("model")
        if not cpuinfo.get("stepping"):
            cpuinfo["stepping"] = win_id.get("stepping")
        if not flags:
            flags = _windows_simd_flags()
        win_bios = _windows_bios_info()

    release_year, year_details = _estimate_release_year(cpu_model)

    bios_date = _read_text_file("/sys/class/dmi/id/bios_date", max_bytes=256)
    bios_version = _read_text_file("/sys/class/dmi/id/bios_version", max_bytes=256)
    if platform.system() == "Windows":
        bios_date = win_bios.get("bios_date") or bios_date
        bios_version = win_bios.get("bios_version") or bios_version

    mismatch_reasons: List[str] = []
    cpu_l = cpu_model.lower()

    # Architecture vs claimed CPU family mismatches are strong spoofing signals.
    if arch in ("x86_64", "amd64", "x86") and any(s in cpu_l for s in ("powerpc", " g4", " g5", "sparc", "m68k")):
        mismatch_reasons.append("arch_x86_but_claims_vintage_non_x86")
    if "ppc" in arch or "powerpc" in arch:
        if any(s in cpu_l for s in ("intel", "amd", "ryzen")):
            mismatch_reasons.append("arch_ppc_but_claims_x86")
    if "arm" in arch or "aarch64" in arch:
        if "intel" in cpu_l and "apple" not in cpu_l:
            mismatch_reasons.append("arch_arm_but_claims_intel")

    # Flag modern x86 SIMD on a "vintage" claim (helps catch simple string spoofing).
    if any(s in cpu_l for s in ("powerpc", "g4", "g5", "sparc", "m68k")) and any(
        f.startswith("avx") or f.startswith("sse") for f in flags
    ):
        mismatch_reasons.append("vintage_claim_but_modern_simd_flags")

    # Confidence score (0..1). Keep it simple and explainable.
    confidence = 0.2
    if cpu_model:
        confidence += 0.4
    if release_year is not None:
        confidence += 0.2
    if bios_date:
        confidence += 0.2
    if mismatch_reasons:
        confidence -= 0.5

    confidence = max(0.0, min(1.0, round(confidence, 2)))

    data = {
        "arch": arch,
        "cpu_model": cpu_model,
        "cpu_family": cpuinfo.get("cpu_family"),
        "model": cpuinfo.get("model"),
        "stepping": cpuinfo.get("stepping"),
        "flags_sample": flags[:20],
        "estimated_release_year": release_year,
        "release_year_details": year_details,
        "bios_date": (bios_date or "").strip() if bios_date else None,
        "bios_version": (bios_version or "").strip() if bios_version else None,
        "mismatch_reasons": mismatch_reasons,
        "confidence": confidence,
    }

    # Fail only when we have strong evidence of spoofing or we couldn't collect CPU identity at all.
    if not cpu_model:
        data["fail_reason"] = "cpu_model_unavailable"
        return False, data
    if mismatch_reasons:
        data["fail_reason"] = "device_age_oracle_mismatch"
        return False, data

    return True, data


def check_anti_emulation() -> Tuple[bool, Dict]:
    """Check 6: Anti-Emulation Behavioral Checks

    Detects traditional hypervisors AND cloud provider VMs:
    - VMware, VirtualBox, KVM, QEMU, Xen, Hyper-V, Parallels
    - AWS EC2 (Nitro/Xen), GCP, Azure, DigitalOcean
    - Linode, Vultr, Hetzner, Oracle Cloud, OVH
    - Cloud metadata endpoints (169.254.169.254)

    Updated 2026-02-21: Added cloud provider detection after
    discovering AWS t3.medium instances attempting to mine.
    """
    vm_indicators = []

    # --- DMI paths to check ---
    vm_paths = [
        "/sys/class/dmi/id/product_name",
        "/sys/class/dmi/id/sys_vendor",
        "/sys/class/dmi/id/board_vendor",
        "/sys/class/dmi/id/board_name",
        "/sys/class/dmi/id/bios_vendor",
        "/sys/class/dmi/id/chassis_vendor",
        "/sys/class/dmi/id/chassis_asset_tag",
        "/proc/scsi/scsi",
    ]

    # --- VM and cloud provider strings to match ---
    vm_strings = [
        # Traditional hypervisors
        "vmware", "virtualbox", "kvm", "qemu", "xen",
        "hyperv", "hyper-v", "parallels", "bhyve",
        # AWS EC2 (Nitro and Xen instances)
        "amazon", "amazon ec2", "ec2", "nitro",
        # Google Cloud Platform
        "google", "google compute engine", "gce",
        # Microsoft Azure
        "microsoft corporation", "azure",
        # DigitalOcean
        "digitalocean",
        # Linode (now Akamai)
        "linode", "akamai",
        # Vultr
        "vultr",
        # Hetzner
        "hetzner",
        # Oracle Cloud
        "oracle", "oraclecloud",
        # OVH
        "ovh", "ovhcloud",
        # Alibaba Cloud
        "alibaba", "alicloud",
        # Generic cloud/VM indicators
        "bochs", "innotek", "seabios",
    ]

    for path in vm_paths:
        try:
            with open(path, "r") as f:
                content = f.read().strip().lower()
                for vm in vm_strings:
                    if vm in content:
                        vm_indicators.append("{}:{}".format(path, vm))
        except Exception:
            pass

    # --- Environment variable checks ---
    for key in ["KUBERNETES", "DOCKER", "VIRTUAL", "container",
                "AWS_EXECUTION_ENV", "ECS_CONTAINER_METADATA_URI",
                "GOOGLE_CLOUD_PROJECT", "AZURE_FUNCTIONS_ENVIRONMENT",
                "WEBSITE_INSTANCE_ID"]:
        if key in os.environ:
            vm_indicators.append("ENV:{}".format(key))

    # --- CPU hypervisor flag check ---
    try:
        with open("/proc/cpuinfo", "r") as f:
            if "hypervisor" in f.read().lower():
                vm_indicators.append("cpuinfo:hypervisor")
    except Exception:
        pass

    # --- /sys/hypervisor check (Xen-based cloud VMs expose this) ---
    try:
        if os.path.exists("/sys/hypervisor/type"):
            with open("/sys/hypervisor/type", "r") as f:
                hv_type = f.read().strip().lower()
                if hv_type:
                    vm_indicators.append("sys_hypervisor:{}".format(hv_type))
    except Exception:
        pass

    # --- Cloud metadata endpoint check ---
    # AWS, GCP, Azure, DigitalOcean all use 169.254.169.254
    try:
        import urllib.request
        req = urllib.request.Request(
            "http://169.254.169.254/",
            headers={"Metadata": "true"}
        )
        resp = urllib.request.urlopen(req, timeout=1)
        cloud_body = resp.read(512).decode("utf-8", errors="replace").lower()
        cloud_provider = "unknown_cloud"
        if "latest" in cloud_body or "meta-data" in cloud_body:
            cloud_provider = "aws_or_gcp"
        if "azure" in cloud_body or "microsoft" in cloud_body:
            cloud_provider = "azure"
        vm_indicators.append("cloud_metadata:{}".format(cloud_provider))
    except Exception:
        pass

    # --- AWS IMDSv2 check (token-based, t3/t4 Nitro instances) ---
    try:
        import urllib.request
        token_req = urllib.request.Request(
            "http://169.254.169.254/latest/api/token",
            headers={"X-aws-ec2-metadata-token-ttl-seconds": "5"},
            method="PUT"
        )
        token_resp = urllib.request.urlopen(token_req, timeout=1)
        if token_resp.status == 200:
            vm_indicators.append("cloud_metadata:aws_imdsv2")
    except Exception:
        pass

    # --- systemd-detect-virt (if available) ---
    try:
        result = subprocess.run(
            ["systemd-detect-virt"], capture_output=True, text=True, timeout=5
        )
        virt_type = result.stdout.strip().lower()
        if virt_type and virt_type != "none":
            vm_indicators.append("systemd_detect_virt:{}".format(virt_type))
    except Exception:
        pass

    data = {
        "vm_indicators": vm_indicators,
        "indicator_count": len(vm_indicators),
        "is_likely_vm": len(vm_indicators) > 0,
    }

    valid = len(vm_indicators) == 0
    if not valid:
        data["fail_reason"] = "vm_detected"

    return valid, data



def check_rom_fingerprint() -> Tuple[bool, Dict]:
    """
    Check 8: ROM Fingerprint (for retro platforms)

    Detects if running with a known emulator ROM dump.
    Real vintage hardware should have unique/variant ROMs.
    Emulators all use the same pirated ROM packs.
    """
    if not ROM_DB_AVAILABLE:
        # Skip for modern hardware or if DB not available
        return True, {"skipped": True, "reason": "rom_db_not_available_or_modern_hw"}

    arch = platform.machine().lower()
    rom_hashes = {}
    emulator_detected = False
    detection_details = []

    # Check for PowerPC (Mac emulation target)
    if "ppc" in arch or "powerpc" in arch:
        # Try to get real hardware ROM signature
        real_rom = get_real_hardware_rom_signature()
        if real_rom:
            rom_hashes["real_hardware"] = real_rom
        else:
            # Check if running under emulator with known ROM
            platform_roms = detect_platform_roms()
            if platform_roms:
                for platform_name, rom_hash in platform_roms.items():
                    if is_known_emulator_rom(rom_hash, "md5"):
                        emulator_detected = True
                        rom_info = identify_rom(rom_hash, "md5")
                        detection_details.append({
                            "platform": platform_name,
                            "hash": rom_hash,
                            "known_as": rom_info,
                        })

    # Check for 68K (Amiga, Atari ST, old Mac)
    elif "m68k" in arch or "68000" in arch:
        platform_roms = detect_platform_roms()
        for platform_name, rom_hash in platform_roms.items():
            if "amiga" in platform_name.lower():
                if is_known_emulator_rom(rom_hash, "sha1"):
                    emulator_detected = True
                    rom_info = identify_rom(rom_hash, "sha1")
                    detection_details.append({
                        "platform": platform_name,
                        "hash": rom_hash,
                        "known_as": rom_info,
                    })
            elif "mac" in platform_name.lower():
                if is_known_emulator_rom(rom_hash, "apple"):
                    emulator_detected = True
                    rom_info = identify_rom(rom_hash, "apple")
                    detection_details.append({
                        "platform": platform_name,
                        "hash": rom_hash,
                        "known_as": rom_info,
                    })

    # For modern hardware, report "N/A" but pass
    else:
        return True, {
            "skipped": False,
            "arch": arch,
            "is_retro_platform": False,
            "rom_check": "not_applicable_modern_hw",
        }

    data = {
        "arch": arch,
        "is_retro_platform": True,
        "rom_hashes": rom_hashes,
        "emulator_detected": emulator_detected,
        "detection_details": detection_details,
    }

    if emulator_detected:
        data["fail_reason"] = "known_emulator_rom"
        return False, data

    return True, data


def check_pico_bridge_attestation(
    fingerprint_data: Optional[Dict] = None,
    bridge_type: Optional[str] = None,
) -> Tuple[bool, Dict]:
    """
    Check: Pico Serial Bridge Attestation (RIP-304)

    Validates attestation data from retro console mining via Pico bridge.
    This check replaces standard timing checks for console miners.

    Expected fingerprint_data structure for pico_serial bridge:
    {
        "bridge_type": "pico_serial",
        "checks": {
            "ctrl_port_timing": {"data": {"cv": 0.005, "samples": 500}},
            "rom_execution_timing": {"data": {"hash_time_us": 847000}},
            "bus_jitter": {"data": {"jitter_stdev_ns": 1250}},
            "anti_emulation": {"data": {"emulator_indicators": []}}
        }
    }

    Validation criteria:
    - Controller port timing CV > 0.0001 (anti-emulation threshold)
    - ROM execution timing within expected range for claimed console
    - Bus jitter present (real hardware characteristic)
    - No emulator indicators

    Args:
        fingerprint_data: Full fingerprint dict from attestation
        bridge_type: Explicit bridge type override

    Returns:
        (passed, data) tuple with validation results
    """
    # Determine bridge type
    detected_bridge = None
    checks_data = {}

    if fingerprint_data and isinstance(fingerprint_data, dict):
        detected_bridge = fingerprint_data.get("bridge_type")
        checks_data = fingerprint_data.get("checks", {})

    effective_bridge = bridge_type or detected_bridge

    # If not a Pico bridge attestation, skip this check
    if effective_bridge != "pico_serial":
        return True, {
            "skipped": True,
            "reason": "not_pico_bridge",
            "bridge_type": effective_bridge,
        }

    # Validate controller port timing (primary anti-emulation check)
    ctrl_timing = checks_data.get("ctrl_port_timing", {})
    timing_data = ctrl_timing.get("data", {})
    cv = timing_data.get("cv", 0)
    samples = timing_data.get("samples", 0)

    # CV threshold: real hardware has measurable jitter, emulators don't
    # RIP-304 specifies CV > 0.0001 as the anti-emulation threshold
    timing_passed = cv > 0.0001 and samples >= 100

    # Validate ROM execution timing
    rom_timing = checks_data.get("rom_execution_timing", {})
    rom_data = rom_timing.get("data", {})
    hash_time_us = rom_data.get("hash_time_us", 0)

    # ROM hash time should be in realistic range (100ms - 10s)
    # Too fast = modern CPU, too slow = timeout/error
    rom_passed = 100000 <= hash_time_us <= 10000000

    # Validate bus jitter (real hardware characteristic)
    bus_jitter = checks_data.get("bus_jitter", {})
    jitter_data = bus_jitter.get("data", {})
    jitter_stdev = jitter_data.get("jitter_stdev_ns", 0)

    # Real hardware has measurable jitter (>100ns stdev)
    jitter_passed = jitter_stdev >= 100

    # Check anti-emulation indicators
    anti_emul = checks_data.get("anti_emulation", {})
    anti_emul_data = anti_emul.get("data", {})
    emulator_indicators = anti_emul_data.get("emulator_indicators", [])

    anti_emul_passed = len(emulator_indicators) == 0

    # Overall pass/fail
    all_passed = timing_passed and rom_passed and jitter_passed and anti_emul_passed

    # Build detailed result
    fail_reasons = []
    if not timing_passed:
        fail_reasons.append(f"ctrl_port_timing_cv_too_low (cv={cv}, need >0.0001)")
    if not rom_passed:
        fail_reasons.append(f"rom_execution_timing_out_of_range (time_us={hash_time_us})")
    if not jitter_passed:
        fail_reasons.append(f"bus_jitter_too_low (stdev={jitter_stdev}ns, need >=100ns)")
    if not anti_emul_passed:
        fail_reasons.append(f"emulator_indicators_present: {emulator_indicators}")

    data = {
        "bridge_type": "pico_serial",
        "ctrl_port_timing": {
            "passed": timing_passed,
            "cv": cv,
            "samples": samples,
            "threshold": 0.0001,
        },
        "rom_execution_timing": {
            "passed": rom_passed,
            "hash_time_us": hash_time_us,
            "valid_range": (100000, 10000000),
        },
        "bus_jitter": {
            "passed": jitter_passed,
            "stdev_ns": jitter_stdev,
            "threshold": 100,
        },
        "anti_emulation": {
            "passed": anti_emul_passed,
            "indicators": emulator_indicators,
        },
        "all_checks_passed": all_passed,
        "fail_reasons": fail_reasons,
    }

    if not all_passed:
        data["fail_reason"] = "pico_bridge_validation_failed"

    return all_passed, data


def validate_all_checks(include_rom_check: bool = True, miner_id: Optional[str] = None, db_path: Optional[str] = None) -> Tuple[bool, Dict]:
    """Run all core fingerprint checks (and optional ROM check).

    When ``miner_id`` is given the freshly computed fingerprint is recorded in
    the temporal-validation history (``tools/temporal_validation.py``) and a
    ``temporal_verdict`` is attached to the returned results dict.
    """
    results = {}
    all_passed = True

    checks = [
        ("clock_drift", "Clock-Skew & Oscillator Drift", check_clock_drift),
        ("cache_timing", "Cache Timing Fingerprint", check_cache_timing),
        ("simd_identity", "SIMD Unit Identity", check_simd_identity),
        ("thermal_drift", "Thermal Drift Entropy", check_thermal_drift),
        ("instruction_jitter", "Instruction Path Jitter", check_instruction_jitter),
        ("device_age_oracle", "Device-Age Oracle Fields", check_device_age_oracle),
        ("anti_emulation", "Anti-Emulation Checks", check_anti_emulation),
    ]

    # Add ROM check for retro platforms
    if include_rom_check and ROM_DB_AVAILABLE:
        checks.append(("rom_fingerprint", "ROM Fingerprint (Retro)", check_rom_fingerprint))

    print(f"Running {len(checks)} Hardware Fingerprint Checks...")
    print("=" * 50)

    total_checks = len(checks)
    for i, (key, name, func) in enumerate(checks, 1):
        print(f"\n[{i}/{total_checks}] {name}...")
        try:
            passed, data = func()
        except Exception as e:
            passed = False
            print(f"[FINGERPRINT] check error: {e!r}")
            data = {"error": "internal_error"}
        results[key] = {"passed": passed, "data": data}
        if not passed:
            all_passed = False
        print("  Result: {}".format("PASS" if passed else "FAIL"))

    print("\n" + "=" * 50)
    print("OVERALL RESULT: {}".format("ALL CHECKS PASSED" if all_passed else "FAILED"))

    if not all_passed:
        failed = [k for k, v in results.items() if not v["passed"]]
        print("Failed checks: {}".format(failed))

    # --- bounty #19: temporal validation of the entropy profile -------------
    if miner_id is not None:
        try:
            _tools_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools")
            if _tools_dir not in sys.path:
                sys.path.insert(0, _tools_dir)
            from temporal_validation import FingerprintHistory, validate_temporal_consistency  # noqa: E402
            _history = FingerprintHistory(miner_id=miner_id, db_path=db_path)
            _history.record(results)
            _verdict = validate_temporal_consistency(results, _history)
            results["temporal_verdict"] = _verdict
            print("[temporal] miner {}: {} {}".format(miner_id, _verdict["verdict"], "; ".join(_verdict["reasons"])))
        except Exception as _e:  # pragma: no cover - best-effort wiring, never breaks attestation
            print("[temporal] miner {}: temporal validation unavailable ({!r})".format(miner_id, _e))

    return all_passed, results


if __name__ == "__main__":
    import json
    passed, results = validate_all_checks()
    print("\n\nDetailed Results:")
    print(json.dumps(results, indent=2, default=str))
