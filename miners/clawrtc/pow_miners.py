#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""
RustChain Dual-Mining: PoW Miner Detection & Proof Generation

Detects running PoW miners (Ergo, Warthog, Kaspa, Monero, etc.) and
profit-switching miners (NiceHash, MoneroOcean, Kryptex, Awesome Miner,
Prohashing, minerstat, HiveOS) and generates proof of parallel mining
for RTC bonus multipliers.

RIP-PoA attestation costs ZERO compute — it's just hardware fingerprinting.
PoW miners keep 100% of CPU/GPU for hashing. RTC is free bonus income.

Supported chains:
  - Ergo (Autolykos2) — CPU/GPU mineable
  - Warthog (Janushash) — CPU mineable
  - Kaspa (kHeavyHash) — GPU mineable
  - Monero (RandomX) — CPU mineable
  - Zephyr (RandomX) — CPU mineable
  - Alephium (Blake3) — CPU/GPU mineable
  - Verus (VerusHash 2.2) — CPU mineable
  - Neoxa (KawPow) — GPU mineable
  - DERO (AstroBWT) — CPU mineable
  - Raptoreum (GhostRider) — CPU mineable
  - Wownero (RandomX) — CPU mineable
  - Salvium (RandomX) — CPU mineable
  - Conceal (CryptoNight-GPU) — GPU mineable
  - Scala (RandomX) — CPU mineable
  - Generic — any coin with HTTP stats API

Bonus multipliers (stacking with hardware weight):
  - Node RPC proof:     1.5x (local node running + responding)
  - Pool account proof: 1.3x (third-party verified hashrate)
  - Process detection:  1.15x (miner process running)
"""

import hashlib
import json
import os
import platform
import re
import subprocess
import time
from typing import Dict, List, Optional, Tuple


# ============================================================
# Known PoW Miner Signatures
# ============================================================

KNOWN_MINERS = {
    "ergo": {
        "display": "Ergo (Autolykos2)",
        "algo": "autolykos2",
        "node_ports": [9053, 9052],
        "process_names": [
            "ergo.jar", "ergo-node", "nanominer", "lolminer",
            "trex", "gminer", "teamredminer",
        ],
        "node_info_path": "/info",
        "pool_api_templates": {
            "herominers": "https://ergo.herominers.com/api/stats_address?address={address}",
            "woolypooly": "https://api.woolypooly.com/api/ergo-0/accounts/{address}",
            "nanopool": "https://api.nanopool.org/v1/ergo/user/{address}",
            "2miners": "https://erg.2miners.com/api/accounts/{address}",
        },
    },
    "warthog": {
        "display": "Warthog (Janushash)",
        "algo": "janushash",
        "node_ports": [3000, 3001],
        "process_names": ["wart-miner", "warthog-miner", "wart-node", "janushash"],
        "node_info_path": "/chain/head",
        "pool_api_templates": {
            "woolypooly": "https://api.woolypooly.com/api/wart-0/accounts/{address}",
            "acc-pool": "https://warthog.acc-pool.pw/api/accounts/{address}",
        },
    },
    "kaspa": {
        "display": "Kaspa (kHeavyHash)",
        "algo": "kheavyhash",
        "node_ports": [16110, 16210],
        "process_names": ["kaspad", "kaspa-miner", "bzminer", "lolminer", "iceriver"],
        "node_info_path": "/info/getInfo",
        "pool_api_templates": {
            "acc-pool": "https://kaspa.acc-pool.pw/api/accounts/{address}",
            "woolypooly": "https://api.woolypooly.com/api/kas-0/accounts/{address}",
        },
    },
    "monero": {
        "display": "Monero (RandomX)",
        "algo": "randomx",
        "node_ports": [18081, 18082],
        "process_names": ["xmrig", "monerod", "p2pool", "xmr-stak"],
        "node_info_path": "/json_rpc",
        "pool_api_templates": {
            "p2pool": "http://localhost:18083/local/stats",
            "herominers": "https://monero.herominers.com/api/stats_address?address={address}",
            "nanopool": "https://api.nanopool.org/v1/xmr/user/{address}",
        },
    },
    "zephyr": {
        "display": "Zephyr (RandomX)",
        "algo": "randomx",
        "node_ports": [17767],
        "process_names": ["xmrig", "zephyrd"],
        "node_info_path": "/json_rpc",
        "pool_api_templates": {
            "herominers": "https://zephyr.herominers.com/api/stats_address?address={address}",
        },
    },
    "alephium": {
        "display": "Alephium (Blake3)",
        "algo": "blake3",
        "node_ports": [12973],
        "process_names": ["alephium", "alph-miner", "bzminer"],
        "node_info_path": "/infos/self-clique",
        "pool_api_templates": {
            "herominers": "https://alephium.herominers.com/api/stats_address?address={address}",
            "woolypooly": "https://api.woolypooly.com/api/alph-0/accounts/{address}",
        },
    },
    "verus": {
        "display": "Verus (VerusHash 2.2)",
        "algo": "verushash",
        "node_ports": [27486],
        "process_names": ["verusd", "ccminer", "nheqminer"],
        "node_info_path": "/",
        "pool_api_templates": {
            "luckpool": "https://luckpool.net/verus/miner/{address}",
        },
    },
    "neoxa": {
        "display": "Neoxa (KawPow)",
        "algo": "kawpow",
        "node_ports": [8788],
        "process_names": ["neoxad", "trex", "gminer", "nbminer"],
        "node_info_path": "/",
        "pool_api_templates": {},
    },
    "dero": {
        "display": "DERO (AstroBWT)",
        "algo": "astrobwt",
        "node_ports": [10102, 20206],
        "process_names": ["derod", "dero-miner", "dero-stratum-miner", "astrobwt-miner"],
        "node_info_path": "/json_rpc",
        "pool_api_templates": {
            "dero-node": "http://127.0.0.1:10102/json_rpc",
        },
    },
    "raptoreum": {
        "display": "Raptoreum (GhostRider)",
        "algo": "ghostrider",
        "node_ports": [10225, 10226],
        "process_names": ["raptoreumd", "cpuminer", "cpuminer-gr", "ghostrider"],
        "node_info_path": "/",
        "pool_api_templates": {
            "flockpool": "https://flockpool.com/api/v1/wallets/{address}",
            "suprnova": "https://rtm.suprnova.cc/api/wallets/{address}",
        },
    },
    "wownero": {
        "display": "Wownero (RandomX)",
        "algo": "randomx",
        "node_ports": [34568],
        "process_names": ["wownerod", "xmrig", "wownero-wallet"],
        "node_info_path": "/json_rpc",
        "pool_api_templates": {
            "herominers": "https://wownero.herominers.com/api/stats_address?address={address}",
        },
    },
    "salvium": {
        "display": "Salvium (RandomX)",
        "algo": "randomx",
        "node_ports": [19734],
        "process_names": ["salviumd", "xmrig", "salvium-wallet"],
        "node_info_path": "/json_rpc",
        "pool_api_templates": {
            "herominers": "https://salvium.herominers.com/api/stats_address?address={address}",
        },
    },
    "conceal": {
        "display": "Conceal (CryptoNight-GPU)",
        "algo": "cryptonight-gpu",
        "node_ports": [16000],
        "process_names": ["conceald", "xmrig", "conceal-wallet"],
        "node_info_path": "/json_rpc",
        "pool_api_templates": {
            "herominers": "https://conceal.herominers.com/api/stats_address?address={address}",
        },
    },
    "scala": {
        "display": "Scala (RandomX)",
        "algo": "randomx",
        "node_ports": [11812],
        "process_names": ["scalad", "xmrig", "scala-wallet"],
        "node_info_path": "/json_rpc",
        "pool_api_templates": {
            "herominers": "https://scala.herominers.com/api/stats_address?address={address}",
        },
    },
}

POW_BONUS = {"node_rpc": 1.5, "local_api": 1.5, "pool_account": 1.3, "process_only": 1.15}

ALGO_COIN_MAP: Dict[str, Tuple[str, str]] = {
    "daggerhashimoto": ("daggerhashimoto", "ethash-auto"), "ethash": ("ethash", "ethw"), "etchash": ("etchash", "etc"),
    "kawpow": ("kawpow", "rvn"), "autolykos": ("autolykos2", "ergo"), "autolykos2": ("autolykos2", "ergo"),
    "kheavyhash": ("kheavyhash", "kaspa"), "randomx": ("randomx", "monero"), "randomxmonero": ("randomx", "monero"),
    "rx/0": ("randomx", "monero"), "rx/wow": ("randomx", "wownero"), "cn/gpu": ("cryptonight-gpu", "conceal"),
    "cryptonight-gpu": ("cryptonight-gpu", "conceal"), "cn/heavy": ("cn-heavy", "haven"), "astrobwt": ("astrobwt", "dero"),
    "astrobwt/v2": ("astrobwt", "dero"), "ghostrider": ("ghostrider", "raptoreum"), "gr": ("ghostrider", "raptoreum"),
    "blake3": ("blake3", "alephium"), "verushash": ("verushash", "verus"), "janushash": ("janushash", "warthog"),
    "octopus": ("octopus", "cfx"), "zelhash": ("zelhash", "flux"), "equihash": ("equihash", "zec"),
}

PROFIT_SWITCHING_MINERS: Dict[str, Dict] = {
    "nicehash": {"display": "NiceHash (Profit-Switching)", "process_names": ["nicehashminer.exe", "nicehashquickminer.exe", "nhm_windows.exe", "excavator.exe", "excavator"], "api_ports": [18000], "api_paths": ["/api/v2/status"], "pool_api_template": ""},
    "moneroocean": {"display": "MoneroOcean (Auto-Switching XMRig)", "process_names": ["mo-xmrig", "xmrig-mo"], "cmdline_markers": ["moneroocean"], "api_ports": [18088, 16000], "api_paths": ["/2/summary", "/1/summary"], "pool_api_template": "https://api.moneroocean.stream/miner/{address}/stats"},
    "kryptex": {"display": "Kryptex (Profit-Switching)", "process_names": ["kryptex.exe", "kryptex_app.exe", "kryptex-miner", "kryptex"], "api_ports": [18089], "api_paths": ["/api/v1/status"], "pool_api_template": ""},
    "awesomeminer": {"display": "Awesome Miner (Profit-Switching)", "process_names": ["awesomeminer.exe", "awesomeminer.remoteagent.exe", "awesomeminer"], "api_ports": [17790], "api_paths": ["/api/miners"], "pool_api_template": ""},
    "prohashing": {"display": "Prohashing (Multi-Algo Switcher)", "process_names": ["prohashing"], "cmdline_markers": ["prohashing.com"], "api_ports": [18090], "api_paths": ["/api/v1/status"], "pool_api_template": "https://prohashing.com/api/v1/wallet?apiKey={address}"},
    "minerstat": {"display": "minerstat (Profit-Switching)", "process_names": ["minerstat.exe", "minerstat", "msos"], "api_ports": [27000], "api_paths": ["/status"], "pool_api_template": "https://api.minerstat.com/v2/stats/{address}"},
    "hiveos": {"display": "HiveOS (Profit-Switching)", "process_names": ["hive-agent", "hssh", "hiveos"], "api_ports": [38080], "api_paths": ["/stats"], "pool_api_template": ""},
}


_HASHRATE_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)\s*([tgmk]?)$")
_UNIT_MULT = {"": 1.0, "k": 1e3, "m": 1e6, "g": 1e9, "t": 1e12}


def normalize_algo_coin(raw_algo: str, raw_coin: str = "") -> Tuple[str, str]:
    """Normalize a raw miner algorithm/coin pair into canonical lowercase tokens."""
    cleaned_algo = (raw_algo or "").strip().lower()
    cleaned_coin = (raw_coin or "").strip().lower()
    if cleaned_algo in ALGO_COIN_MAP:
        mapped_algo, default_coin = ALGO_COIN_MAP[cleaned_algo]
        return mapped_algo, (cleaned_coin or default_coin)
    return (cleaned_algo or "dynamic"), (cleaned_coin or "auto")


def _parse_hashrate_value(raw_val: object) -> float:
    """Convert numeric or unit-suffixed speed strings (e.g. '62.5 MH/s') into H/s."""
    if isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool):
        return float(raw_val) if raw_val > 0 else 0.0
    if not isinstance(raw_val, str):
        return 0.0
    text = raw_val.strip().lower().replace("/s", "").replace("h", "").strip()
    match = _HASHRATE_RE.match(text)
    if not match:
        return 0.0
    val = float(match.group(1)) * _UNIT_MULT[match.group(2)]
    return val if val > 0 else 0.0


def _extract_switcher_payload(switcher_id: str, data: object) -> Optional[Dict]:
    """Parse local API JSON from a profit-switching miner into active algo/coin/hashrate."""
    if not isinstance(data, dict):
        return None
    if switcher_id == "nicehash" and isinstance(data.get("algorithms"), list):
        best = max(
            (a for a in data["algorithms"] if isinstance(a, dict)),
            key=lambda a: _parse_hashrate_value(a.get("speed", a.get("total_speed", 0))),
            default=None,
        )
        speed = _parse_hashrate_value(best.get("speed", best.get("total_speed", 0))) if best else 0.0
        if best and speed > 0:
            algo, coin = normalize_algo_coin(str(best.get("name", "")), str(best.get("coin", "")))
            return {"active_algo": algo, "active_coin": coin, "hashrate": speed}
    if switcher_id == "moneroocean":
        hr_obj = data.get("hashrate", {})
        totals = hr_obj.get("total", []) if isinstance(hr_obj, dict) else []
        speed = next((_parse_hashrate_value(e) for e in totals if _parse_hashrate_value(e) > 0), 0.0) if isinstance(totals, list) else 0.0
        if speed > 0:
            algo, coin = normalize_algo_coin(str(data.get("algo", "")), str(data.get("coin", "")))
            conn = data.get("connection") if isinstance(data.get("connection"), dict) else {}
            return {"active_algo": algo, "active_coin": coin, "hashrate": speed, "pool": str(conn.get("pool", ""))}
    if switcher_id == "awesomeminer":
        for key in ("gpuMiners", "miners", "asicMiners"):
            for item in (data.get(key) or []):
                if not isinstance(item, dict):
                    continue
                speed = _parse_hashrate_value(item.get("hashrate", item.get("speedInfo", 0)))
                if speed > 0:
                    algo, coin = normalize_algo_coin(str(item.get("algorithm", item.get("algo", ""))), str(item.get("coin", "")))
                    return {"active_algo": algo, "active_coin": coin, "hashrate": speed}

    mining = data.get("mining") if isinstance(data.get("mining"), dict) else data
    speed = _parse_hashrate_value(mining.get("hashrate", mining.get("speed", 0)))
    if speed <= 0 and "khs" in mining:
        speed = _parse_hashrate_value(mining.get("khs", 0)) * 1000.0
    if speed > 0:
        algo, coin = normalize_algo_coin(
            str(mining.get("algorithm", mining.get("algo", ""))),
            str(mining.get("coin", mining.get("crypto", ""))),
        )
        return {"active_algo": algo, "active_coin": coin, "hashrate": speed}
    return None


def _read_switcher_local_api(switcher_id: str, spec: Dict, nonce: str) -> Optional[Dict]:
    """Read local HTTP/runtime telemetry for a profit-switching miner."""
    if switcher_id == "hiveos":
        hive_dir = os.environ.get("HIVEOS_RUN_DIR", "")
        if hive_dir and os.path.isdir(hive_dir):
            khs_file = os.path.join(hive_dir, "khs")
            meta_file = os.path.join(hive_dir, "miner_status.json")
            try:
                with open(khs_file, "r", encoding="utf-8") as fh:
                    khs_val = _parse_hashrate_value(fh.read().strip())
                meta = {}
                if os.path.isfile(meta_file):
                    with open(meta_file, "r", encoding="utf-8") as mfh:
                        loaded = json.load(mfh)
                    meta = loaded if isinstance(loaded, dict) else {}
                if khs_val > 0:
                    algo, coin = normalize_algo_coin(str(meta.get("algo", "")), str(meta.get("coin", "")))
                    payload = {"active_algo": algo, "active_coin": coin, "hashrate": khs_val * 1000.0, "endpoint": f"file://{khs_file}"}
                    payload["proof_hash"] = hashlib.sha256(f"{nonce}:{json.dumps(payload, sort_keys=True)}".encode()).hexdigest()
                    return payload
            except (OSError, ValueError):
                pass
    try:
        import requests
    except ImportError:
        return None
    for port in spec.get("api_ports", []):
        if not _check_port_open(port):
            continue
        for path in spec.get("api_paths", ["/"]):
            resp = None
            try:
                resp = requests.get(f"http://127.0.0.1:{port}{path}", timeout=2)
            except (OSError, ValueError, RuntimeError, requests.RequestException):
                resp = None
            if resp is None or resp.status_code != 200:
                continue
            try:
                body = resp.json()
            except (ValueError, TypeError):
                continue
            parsed = _extract_switcher_payload(switcher_id, body)
            if parsed and parsed["hashrate"] > 0:
                parsed["endpoint"] = f"localhost:{port}{path}"
                parsed["proof_hash"] = hashlib.sha256(f"{nonce}:{json.dumps(body, sort_keys=True)}".encode()).hexdigest()
                return parsed
    return None


def _read_switcher_pool_api(switcher_id: str, spec: Dict, address: str) -> Optional[Dict]:
    """Read remote pool telemetry for profit-switching pools (MoneroOcean, Prohashing, minerstat)."""
    template = spec.get("pool_api_template", "")
    if not template or not address:
        return None
    try:
        import requests
    except ImportError:
        return None
    try:
        resp = requests.get(template.format(address=address), timeout=10)
        if resp.status_code != 200:
            return None
        data = resp.json()
    except (OSError, ValueError, RuntimeError, requests.RequestException):
        return None
    if not isinstance(data, dict):
        return None

    speed, last_share, raw_algo, raw_coin = 0.0, 0, "", ""
    if switcher_id == "moneroocean":
        speed = _parse_hashrate_value(data.get("hash2", data.get("hash", 0)))
        last_share = int(data.get("lastHash", 0) or 0)
        raw_algo, raw_coin = "randomx-pay", "xmr"
    elif switcher_id == "minerstat":
        worker = next((v for v in data.values() if isinstance(v, dict)), None)
        mining = worker.get("mining", {}) if isinstance(worker, dict) else {}
        if isinstance(mining, dict):
            speed = _parse_hashrate_value(mining.get("hashrate", 0))
            raw_coin = str(mining.get("crypto", ""))
            raw_algo = str(mining.get("algo", mining.get("client", "")))
    else:
        inner = data.get("data") if isinstance(data.get("data"), dict) else data
        speed = _parse_hashrate_value(inner.get("hashrate", inner.get("speed", 0)))
        raw_algo = str(inner.get("algorithm", inner.get("algo", "")))
        raw_coin = str(inner.get("coin", ""))
        last_share = int(inner.get("lastShare", 0) or 0)

    if (last_share > 0 and (time.time() - last_share) > 10800) or speed <= 0:
        return None
    algo, coin = normalize_algo_coin(raw_algo, raw_coin)
    return {
        "pool": switcher_id, "address": address, "active_algo": algo, "active_coin": coin,
        "hashrate": speed, "last_share_ts": last_share,
        "response_hash": hashlib.sha256(resp.content).hexdigest(), "verified_at": int(time.time()),
    }


def _match_switcher_process(spec: Dict, running_procs: str) -> Optional[str]:
    """Match a profit-switching miner by executable name or command-line marker."""
    for token in list(spec.get("process_names", [])) + list(spec.get("cmdline_markers", [])):
        if token.lower() in running_procs:
            return token
    return None


def detect_profit_switching_miners() -> List[Dict]:
    """Auto-detect running profit-switching miners (NiceHash, MoneroOcean, Kryptex, etc.)."""
    detected: List[Dict] = []
    running_procs = _get_running_processes()
    for switcher_id, spec in PROFIT_SWITCHING_MINERS.items():
        matched_proc = _match_switcher_process(spec, running_procs)
        telemetry = _read_switcher_local_api(switcher_id, spec, "detect")
        open_port = None
        if telemetry and str(telemetry.get("endpoint", "")).startswith("localhost:"):
            p_str = telemetry["endpoint"].split(":", 1)[1].split("/", 1)[0]
            open_port = int(p_str) if p_str.isdigit() else None
        if matched_proc or telemetry:
            entry: Dict = {
                "chain": switcher_id, "switcher": switcher_id, "profit_switching": True,
                "display": spec["display"],
                "algo": telemetry["active_algo"] if telemetry else "dynamic",
                "active_coin": telemetry["active_coin"] if telemetry else "auto",
                "hashrate": telemetry["hashrate"] if telemetry else 0.0,
                "process_found": matched_proc is not None,
                "node_responding": telemetry is not None,
                "node_port": open_port,
                "proof_type": "local_api" if telemetry else "process_only",
            }
            if matched_proc:
                entry["matched_process"] = matched_proc
            detected.append(entry)
    return detected


def generate_profit_switching_proof(
    switcher: str, nonce: str, pool_address: Optional[str] = None, previous_state: Optional[Dict] = None,
) -> Optional[Dict]:
    """Generate a dynamic PoW proof for a profit-switching miner."""
    key = (switcher or "").strip().lower()
    if key not in PROFIT_SWITCHING_MINERS:
        return None
    spec = PROFIT_SWITCHING_MINERS[key]
    now_ts = int(time.time())
    telemetry = _read_switcher_local_api(key, spec, nonce)
    if telemetry:
        proof_body: Dict = {
            "chain": key, "switcher": key, "profit_switching": True,
            "algo": telemetry["active_algo"], "active_coin": telemetry["active_coin"],
            "hashrate": telemetry["hashrate"], "timestamp": now_ts,
            "proof_type": "local_api", "local_api": telemetry, "bonus_multiplier": POW_BONUS["local_api"],
        }
    elif pool_address:
        pool_info = _read_switcher_pool_api(key, spec, pool_address)
        if not pool_info:
            return None
        proof_body = {
            "chain": key, "switcher": key, "profit_switching": True,
            "algo": pool_info["active_algo"], "active_coin": pool_info["active_coin"],
            "hashrate": pool_info["hashrate"], "timestamp": now_ts,
            "proof_type": "pool_account", "pool_account": pool_info, "bonus_multiplier": POW_BONUS["pool_account"],
        }
    else:
        matched_proc = _match_switcher_process(spec, _get_running_processes())
        if not matched_proc:
            return None
        proof_body = {
            "chain": key, "switcher": key, "profit_switching": True,
            "algo": "dynamic", "active_coin": "auto", "hashrate": 0.0, "timestamp": now_ts,
            "proof_type": "process_only", "process_detected": matched_proc,
            "bonus_multiplier": POW_BONUS["process_only"],
        }

    proof_body["nonce_binding"] = hashlib.sha256(
        f"{nonce}:{key}:{proof_body['algo']}:{proof_body['active_coin']}:{now_ts}".encode()
    ).hexdigest()
    if isinstance(previous_state, dict) and previous_state.get("algo"):
        prev_algo = str(previous_state.get("algo", ""))
        prev_coin = str(previous_state.get("active_coin", ""))
        proof_body["switched"] = (prev_algo != proof_body["algo"]) or (prev_coin != proof_body["active_coin"])
        proof_body["previous_algo"] = prev_algo
        proof_body["previous_coin"] = prev_coin
    return proof_body


class ProfitSwitchingTracker:
    """Tracks profit-switching miner state across 10-minute attestation cycles."""

    def __init__(self) -> None:
        self.cycle_index: int = 0
        self.switch_count: int = 0
        self.last_state: Optional[Dict] = None

    def step_cycle(
        self, nonce: str, switcher: Optional[str] = None, pool_address: Optional[str] = None,
    ) -> Optional[Dict]:
        """Poll active profit-switching miner and build an updated cycle proof."""
        target = (switcher or "").strip().lower()
        if not target:
            detected = detect_profit_switching_miners()
            if not detected:
                return None
            target = detected[0]["switcher"]
        proof = generate_profit_switching_proof(
            target, nonce, pool_address=pool_address, previous_state=self.last_state
        )
        if not proof:
            return None
        self.cycle_index += 1
        if proof.get("switched"):
            self.switch_count += 1
        else:
            proof.setdefault("switched", False)
        proof["cycle_index"] = self.cycle_index
        proof["switch_count"] = self.switch_count
        self.last_state = {
            "switcher": target, "algo": proof["algo"],
            "active_coin": proof["active_coin"], "timestamp": proof["timestamp"],
        }
        return proof


# ============================================================
# Detection Functions
# ============================================================

def detect_running_miners(include_profit_switchers: bool = True) -> List[Dict]:
    """Auto-detect all running PoW and profit-switching miners on this machine."""
    detected = []
    running_procs = _get_running_processes()

    for chain, info in KNOWN_MINERS.items():
        detection = {
            "chain": chain,
            "display": info["display"],
            "algo": info["algo"],
            "process_found": False,
            "node_responding": False,
            "node_port": None,
            "proof_type": None,
        }

        for proc_name in info["process_names"]:
            if proc_name.lower() in running_procs:
                detection["process_found"] = True
                detection["matched_process"] = proc_name
                break

        for port in info["node_ports"]:
            if _check_port_open(port):
                detection["node_responding"] = True
                detection["node_port"] = port
                break

        if detection["process_found"] or detection["node_responding"]:
            if detection["node_responding"]:
                detection["proof_type"] = "node_rpc"
            else:
                detection["proof_type"] = "process_only"
            detected.append(detection)

    if include_profit_switchers:
        detected.extend(detect_profit_switching_miners())

    return detected


def _get_running_processes() -> str:
    """Get lowercase string of all running process names."""
    try:
        if platform.system() == "Windows":
            result = subprocess.run(
                ["tasklist", "/fo", "csv", "/nh"],
                capture_output=True, text=True, timeout=5,
            )
        else:
            result = subprocess.run(
                ["ps", "aux"],
                capture_output=True, text=True, timeout=5,
            )
        return result.stdout.lower()
    except Exception:
        return ""


def _check_port_open(port: int, host: str = "127.0.0.1") -> bool:
    """Check if a local port is open (node running)."""
    import socket
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(1)
        result = sock.connect_ex((host, port))
        sock.close()
        return result == 0
    except Exception:
        return False


# ============================================================
# Proof Generation
# ============================================================

def generate_pow_proof(
    chain: str,
    nonce: str,
    pool_address: Optional[str] = None,
    pool_name: Optional[str] = None,
) -> Optional[Dict]:
    """Generate PoW mining proof for a specific chain.

    Args:
        chain: Chain name (ergo, warthog, kaspa, monero, etc.)
        nonce: Attestation nonce from RustChain server (binds proof)
        pool_address: Optional mining address for pool verification
        pool_name: Optional pool name (herominers, woolypooly, etc.)

    Returns:
        Proof dict or None if detection failed.
    """
    chain_key = (chain or "").strip().lower()
    if chain_key in PROFIT_SWITCHING_MINERS:
        return generate_profit_switching_proof(
            chain_key, nonce, pool_address=pool_address
        )
    if chain_key not in KNOWN_MINERS:
        return None
    chain = chain_key

    info = KNOWN_MINERS[chain]
    proof = {
        "chain": chain,
        "algo": info["algo"],
        "timestamp": int(time.time()),
        "nonce_binding": hashlib.sha256(
            f"{nonce}:{chain}:{int(time.time())}".encode()
        ).hexdigest(),
    }

    # Try node RPC first (best proof)
    node_proof = _probe_node_rpc(chain, info, nonce)
    if node_proof:
        proof["proof_type"] = "node_rpc"
        proof["node_rpc"] = node_proof
        proof["bonus_multiplier"] = POW_BONUS["node_rpc"]
        return proof

    # Try pool account verification
    if pool_address and pool_name:
        pool_proof = _verify_pool_account(chain, info, pool_address, pool_name)
        if pool_proof:
            proof["proof_type"] = "pool_account"
            proof["pool_account"] = pool_proof
            proof["bonus_multiplier"] = POW_BONUS["pool_account"]
            return proof

    # Fallback: process detection only
    procs = _get_running_processes()
    for proc_name in info["process_names"]:
        if proc_name.lower() in procs:
            proof["proof_type"] = "process_only"
            proof["process_detected"] = proc_name
            proof["bonus_multiplier"] = POW_BONUS["process_only"]
            return proof

    return None


def _probe_node_rpc(chain: str, info: Dict, nonce: str) -> Optional[Dict]:
    """Query local node RPC for mining proof."""
    try:
        import requests
    except ImportError:
        return None

    for port in info["node_ports"]:
        try:
            url = f"http://127.0.0.1:{port}"

            if chain == "ergo":
                resp = requests.get(f"{url}/info", timeout=3)
                if resp.status_code == 200:
                    ni = resp.json()
                    return {
                        "endpoint": f"localhost:{port}",
                        "chain_height": ni.get("fullHeight", 0),
                        "best_block": ni.get("bestFullHeaderId", ""),
                        "peers_count": ni.get("peersCount", 0),
                        "is_mining": ni.get("isMining", False),
                        "proof_hash": hashlib.sha256(
                            f"{nonce}:{json.dumps(ni, sort_keys=True)}".encode()
                        ).hexdigest(),
                    }

            elif chain == "warthog":
                resp = requests.get(f"{url}/chain/head", timeout=3)
                if resp.status_code == 200:
                    head = resp.json()
                    return {
                        "endpoint": f"localhost:{port}",
                        "chain_height": head.get("height", 0),
                        "best_block": head.get("hash", ""),
                        "proof_hash": hashlib.sha256(
                            f"{nonce}:{json.dumps(head, sort_keys=True)}".encode()
                        ).hexdigest(),
                    }

            elif chain == "kaspa":
                resp = requests.post(url, json={
                    "jsonrpc": "2.0", "method": "getInfo", "id": 1,
                }, timeout=3)
                if resp.status_code == 200:
                    r = resp.json().get("result", {})
                    return {
                        "endpoint": f"localhost:{port}",
                        "chain_height": r.get("headerCount", 0),
                        "is_synced": r.get("isSynced", False),
                        "proof_hash": hashlib.sha256(
                            f"{nonce}:{json.dumps(r, sort_keys=True)}".encode()
                        ).hexdigest(),
                    }

            elif chain in ("monero", "zephyr", "wownero", "salvium", "conceal", "scala"):
                resp = requests.post(f"{url}/json_rpc", json={
                    "jsonrpc": "2.0", "method": "get_info", "id": 1,
                }, timeout=3)
                if resp.status_code == 200:
                    r = resp.json().get("result", {})
                    return {
                        "endpoint": f"localhost:{port}",
                        "chain_height": r.get("height", 0),
                        "difficulty": r.get("difficulty", 0),
                        "tx_pool_size": r.get("tx_pool_size", 0),
                        "proof_hash": hashlib.sha256(
                            f"{nonce}:{json.dumps(r, sort_keys=True)}".encode()
                        ).hexdigest(),
                    }

            elif chain == "dero":
                resp = requests.post(f"{url}/json_rpc", json={
                    "jsonrpc": "2.0", "method": "DERO.GetInfo", "id": 1,
                }, timeout=3)
                if resp.status_code == 200:
                    r = resp.json().get("result", {})
                    return {
                        "endpoint": f"localhost:{port}",
                        "chain_height": r.get("topoheight", 0),
                        "stableheight": r.get("stableheight", 0),
                        "network_hashrate": r.get("difficulty", 0),
                        "proof_hash": hashlib.sha256(
                            f"{nonce}:{json.dumps(r, sort_keys=True)}".encode()
                        ).hexdigest(),
                    }

            elif chain == "raptoreum":
                resp = requests.post(url, json={
                    "jsonrpc": "1.0", "method": "getmininginfo",
                    "params": [], "id": 1,
                }, timeout=3)
                if resp.status_code == 200:
                    r = resp.json().get("result", {})
                    return {
                        "endpoint": f"localhost:{port}",
                        "chain_height": r.get("blocks", 0),
                        "network_hashrate": r.get("networkhashps", 0),
                        "difficulty": r.get("difficulty", 0),
                        "proof_hash": hashlib.sha256(
                            f"{nonce}:{json.dumps(r, sort_keys=True)}".encode()
                        ).hexdigest(),
                    }

            elif chain == "alephium":
                resp = requests.get(f"{url}/infos/self-clique", timeout=3)
                if resp.status_code == 200:
                    c = resp.json()
                    return {
                        "endpoint": f"localhost:{port}",
                        "clique_id": c.get("cliqueId", ""),
                        "nodes": len(c.get("nodes", [])),
                        "proof_hash": hashlib.sha256(
                            f"{nonce}:{json.dumps(c, sort_keys=True)}".encode()
                        ).hexdigest(),
                    }

            elif chain == "verus":
                resp = requests.post(url, json={
                    "jsonrpc": "1.0", "method": "getmininginfo",
                    "params": [], "id": 1,
                }, timeout=3)
                if resp.status_code == 200:
                    r = resp.json().get("result", {})
                    return {
                        "endpoint": f"localhost:{port}",
                        "chain_height": r.get("blocks", 0),
                        "network_hashrate": r.get("networkhashps", 0),
                        "proof_hash": hashlib.sha256(
                            f"{nonce}:{json.dumps(r, sort_keys=True)}".encode()
                        ).hexdigest(),
                    }

            else:
                resp = requests.get(
                    f"{url}{info['node_info_path']}", timeout=3,
                )
                if resp.status_code == 200:
                    return {
                        "endpoint": f"localhost:{port}",
                        "raw_response_hash": hashlib.sha256(
                            resp.content
                        ).hexdigest(),
                        "proof_hash": hashlib.sha256(
                            f"{nonce}:{resp.text[:1000]}".encode()
                        ).hexdigest(),
                    }

        except Exception:
            continue

    return None


def _verify_pool_account(
    chain: str, info: Dict, address: str, pool_name: str,
) -> Optional[Dict]:
    """Verify miner has active pool account with hashrate."""
    try:
        import requests
    except ImportError:
        return None

    templates = info.get("pool_api_templates", {})
    template = templates.get(pool_name)
    if not template:
        return None

    try:
        url = template.format(address=address)
        resp = requests.get(url, timeout=10)
        if resp.status_code != 200:
            return None

        data = resp.json()
        hashrate = 0
        last_share = 0

        if isinstance(data, dict):
            hashrate = (
                data.get("stats", {}).get("hashrate", 0)
                or data.get("hashrate", 0)
                or data.get("currentHashrate", 0)
                or 0
            )
            last_share = (
                data.get("stats", {}).get("lastShare", 0)
                or data.get("lastShare", 0)
                or 0
            )

        if last_share > 0 and (time.time() - last_share) > 10800:
            return None
        if hashrate <= 0:
            return None

        return {
            "pool": pool_name,
            "address": address,
            "hashrate": hashrate,
            "last_share_ts": last_share,
            "response_hash": hashlib.sha256(resp.content).hexdigest(),
            "verified_at": int(time.time()),
        }
    except Exception:
        return None


# ============================================================
# CLI Display Helpers
# ============================================================

def print_detection_report(detected: List[Dict]):
    """Pretty-print detected PoW miners."""
    if not detected:
        print("  No PoW miners detected on this machine.")
        print("  Tip: Start your PoW miner first, then run clawrtc.")
        print("  Supported chains:")
        for info in KNOWN_MINERS.values():
            print(f"    - {info['display']}")
        return

    print(f"  Found {len(detected)} PoW miner(s):")
    for d in detected:
        tag = "NODE" if d["node_responding"] else "PROCESS"
        bonus = POW_BONUS.get(d["proof_type"], 1.0)
        print(f"    [{tag}] {d['display']}")
        if d.get("node_port"):
            print(f"           Node: localhost:{d['node_port']}")
        if d.get("matched_process"):
            print(f"           Process: {d['matched_process']}")
        print(f"           RTC Bonus: {bonus}x multiplier")


def get_supported_chains() -> List[str]:
    return list(KNOWN_MINERS.keys()) + list(PROFIT_SWITCHING_MINERS.keys())


def get_chain_info(chain: str) -> Optional[Dict]:
    key = (chain or "").strip().lower()
    return KNOWN_MINERS.get(key) or PROFIT_SWITCHING_MINERS.get(key)


# ============================================================
# Main (standalone test)
# ============================================================

if __name__ == "__main__":
    print("=" * 60)
    print("RustChain Dual-Mining: PoW Miner Detection")
    print("=" * 60)
    print()

    print("[1] Scanning for running PoW miners...")
    detected = detect_running_miners()
    print_detection_report(detected)
    print()

    if detected:
        print("[2] Generating proof for detected miners...")
        test_nonce = hashlib.sha256(b"test_nonce").hexdigest()
        for d in detected:
            proof = generate_pow_proof(d["chain"], test_nonce)
            if proof:
                print(f"  {d['display']}: {proof['proof_type']} proof")
                print(f"    Bonus: {proof['bonus_multiplier']}x")
                nr = proof.get("node_rpc", {})
                if nr.get("chain_height"):
                    print(f"    Chain height: {nr['chain_height']}")
            else:
                print(f"  {d['display']}: proof generation failed")
    else:
        print("[2] No miners to generate proof for.")

    print()
    print("Usage with clawrtc:")
    print("  clawrtc mine --pow           # Auto-detect PoW miners")
    print("  clawrtc mine --pow ergo      # Specify chain")
    print("  clawrtc mine --pow monero --pool-address ADDR --pool herominers")
