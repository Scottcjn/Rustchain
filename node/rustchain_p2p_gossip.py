#!/usr/bin/env python3
"""
RustChain P2P Gossip & CRDT Synchronization Module
===================================================

Implements fully decentralized P2P sync with:
- Gossip protocol (Bitcoin-style INV/GETDATA)
- CRDT state merging (conflict-free eventual consistency)
- Epoch consensus (2-phase commit)

Designed for 3+ nodes with no single point of failure.
"""

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import sqlite3
from contextlib import closing
import threading
import time
from dataclasses import dataclass, asdict, field
from enum import Enum
from typing import Dict, List, Optional, Set, Tuple, Any
from collections import defaultdict, OrderedDict
import logging
import requests
from urllib.parse import urlparse

# ---------------------------------------------------------------------------
# P2P HMAC secret — MUST be set via the RC_P2P_SECRET environment variable.
# There is NO safe default: every node in a P2P cluster must share the same
# strong, randomly generated secret (≥ 32 hex chars recommended).
# ---------------------------------------------------------------------------
_P2P_SECRET_RAW = os.environ.get("RC_P2P_SECRET", "").strip()


# =============================================================================
# TTL Cache for message deduplication (Issue #2755: Memory leak fix)
# =============================================================================

class TTLCache:
    """Time-based LRU cache for message deduplication.
    
    Replaces the unbounded set with automatic TTL-based eviction.
    Uses OrderedDict for O(1) operations and LRU eviction.
    """
    
    def __init__(self, ttl: int = 3600, max_size: int = 10000):
        """
        Args:
            ttl: Time-to-live in seconds (default: 1 hour, matching DB cleanup)
            max_size: Maximum number of entries before LRU eviction kicks in
        """
        self._cache = OrderedDict()  # msg_id -> timestamp
        self._ttl = ttl
        self._max_size = max_size
    
    def contains(self, key: str) -> bool:
        """Check if key exists and is not expired."""
        self._cleanup_expired()
        return key in self._cache
    
    def add(self, key: str) -> None:
        """Add key with current timestamp. Evicts LRU if at capacity."""
        self._cleanup_expired()
        if key in self._cache:
            self._cache.move_to_end(key)
        else:
            if len(self._cache) >= self._max_size:
                self._cache.popitem(last=False)
            self._cache[key] = time.time()

    def discard(self, key: str) -> None:
        """Remove key if present."""
        self._cache.pop(key, None)
    
    def _cleanup_expired(self) -> None:
        """Remove expired entries."""
        now = time.time()
        expired = [k for k, ts in self._cache.items() if now - ts > self._ttl]
        for k in expired:
            del self._cache[k]
    
    def __len__(self) -> int:
        """Return number of entries (including expired)."""
        return len(self._cache)
    
    def cleanup(self) -> int:
        """Force cleanup of expired entries. Returns count of removed entries."""
        before = len(self._cache)
        self._cleanup_expired()
        return before - len(self._cache)



# Known insecure placeholders that must never be accepted in production.
_INSECURE_DEFAULTS = {
    "rustchain_p2p_secret_2025_decentralized",
    "changeme",
    "secret",
    "default",
    "default-hmac-secret-change-me",
    "",
}

if not _P2P_SECRET_RAW or _P2P_SECRET_RAW.lower() in _INSECURE_DEFAULTS:
    raise SystemExit(
        "[P2P] FATAL: RC_P2P_SECRET environment variable is not set or contains "
        "an insecure placeholder value.  Every node must be configured with the "
        "same strong, randomly generated HMAC secret before startup.\n"
        "  Generate one with:  openssl rand -hex 32\n"
        "  Then export:        export RC_P2P_SECRET=<your-secret>"
    )

P2P_SECRET = _P2P_SECRET_RAW
GOSSIP_TTL = 3
SYNC_INTERVAL = 30
MESSAGE_EXPIRY = 300  # 5 minutes
MAX_INV_BATCH = 1000
MAX_GOSSIP_REQUEST_BYTES = 1024 * 1024
MAX_GOSSIP_PAYLOAD_SERIALIZED_BYTES = 256 * 1024
MAX_GOSSIP_PAYLOAD_DEPTH = 16
MAX_GOSSIP_PAYLOAD_OBJECT_KEYS = 256
MAX_GOSSIP_PAYLOAD_TOTAL_KEYS = 2048
MAX_GOSSIP_PAYLOAD_LIST_ITEMS = 2048
MAX_GOSSIP_PAYLOAD_STRING_BYTES = 8192
DB_PATH = os.environ.get("RUSTCHAIN_DB", "/root/rustchain/rustchain_v2.db")


MIN_P2P_PROTOCOL_VERSION = 1
MAX_P2P_PROTOCOL_VERSION = 10
MIN_P2P_K_BUCKET_SIZE = 1
MAX_P2P_K_BUCKET_SIZE = 1000
MIN_P2P_PING_INTERVAL = 5
MAX_P2P_PING_INTERVAL = 3600
MIN_P2P_HANDSHAKE_TIMEOUT = 1
MAX_P2P_HANDSHAKE_TIMEOUT = 120
_HANDSHAKE_BOUNDS = {
    "protocol_version": (MIN_P2P_PROTOCOL_VERSION, MAX_P2P_PROTOCOL_VERSION),
    "k_bucket_size": (MIN_P2P_K_BUCKET_SIZE, MAX_P2P_K_BUCKET_SIZE),
    "ping_interval": (MIN_P2P_PING_INTERVAL, MAX_P2P_PING_INTERVAL),
    "timeout": (MIN_P2P_HANDSHAKE_TIMEOUT, MAX_P2P_HANDSHAKE_TIMEOUT),
}


def _bounded_int(value: Any, default: int, min_value: int, max_value: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return min(max(parsed, min_value), max_value)


# PEER_ANNOUNCE limits. Announced peers are a convenience for NAT-discovered
# URLs; the peers a node was started with are its trust anchor. Announced
# peers also count toward epoch-vote quorum (known_nodes / total_nodes), so
# the table must stay small and must never be rewritable from the wire.
DEFAULT_P2P_MAX_PEERS = 32
MIN_P2P_MAX_PEERS = 1
MAX_P2P_MAX_PEERS = 256
# Cap on the peer table as far as PEER_ANNOUNCE can grow it: an announce is
# refused once the table holds max(P2P_MAX_PEERS, number of configured peers)
# entries. Configured (startup) peers are never dropped to fit the cap: they
# are the consensus membership, and every node must compute leader and quorum
# from the same list. A configured list longer than the cap only means there
# is no room for announced peers (GossipLayer.__init__ logs one warning).
P2P_MAX_PEERS = _bounded_int(
    os.environ.get("RC_P2P_MAX_PEERS"),
    DEFAULT_P2P_MAX_PEERS,
    MIN_P2P_MAX_PEERS,
    MAX_P2P_MAX_PEERS,
)


def _env_enabled(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower() in {"1", "true", "yes", "on"}


# PEER_ANNOUNCE is OFF unless RC_P2P_ACCEPT_ANNOUNCE=1.
#
# In shared-secret (HMAC) signing mode the sender id of a gossip message is
# whatever the sender writes: every holder of the fleet secret can sign as any
# id. An announce therefore cannot prove who is announcing, and a secret holder
# can fill the peer table with invented ids, claim an id before its real owner
# does, and grow the node count that epoch-vote quorum is computed from. So by
# default a node neither accepts announcements nor sends its own; its peers are
# the ones it was configured with.
#
# With RC_P2P_ACCEPT_ANNOUNCE=1:
#   * signing mode dual / ed25519 / strict: an announce is accepted only when
#     it carries an Ed25519 signature that verifies against the sender's key in
#     the root-signed peer registry (an HMAC-only announce is refused);
#   * signing mode hmac: announces are accepted on the shared secret alone.
#     That is the unauthenticated behaviour described above; the operator has
#     opted into it and a warning is logged at startup.
P2P_ACCEPT_ANNOUNCE = _env_enabled(os.environ.get("RC_P2P_ACCEPT_ANNOUNCE", "0"))
# Refused-announce logging: one line per sender per interval, and at most this
# many distinct senders tracked, so forged sender ids cannot flood the log.
ANNOUNCE_REFUSAL_LOG_INTERVAL = 300
ANNOUNCE_REFUSAL_LOG_SENDERS = 64
# One PEER_ANNOUNCE message introduces at most this many peers (the sender).
MAX_PEER_ANNOUNCE_PEERS_PER_MESSAGE = 1
MAX_PEER_URL_LENGTH = 256
MAX_PEER_ID_LENGTH = 128
# Payload keys a single-peer announce may carry. Anything else (for example a
# batched "peers" list) is refused rather than silently ignored.
_PEER_ANNOUNCE_ALLOWED_KEYS = frozenset({"node_id", "url"})
# One DNS label of an announced host: letters, digits, "-" and "_" only.
_PEER_HOST_LABEL_RE = re.compile(r"^[a-z0-9_]([a-z0-9_-]{0,61}[a-z0-9_])?$")


# IPv6 ranges that carry an IPv4 address a translator will connect to.
_NAT64_WELL_KNOWN_NET = ipaddress.ip_network("64:ff9b::/96")      # RFC 6052
_NAT64_LOCAL_USE_NET = ipaddress.ip_network("64:ff9b:1::/48")     # RFC 8215
_SIIT_TRANSLATABLE_NET = ipaddress.ip_network("::ffff:0:0:0/96")  # RFC 2765 ::ffff:0:a.b.c.d
_RFC6052_PREFIX_LENGTHS = (32, 40, 48, 56, 64, 96)


def _rfc6052_embedded_ipv4(value: int, prefix_len: int) -> ipaddress.IPv4Address:
    """IPv4 address embedded in the IPv6 integer ``value`` (RFC 6052 2.2).

    The 32 IPv4 bits follow the prefix and skip bits 64-71 (the "u" octet).
    """
    octets = value.to_bytes(16, "big")
    payload = octets[prefix_len // 8:8] + octets[9:] if prefix_len < 96 else octets[12:]
    return ipaddress.IPv4Address(payload[:4])


def _peer_host_refused(host: Any) -> bool:
    """True when an announced peer host must be refused.

    ``host`` is a URL host with any IPv6 brackets already removed. Refused:
    anything that is not a plain ASCII DNS name or a canonical IP literal,
    ``localhost``, the legacy numeric IPv4 spellings a resolver still maps to
    an address (``2130706433``, ``0x7f.1``, ``0177.0.0.1``, ``127.1``), and
    any address that is loopback, unspecified, link-local, multicast or
    reserved, including an IPv4 address embedded in an IPv6 one
    (IPv4-mapped, IPv4-compatible, IPv4-translatable/SIIT, 6to4, Teredo,
    NAT64 well-known prefix, NAT64 local-use prefix).
    """
    if not isinstance(host, str):
        return True
    host = host.lower()
    if host.endswith("."):
        host = host[:-1]  # one root dot only; "a.." has an empty label
    if not host or len(host) > 253:
        return True
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is None:
        labels = host.split(".")
        if any(not _PEER_HOST_LABEL_RE.match(label) for label in labels):
            return True  # also catches "%", ":" and anything non-ASCII
        # No real DNS name ends in a numeric or hex label; these are the
        # inet_aton() spellings of an IPv4 address.
        last_label = labels[-1]
        return last_label.isdigit() or last_label.startswith("0x")

    candidates = [ip]
    if ip.version == 6:
        value = int(ip)
        embedded = [ip.ipv4_mapped, ip.sixtofour]
        if ip.teredo is not None:
            embedded.extend(ip.teredo)
        if 1 < value < 2 ** 32:  # deprecated IPv4-compatible ::a.b.c.d
            embedded.append(ipaddress.IPv4Address(value))
        if ip in _NAT64_WELL_KNOWN_NET or ip in _SIIT_TRANSLATABLE_NET:
            embedded.append(ipaddress.IPv4Address(value & 0xFFFFFFFF))
        if ip in _NAT64_LOCAL_USE_NET:
            # The operator of the translator picks the prefix length and this
            # node cannot know it, so every RFC 6052 reading is checked and
            # one local or reserved result is enough to refuse.
            embedded.extend(
                _rfc6052_embedded_ipv4(value, prefix_len)
                for prefix_len in _RFC6052_PREFIX_LENGTHS
            )
        candidates.extend(addr for addr in embedded if addr is not None)
    for addr in candidates:
        if addr.is_loopback or addr.is_unspecified or addr.is_link_local or addr.is_multicast:
            return True
        if addr.version == 4 and addr.is_reserved:
            return True
    return False


def _requests_view_of_peer_url(peer_url: str) -> Optional[Tuple[str, str, Optional[int]]]:
    """(scheme, host, port) of the URL ``requests`` will really connect to.

    _send_to_peer() posts to ``f"{peer_url}/p2p/gossip"``. requests rewrites
    the URL before connecting (it decodes percent-escapes of unreserved
    characters and IDNA-encodes the host), so the host that validation looked
    at and the host that is dialled can differ. This returns the dialled one.
    """
    try:
        from requests.models import PreparedRequest
        from urllib3.util import parse_url

        prepared = PreparedRequest()
        prepared.prepare_url(f"{peer_url}/p2p/gossip", None)
        target = parse_url(prepared.url)
        host = target.host or ""
        if host.startswith("[") and host.endswith("]"):
            host = host[1:-1]
        return (target.scheme or "").lower(), host.lower(), target.port
    except Exception:
        return None


P2P_PROTOCOL_VERSION = _bounded_int(
    os.environ.get("RC_P2P_PROTOCOL_VERSION"),
    1,
    MIN_P2P_PROTOCOL_VERSION,
    MAX_P2P_PROTOCOL_VERSION,
)
P2P_K_BUCKET_SIZE = _bounded_int(
    os.environ.get("RC_P2P_K_BUCKET_SIZE"),
    20,
    MIN_P2P_K_BUCKET_SIZE,
    MAX_P2P_K_BUCKET_SIZE,
)
P2P_PING_INTERVAL = _bounded_int(
    os.environ.get("RC_P2P_PING_INTERVAL"),
    SYNC_INTERVAL,
    MIN_P2P_PING_INTERVAL,
    MAX_P2P_PING_INTERVAL,
)
P2P_HANDSHAKE_TIMEOUT = _bounded_int(
    os.environ.get("RC_P2P_HANDSHAKE_TIMEOUT"),
    10,
    MIN_P2P_HANDSHAKE_TIMEOUT,
    MAX_P2P_HANDSHAKE_TIMEOUT,
)
_HANDSHAKE_FIELDS = (
    "protocol_version",
    "k_bucket_size",
    "ping_interval",
    "timeout",
)


def local_handshake_params() -> Dict[str, int]:
    """Return the local P2P compatibility parameters advertised to peers."""
    return {
        "protocol_version": P2P_PROTOCOL_VERSION,
        "k_bucket_size": P2P_K_BUCKET_SIZE,
        "ping_interval": P2P_PING_INTERVAL,
        "timeout": P2P_HANDSHAKE_TIMEOUT,
    }


def _normalise_handshake_params(
    params: Optional[Dict],
    defaults: Dict[str, int],
) -> Dict[str, int]:
    params = params if isinstance(params, dict) else {}
    return {
        field: _bounded_int(
            params.get(field),
            defaults[field],
            *_HANDSHAKE_BOUNDS[field],
        )
        for field in _HANDSHAKE_FIELDS
    }


def negotiate_handshake_params(local: Dict, remote: Optional[Dict]) -> Dict[str, int]:
    """Choose compatible P2P parameters for a local/remote handshake pair."""
    local_values = _normalise_handshake_params(local, local_handshake_params())
    remote_values = _normalise_handshake_params(remote, local_values)
    return {
        "protocol_version": min(
            local_values["protocol_version"],
            remote_values["protocol_version"],
        ),
        "k_bucket_size": min(
            local_values["k_bucket_size"],
            remote_values["k_bucket_size"],
        ),
        "ping_interval": min(
            local_values["ping_interval"],
            remote_values["ping_interval"],
        ),
        "timeout": max(local_values["timeout"], remote_values["timeout"]),
    }


def handshake_mismatches(
    local: Dict,
    remote: Optional[Dict],
) -> Dict[str, Dict[str, int]]:
    """Return advertised handshake fields where local and remote disagree."""
    if not isinstance(remote, dict):
        return {}
    local_values = _normalise_handshake_params(local, local_handshake_params())
    remote_values = _normalise_handshake_params(remote, local_values)
    return {
        field: {"local": local_values[field], "remote": remote_values[field]}
        for field in _HANDSHAKE_FIELDS
        if field in remote and local_values[field] != remote_values[field]
    }


def _validate_gossip_payload_value(
    value: Any,
    *,
    depth: int = 0,
    counters: Optional[Dict[str, int]] = None,
) -> None:
    """Reject oversized JSON payload trees before signature serialization."""
    if counters is None:
        counters = {"keys": 0}
    if depth > MAX_GOSSIP_PAYLOAD_DEPTH:
        raise ValueError("gossip payload exceeds maximum depth")

    if isinstance(value, dict):
        if len(value) > MAX_GOSSIP_PAYLOAD_OBJECT_KEYS:
            raise ValueError("gossip payload object has too many keys")
        counters["keys"] += len(value)
        if counters["keys"] > MAX_GOSSIP_PAYLOAD_TOTAL_KEYS:
            raise ValueError("gossip payload has too many keys")
        for key, child in value.items():
            if not isinstance(key, str):
                raise ValueError("gossip payload keys must be strings")
            if len(key.encode("utf-8")) > MAX_GOSSIP_PAYLOAD_STRING_BYTES:
                raise ValueError("gossip payload key is too large")
            _validate_gossip_payload_value(
                child,
                depth=depth + 1,
                counters=counters,
            )
        return

    if isinstance(value, list):
        if len(value) > MAX_GOSSIP_PAYLOAD_LIST_ITEMS:
            raise ValueError("gossip payload list is too large")
        for child in value:
            _validate_gossip_payload_value(
                child,
                depth=depth + 1,
                counters=counters,
            )
        return

    if isinstance(value, str):
        if len(value.encode("utf-8")) > MAX_GOSSIP_PAYLOAD_STRING_BYTES:
            raise ValueError("gossip payload string is too large")
        return

    if isinstance(value, bool) or value is None or isinstance(value, int):
        return

    if isinstance(value, float):
        if not (float("-inf") < value < float("inf")):
            raise ValueError("gossip payload float must be finite")
        return

    raise ValueError("gossip payload contains unsupported JSON value")


def validate_gossip_payload(payload: Any) -> str:
    """Validate an untrusted gossip payload and return canonical JSON."""
    if not isinstance(payload, dict):
        raise ValueError("invalid gossip message payload")
    _validate_gossip_payload_value(payload)
    try:
        payload_json = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid gossip message payload") from exc
    if len(payload_json.encode("utf-8")) > MAX_GOSSIP_PAYLOAD_SERIALIZED_BYTES:
        raise ValueError("gossip payload exceeds maximum serialized size")
    return payload_json

# TLS verification: defaults to True (secure).
# Set RUSTCHAIN_TLS_VERIFY=false only for local development with self-signed certs.
# Prefer RUSTCHAIN_CA_BUNDLE to point at a pinned CA/cert file instead of disabling.
_tls_verify_env = os.environ.get("RUSTCHAIN_TLS_VERIFY", "true").strip().lower()
_ca_bundle = os.environ.get("RUSTCHAIN_CA_BUNDLE", "").strip()
if _ca_bundle and os.path.isfile(_ca_bundle):
    TLS_VERIFY = _ca_bundle          # Path to pinned cert / CA bundle
elif _tls_verify_env in ("false", "0", "no"):
    TLS_VERIFY = False                # Explicit opt-out (dev only)
else:
    TLS_VERIFY = True                 # Default: full CA verification

logging.basicConfig(level=logging.INFO, format='%(asctime)s [P2P] %(message)s')
logger = logging.getLogger(__name__)


# =============================================================================
# P2P TRANSPORT AUTHENTICATION (request HMAC; replaces raw X-P2P-Key)
# =============================================================================
#
# Before: every authenticated /p2p/* request carried `X-P2P-Key: <RC_P2P_SECRET>`
# and the receiver compared it to its own secret. Peers talk over plain
# http://<ip>:8099, so the fleet secret crossed the network in cleartext on
# every gossip and every 30s sync.
#
# Now: the sender signs each request and the secret never leaves the node.
#
#   X-P2P-Ts:    unix seconds
#   X-P2P-Nonce: 32 hex chars, single use
#   X-P2P-Sig:   hex HMAC-SHA256(RC_P2P_SECRET, canonical)
#
#   canonical = "rc-p2p-v1\n" METHOD "\n" PATH[?QUERY] "\n" sha256hex(BODY)
#               "\n" TS "\n" NONCE "\n" TARGET_HOSTNAME
#
# TARGET_HOSTNAME is the lowercase hostname/IP of the URL the sender called,
# without port. The port is left out because nginx's `$host` drops it.
# The receiver checks it against its OWN names, taken from RC_P2P_SELF_URLS
# (comma-separated URLs this node is reached at; the same variable the block
# sync auth uses) plus RC_P2P_ACCEPT_HOSTS (extra bare names/IPs). Only then
# can a request captured on its way to node A not be replayed against node B.
# If neither is set, the receiver falls back to its Host header. That keeps
# zero-config nodes working, but the Host header is chosen by the client, so
# in that mode a captured request CAN be replayed to another node (with a
# forged Host) within the window. Set RC_P2P_SELF_URLS before turning the
# legacy flags off.
#
# The receiver checks: |now - ts| <= P2P_AUTH_WINDOW_S, constant-time
# signature compare, and the nonce was not seen before (shared SQLite table
# so all gunicorn workers see it; if that DB is unusable the request is
# refused, never checked against a per-process cache).
#
# ROLLOUT (two steps, because external peers may run older code):
#   Step 1  Deploy this code everywhere. Both legacy flags default ON, so
#           an upgraded node still interoperates with every old peer:
#           receivers accept the new headers or the legacy X-P2P-Key
#           (RC_P2P_ACCEPT_LEGACY_KEY) and log a rate-limited deprecation
#           warning naming each peer IP that still uses the raw key; senders
#           send the HMAC headers AND the raw key (RC_P2P_SEND_LEGACY_KEY),
#           because old receivers check only X-P2P-Key. Upgraded receivers
#           verify the HMAC first and ignore the legacy header.
#   Step 1b Once two nodes both run this code, narrow the raw key to the
#           peers that still need it: RC_P2P_SEND_LEGACY_KEY=<host,host>
#           (comma-separated hostnames/IPs of un-upgraded peers).
#   Step 2  When no deprecation warnings appear any more, set
#           RC_P2P_SEND_LEGACY_KEY=0 and RC_P2P_ACCEPT_LEGACY_KEY=0 on every
#           node. A later release should flip both defaults to 0 and remove
#           the legacy path, then rotate RC_P2P_SECRET, because the old value
#           has been on the wire.
# =============================================================================

P2P_AUTH_VERSION = "rc-p2p-v1"
P2P_AUTH_WINDOW_S = 300
P2P_LEGACY_WARN_INTERVAL_S = 300
_HEX_CHARS = set("0123456789abcdef")


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def p2p_accept_legacy_key() -> bool:
    """Receiver: still accept the raw X-P2P-Key header (rollout window)."""
    return _env_flag("RC_P2P_ACCEPT_LEGACY_KEY", True)


def p2p_send_legacy_key(host: str = "") -> bool:
    """Sender: also send the raw X-P2P-Key header to un-upgraded peers.

    RC_P2P_SEND_LEGACY_KEY:
      unset          -> True (rollout step 1: old receivers only check
                        X-P2P-Key, so a sender that drops it goes dark
                        toward every peer that is not upgraded yet)
      1/true/yes/on  -> True for every peer
      0/false/no/off -> never (step 2, once every peer is upgraded)
      host1,host2    -> only for those peer hostnames/IPs (e.g. the
                        external peers still on old code), so upgraded
                        peers get the HMAC headers alone
    """
    raw = (os.environ.get("RC_P2P_SEND_LEGACY_KEY") or "").strip().lower()
    if raw == "":
        return True
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    target = _canonical_hostname(host)
    return bool(target) and target in {
        _canonical_hostname(h) for h in raw.split(",") if h.strip()
    }


def _canonical_hostname(host: str) -> str:
    """Lowercase hostname/IP without port or IPv6 brackets."""
    host = (host or "").strip().lower()
    if host.startswith("["):
        end = host.find("]")
        return host[1:end] if end != -1 else host[1:]
    if host.count(":") == 1:
        host = host.split(":", 1)[0]
    return host.rstrip(".")


_host_unbound_warned = False


def _p2p_self_hosts() -> Set[str]:
    """This node's own names: RC_P2P_SELF_URLS hostnames + RC_P2P_ACCEPT_HOSTS."""
    hosts: Set[str] = set()
    for url in os.environ.get("RC_P2P_SELF_URLS", "").split(","):
        url = url.strip()
        if url:
            name = urlparse(url if "://" in url else f"//{url}").hostname
            if name:
                hosts.add(_canonical_hostname(name))
    for extra in os.environ.get("RC_P2P_ACCEPT_HOSTS", "").split(","):
        if extra.strip():
            hosts.add(_canonical_hostname(extra))
    return hosts


def p2p_canonical_request(method: str, path: str, body: bytes, ts: str,
                          nonce: str, host: str) -> bytes:
    return "\n".join([
        P2P_AUTH_VERSION,
        method.upper(),
        path or "/",
        hashlib.sha256(body or b"").hexdigest(),
        str(ts),
        nonce,
        _canonical_hostname(host),
    ]).encode("utf-8")


def p2p_request_signature(secret: str, method: str, path: str, body: bytes,
                          ts: str, nonce: str, host: str) -> str:
    return hmac.new(
        secret.encode("utf-8"),
        p2p_canonical_request(method, path, body, ts, nonce, host),
        hashlib.sha256,
    ).hexdigest()


def p2p_auth_headers(method: str, url: str, body: bytes = b"",
                     secret: Optional[str] = None) -> Dict[str, str]:
    """Headers authenticating one outgoing request to `url` with `body`.

    The raw secret is added (as legacy X-P2P-Key) only while
    p2p_send_legacy_key() says the target may still run old code.
    """
    secret = P2P_SECRET if secret is None else secret
    parsed = urlparse(url)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    ts = str(int(time.time()))
    nonce = secrets.token_hex(16)
    headers = {
        "X-P2P-Ts": ts,
        "X-P2P-Nonce": nonce,
        "X-P2P-Sig": p2p_request_signature(
            secret, method, path, body, ts, nonce, parsed.hostname or ""),
    }
    if p2p_send_legacy_key(parsed.hostname or ""):
        headers["X-P2P-Key"] = secret
    return headers


class NonceStoreUnavailable(Exception):
    """The shared nonce table cannot be checked; the request must be refused."""


class P2PNonceStore:
    """Single-use nonce registry shared by all workers via SQLite.

    With a db_path the shared table is the only store. If it cannot be used
    (at startup or later) the request is refused, never checked against a
    per-process cache: the other gunicorn workers cannot see that cache, so
    the same signed request would be accepted once per worker. The table is
    created lazily, so a DB that is briefly unusable at startup is picked up
    again once it recovers. With db_path=None (single process, tests) the
    in-memory cache is the store.
    """

    def __init__(self, db_path: Optional[str], ttl: int = 2 * P2P_AUTH_WINDOW_S):
        self.db_path = db_path
        self.ttl = ttl
        self._mem = TTLCache(ttl=ttl, max_size=100000)
        self._lock = threading.Lock()
        self._db_ok = False
        self._last_prune = 0.0
        # Only None means "no shared DB". An empty path is a misconfigured DB,
        # not a request for memory (and sqlite3.connect("") would open a new
        # private temp DB per call, which never sees a replay).
        self._use_db = db_path is not None
        if self._use_db:
            self._ensure_table()

    def _connect(self):
        return closing(sqlite3.connect(self.db_path, timeout=5))

    def _ensure_table(self) -> bool:
        """Create the shared table once; retried on each request until it works."""
        if self._db_ok:
            return True
        if not self.db_path:
            logger.warning("P2P nonce store: DB path is empty; "
                           "rejecting signed P2P requests")
            return False
        try:
            with self._connect() as conn, conn:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS p2p_auth_nonces "
                    "(nonce TEXT PRIMARY KEY, ts INTEGER NOT NULL)")
            self._db_ok = True
        except Exception as e:
            logger.warning(f"P2P nonce store: DB unavailable ({e}); "
                           "rejecting signed P2P requests until it is reachable")
        return self._db_ok

    def check_and_add(self, nonce: str) -> bool:
        """True if the nonce is new (and is now recorded), False on replay.

        Raises NonceStoreUnavailable if the shared DB cannot be checked."""
        now = int(time.time())
        if self._use_db:
            if not self._ensure_table():
                raise NonceStoreUnavailable("shared nonce table not available")
            try:
                with self._connect() as conn, conn:
                    if now - self._last_prune > 60:
                        conn.execute("DELETE FROM p2p_auth_nonces WHERE ts < ?",
                                     (now - self.ttl,))
                        self._last_prune = now
                    cur = conn.execute(
                        "INSERT OR IGNORE INTO p2p_auth_nonces (nonce, ts) VALUES (?, ?)",
                        (nonce, now))
                    return cur.rowcount == 1
            except Exception as e:
                logger.warning(f"P2P nonce store DB error ({e}); rejecting request")
                raise NonceStoreUnavailable(str(e)) from e
        with self._lock:
            if self._mem.contains(nonce):
                return False
            self._mem.add(nonce)
            return True


def verify_p2p_request_auth(method: str, path: str, body: bytes, host: str,
                            headers, nonce_store: P2PNonceStore,
                            secret: Optional[str] = None,
                            now: Optional[int] = None) -> Tuple[bool, str]:
    """Verify the X-P2P-Sig/Ts/Nonce headers. Returns (ok, reason)."""
    secret = P2P_SECRET if secret is None else secret
    sig = (headers.get("X-P2P-Sig") or "").strip().lower()
    ts_raw = (headers.get("X-P2P-Ts") or "").strip()
    nonce = (headers.get("X-P2P-Nonce") or "").strip().lower()
    if not sig:
        return False, "missing_signature"
    # HMAC-SHA256 hex is exactly 64 hex chars. Checking that first also keeps
    # non-ASCII header bytes away from hmac.compare_digest (TypeError -> 500).
    if len(sig) != 64 or not set(sig) <= _HEX_CHARS:
        return False, "bad_signature"
    if not ts_raw or not nonce:
        return False, "missing_ts_or_nonce"
    if not (16 <= len(nonce) <= 64) or not set(nonce) <= _HEX_CHARS:
        return False, "bad_nonce"
    try:
        ts = int(ts_raw)
    except ValueError:
        return False, "bad_timestamp"
    now = int(time.time()) if now is None else now
    if abs(now - ts) > P2P_AUTH_WINDOW_S:
        return False, "stale_timestamp"

    hosts = _p2p_self_hosts()
    if not os.environ.get("RC_P2P_SELF_URLS", "").strip():
        # No configured identity: trust the (client-chosen) Host header.
        # See "TARGET_HOSTNAME" above for what that gives up.
        global _host_unbound_warned
        if not _host_unbound_warned:
            _host_unbound_warned = True
            logger.warning("RC_P2P_SELF_URLS is not set: P2P request signatures are "
                           "bound to the request's Host header, so a captured request "
                           "can be replayed to another node. Set RC_P2P_SELF_URLS.")
        hosts.add(_canonical_hostname(host))
    if not any(
        hmac.compare_digest(
            sig, p2p_request_signature(secret, method, path, body, ts_raw, nonce, h))
        for h in hosts
    ):
        return False, "bad_signature"
    # Record the nonce only after the signature checks out, so unauthenticated
    # traffic cannot fill the table or burn a legitimate peer's nonce.
    try:
        fresh = nonce_store.check_and_add(nonce)
    except NonceStoreUnavailable:
        return False, "nonce_store_unavailable"
    if not fresh:
        return False, "replayed_nonce"
    return True, "ok"


def _gossip_body(msg) -> bytes:
    """Serialize a gossip message exactly once so the signed bytes are sent."""
    return json.dumps(msg.to_dict(), allow_nan=False).encode("utf-8")


def _gossip_post_headers(url: str, body: bytes) -> Dict[str, str]:
    headers = {"Content-Type": "application/json"}
    headers.update(p2p_auth_headers("POST", url, body))
    return headers


# =============================================================================
# MESSAGE TYPES
# =============================================================================

class MessageType(Enum):
    # Discovery & Health
    PING = "ping"
    PONG = "pong"
    PEER_ANNOUNCE = "peer_announce"
    PEER_LIST_REQ = "peer_list_req"
    PEER_LIST = "peer_list"

    # Inventory Announcements (INV-style, hash only)
    INV_ATTESTATION = "inv_attest"
    INV_EPOCH = "inv_epoch"
    INV_BALANCE = "inv_balance"

    # Data Requests (GETDATA-style)
    GET_ATTESTATION = "get_attest"
    GET_EPOCH = "get_epoch"
    GET_BALANCES = "get_balances"
    GET_STATE = "get_state"

    # Data Responses
    ATTESTATION = "attestation"
    EPOCH_DATA = "epoch_data"
    BALANCES = "balances"
    STATE = "state"

    # Epoch Consensus
    EPOCH_PROPOSE = "epoch_propose"
    EPOCH_VOTE = "epoch_vote"
    EPOCH_COMMIT = "epoch_commit"


@dataclass
class GossipMessage:
    """Base gossip message structure"""
    msg_type: str
    msg_id: str
    sender_id: str
    timestamp: int
    ttl: int
    signature: str
    payload: Dict

    def to_dict(self) -> Dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict) -> 'GossipMessage':
        """Validate and construct a gossip message from untrusted JSON."""
        if not isinstance(data, dict):
            raise ValueError("invalid gossip message: expected object")

        required = {
            "msg_type",
            "msg_id",
            "sender_id",
            "timestamp",
            "ttl",
            "signature",
            "payload",
        }
        if set(data) != required:
            raise ValueError("invalid gossip message fields")

        msg_type = data["msg_type"]
        if not isinstance(msg_type, str) or msg_type not in {m.value for m in MessageType}:
            raise ValueError("invalid gossip message type")

        def require_string(name: str, max_len: int) -> str:
            value = data[name]
            if not isinstance(value, str) or not value or len(value) > max_len:
                raise ValueError(f"invalid gossip message {name}")
            return value

        msg_id = require_string("msg_id", 128)
        sender_id = require_string("sender_id", 128)
        signature = require_string("signature", 4096)

        timestamp = data["timestamp"]
        if isinstance(timestamp, bool) or not isinstance(timestamp, int) or timestamp < 0:
            raise ValueError("invalid gossip message timestamp")

        ttl = data["ttl"]
        if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl < 0 or ttl > GOSSIP_TTL:
            raise ValueError("invalid gossip message ttl")

        payload = data["payload"]
        validate_gossip_payload(payload)

        return cls(
            msg_type=msg_type,
            msg_id=msg_id,
            sender_id=sender_id,
            timestamp=timestamp,
            ttl=ttl,
            signature=signature,
            payload=payload,
        )

    def compute_hash(self) -> str:
        """Compute hash of message content for deduplication"""
        content = f"{self.msg_type}:{self.sender_id}:{json.dumps(self.payload, sort_keys=True)}"
        return hashlib.sha256(content.encode()).hexdigest()[:32]


# =============================================================================
# CRDT IMPLEMENTATIONS
# =============================================================================

class LWWRegister:
    """
    Last-Write-Wins Register for attestations.
    The value with the highest timestamp wins.
    """

    def __init__(self):
        self.data: Dict[str, Tuple[int, Dict]] = {}  # key -> (timestamp, value)

    def set(self, key: str, value: Dict, timestamp: int):
        """Set value if timestamp is newer"""
        if key not in self.data or timestamp > self.data[key][0]:
            self.data[key] = (timestamp, value)
            return True
        return False

    def get(self, key: str) -> Optional[Dict]:
        """Get current value"""
        if key in self.data:
            return self.data[key][1]
        return None

    def merge(self, other: 'LWWRegister'):
        """Merge another LWW register into this one"""
        for key, (ts, value) in other.data.items():
            self.set(key, value, ts)

    def to_dict(self) -> Dict:
        return {k: {"ts": ts, "value": v} for k, (ts, v) in self.data.items()}

    @classmethod
    def from_dict(cls, data: Dict) -> 'LWWRegister':
        reg = cls()
        for k, v in data.items():
            reg.data[k] = (v["ts"], v["value"])
        return reg


class PNCounter:
    """
    Positive-Negative Counter for balances.
    Tracks increments and decrements per node for conflict-free merging.
    """

    def __init__(self):
        # miner_id -> {node_id: total_amount}
        self.increments: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
        self.decrements: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))

    def credit(self, miner_id: str, node_id: str, amount: int):
        """Record a credit (reward)"""
        self.increments[miner_id][node_id] += amount

    def debit(self, miner_id: str, node_id: str, amount: int):
        """Record a debit (withdrawal)"""
        self.decrements[miner_id][node_id] += amount

    def get_balance(self, miner_id: str) -> int:
        """Compute current balance from CRDT state"""
        incr = sum(self.increments.get(miner_id, {}).values())
        decr = sum(self.decrements.get(miner_id, {}).values())
        return incr - decr

    def get_all_balances(self) -> Dict[str, int]:
        """Get all miner balances"""
        all_miners = set(self.increments.keys()) | set(self.decrements.keys())
        return {m: self.get_balance(m) for m in all_miners}

    def merge(self, other: 'PNCounter'):
        """Merge remote state - take max for each (node_id, miner_id) pair"""
        for miner_id, node_amounts in other.increments.items():
            for node_id, amount in node_amounts.items():
                self.increments[miner_id][node_id] = max(
                    self.increments[miner_id][node_id], amount
                )

        for miner_id, node_amounts in other.decrements.items():
            for node_id, amount in node_amounts.items():
                self.decrements[miner_id][node_id] = max(
                    self.decrements[miner_id][node_id], amount
                )

    def to_dict(self) -> Dict:
        return {
            "increments": {k: dict(v) for k, v in self.increments.items()},
            "decrements": {k: dict(v) for k, v in self.decrements.items()}
        }

    @classmethod
    def from_dict(cls, data: Dict) -> 'PNCounter':
        counter = cls()
        for miner_id, nodes in data.get("increments", {}).items():
            for node_id, amount in nodes.items():
                counter.increments[miner_id][node_id] = amount
        for miner_id, nodes in data.get("decrements", {}).items():
            for node_id, amount in nodes.items():
                counter.decrements[miner_id][node_id] = amount
        return counter


class GSet:
    """
    Grow-only Set for settled epochs.
    Once an epoch is settled, it can never be unsettled.
    """

    def __init__(self):
        self.items: Set[int] = set()
        self.metadata: Dict[int, Dict] = {}  # epoch -> {settled_ts, merkle_root, ...}

    def add(self, epoch: int, metadata: Dict = None):
        """Add epoch to settled set"""
        self.items.add(epoch)
        if metadata:
            self.metadata[epoch] = metadata

    def contains(self, epoch: int) -> bool:
        return epoch in self.items

    def merge(self, other: 'GSet'):
        """Merge another G-Set - union operation"""
        self.items |= other.items
        for epoch, meta in other.metadata.items():
            if epoch not in self.metadata:
                self.metadata[epoch] = meta

    def to_dict(self) -> Dict:
        return {
            "epochs": list(self.items),
            "metadata": self.metadata
        }

    @classmethod
    def from_dict(cls, data: Dict) -> 'GSet':
        gset = cls()
        gset.items = set(data.get("epochs", []))
        gset.metadata = data.get("metadata", {})
        return gset


# =============================================================================
# GOSSIP LAYER
# =============================================================================

class GossipLayer:
    """
    Gossip protocol implementation with INV/GETDATA model.
    """

    def __init__(self, node_id: str, peers: Dict[str, str], db_path: str = DB_PATH):
        self.node_id = node_id
        # Peers this node was configured with at startup. A PEER_ANNOUNCE can
        # never replace or re-point one of these ids.
        self._static_peers: Dict[str, str] = dict(peers)
        # Configured peers are always kept in full, whatever RC_P2P_MAX_PEERS
        # says: they are the voter set, and a node that dropped some would
        # pick leaders and count quorum from a different list than its peers.
        # The cap only limits what PEER_ANNOUNCE may add on top.
        if len(peers) > P2P_MAX_PEERS:
            logger.warning(
                "[P2P] %d peers configured but RC_P2P_MAX_PEERS=%d: all %d "
                "configured peers are kept, and no announced peer will be "
                "accepted. Raise RC_P2P_MAX_PEERS (max %d) to leave room for "
                "announced peers.",
                len(peers), P2P_MAX_PEERS, len(peers), MAX_P2P_MAX_PEERS,
            )
        self.peers = peers  # peer_id -> url
        # sender_id -> monotonic time a refused announce was last logged.
        self._announce_refusal_logged: "OrderedDict[str, float]" = OrderedDict()
        self._announce_refusals_unlogged = 0
        self.db_path = db_path
        self.seen_messages: TTLCache = TTLCache(ttl=3600, max_size=10000)
        self.message_queue: List[GossipMessage] = []
        self.lock = threading.Lock()

        # CRDT state
        self.attestation_crdt = LWWRegister()
        self.balance_crdt = PNCounter()
        self.epoch_crdt = GSet()
        self._epoch_votes: Dict[Tuple[int, str], Dict[str, str]] = {}

        # Phase F (#2256): per-peer Ed25519 identity, dual-mode signing.
        # Only loaded/generated when needed by the current signing mode;
        # legacy "hmac" mode does not require cryptography to be installed.
        from p2p_identity import (
            SIGNING_MODE,
            LocalKeypair,
            PeerRegistry,
        )
        self._signing_mode = SIGNING_MODE
        self._keypair: Optional[LocalKeypair] = None
        self._peer_registry: Optional[PeerRegistry] = None
        if self._signing_mode != "hmac":
            self._keypair = LocalKeypair()
            self._peer_registry = PeerRegistry()
            # Prime the keypair + registry so startup surfaces any issues.
            _ = self._keypair.pubkey_hex
            self._peer_registry.load()

        if P2P_ACCEPT_ANNOUNCE and self._signing_mode == "hmac":
            logger.warning(
                "[P2P] RC_P2P_ACCEPT_ANNOUNCE=1 with RC_P2P_SIGNING_MODE=hmac: "
                "peer announcements are accepted on the shared secret alone, so "
                "any secret holder can announce under any node id. Use an "
                "Ed25519 signing mode, or leave announcements off."
            )

        # Load initial state from DB
        self._load_state_from_db()

    @staticmethod
    def _valid_peer_url(peer_url: Any) -> Optional[str]:
        """Return a normalised announced peer URL, or None when unacceptable.

        Accepts only ``http(s)://host[:port][/path]``. Refuses userinfo
        (``https://node2@evil``), query strings and fragments, whitespace and
        control characters, over-long values, unparseable ports, and hosts
        that can only mean "this machine" (loopback, unspecified, link-local,
        multicast) so an announce cannot aim outbound gossip, which carries
        the P2P key header, at a local service.

        The URL must be plain printable ASCII and its authority may not
        contain ``%``: requests decodes ``%31%32%37...`` to ``127...`` before
        connecting, and IDNA-maps non-ASCII hosts (fullwidth digits become
        ASCII ones). Punycode (``xn--``) names are allowed: they are already
        ASCII, requests sends them unchanged, and they can only ever be a DNS
        name, never an IP literal. As a second line the host is checked again
        in the form requests will dial (see _requests_view_of_peer_url), and
        the two forms must name the same host and port.

        The host check is on the literal only: a DNS name is not resolved
        here, so it is a filter for obvious cases, not a complete SSRF
        defence.
        """
        if not isinstance(peer_url, str):
            return None
        peer_url = peer_url.strip().rstrip("/")
        if not peer_url or len(peer_url) > MAX_PEER_URL_LENGTH:
            return None
        if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in peer_url):
            return None
        if "\\" in peer_url:
            return None
        if any(not 0x21 <= ord(ch) <= 0x7E for ch in peer_url):
            return None  # non-ASCII: IDNA / Unicode-digit hosts
        try:
            parsed = urlparse(peer_url)
            port = parsed.port  # raises ValueError on a malformed port
            hostname = parsed.hostname
        except ValueError:
            return None
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return None
        if "@" in parsed.netloc or parsed.username is not None or parsed.password is not None:
            return None
        if parsed.query or parsed.fragment or parsed.params:
            return None
        if not hostname:
            return None
        if port is not None and port == 0:
            return None
        if "%" in parsed.netloc:
            return None  # percent-encoded host, or an IPv6 zone id
        host = hostname.lower()
        if _peer_host_refused(host):
            return None

        # Validation and the real request must agree on where this goes.
        dialled = _requests_view_of_peer_url(peer_url)
        if dialled is None:
            return None
        dialled_scheme, dialled_host, dialled_port = dialled
        if dialled_scheme != parsed.scheme or dialled_port != port:
            return None
        if _peer_host_refused(dialled_host):
            return None
        if dialled_host != host:
            try:
                same = ipaddress.ip_address(dialled_host) == ipaddress.ip_address(host)
            except ValueError:
                same = False
            if not same:
                return None
        return peer_url

    def _load_state_from_db(self):
        """Load existing state into CRDTs and initialize P2P tables"""
        try:
            with sqlite3.connect(self.db_path) as conn:
                # Initialize P2P seen messages table (Issue #2271)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS p2p_seen_messages (
                        msg_id TEXT PRIMARY KEY,
                        ts INTEGER NOT NULL
                    )
                """)
                conn.execute("CREATE INDEX IF NOT EXISTS idx_p2p_seen_ts ON p2p_seen_messages(ts)")
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS p2p_epoch_votes (
                        epoch INTEGER NOT NULL,
                        proposal_hash TEXT NOT NULL,
                        voter TEXT NOT NULL,
                        vote TEXT NOT NULL,
                        ts INTEGER NOT NULL,
                        PRIMARY KEY (epoch, proposal_hash, voter)
                    )
                """)
                conn.execute("CREATE INDEX IF NOT EXISTS idx_p2p_epoch_votes_epoch ON p2p_epoch_votes(epoch)")
                conn.commit()

                # Load attestations
                rows = conn.execute("""
                    SELECT miner, ts_ok, device_family, device_arch, entropy_score
                    FROM miner_attest_recent
                """).fetchall()
                for miner, ts_ok, family, arch, entropy in rows:
                    self.attestation_crdt.set(miner, {
                        "miner": miner,
                        "device_family": family,
                        "device_arch": arch,
                        "entropy_score": entropy or 0
                    }, ts_ok)

                # Load settled epochs
                rows = conn.execute("""
                    SELECT epoch FROM epoch_state WHERE settled = 1
                """).fetchall()
                for (epoch,) in rows:
                    self.epoch_crdt.add(epoch)

                rows = conn.execute("""
                    SELECT epoch, proposal_hash, voter, vote
                    FROM p2p_epoch_votes
                """).fetchall()
                for epoch, proposal_hash, voter, vote in rows:
                    key = (epoch, proposal_hash)
                    self._epoch_votes.setdefault(key, {})[voter] = vote

                logger.info(f"Loaded {len(self.attestation_crdt.data)} attestations, "
                           f"{len(self.epoch_crdt.items)} settled epochs, "
                           f"{sum(len(votes) for votes in self._epoch_votes.values())} epoch votes")
        except Exception as e:
            logger.error(f"Failed to load state from DB: {e}")

    def _sign_message(self, content: str) -> Tuple[str, int]:
        """Generate signature (HMAC, Ed25519, or dual) for message.

        Mode-aware per Phase F:
          - "hmac"     : HMAC only, raw hex (legacy wire format)
          - "dual"     : HMAC + Ed25519, JSON-packed
          - "ed25519"  : Ed25519 only, JSON-packed (HMAC still verified if present)
          - "strict"   : Ed25519 only, JSON-packed (HMAC rejected)
        """
        timestamp = int(time.time())
        message = f"{content}:{timestamp}"
        mode = self._signing_mode

        hmac_sig: Optional[str] = None
        ed25519_sig: Optional[str] = None

        if mode in ("hmac", "dual"):
            hmac_sig = hmac.new(
                P2P_SECRET.encode(), message.encode(), hashlib.sha256
            ).hexdigest()

        if mode in ("dual", "ed25519", "strict") and self._keypair is not None:
            ed25519_sig = self._keypair.sign(message.encode())

        from p2p_identity import pack_signature
        return pack_signature(hmac_sig, ed25519_sig), timestamp

    def _verify_signature(self, content: str, signature: str, timestamp: int) -> bool:
        """Verify a message signature.

        Phase F: accepts HMAC and/or Ed25519 per current signing mode.
        Timestamp freshness is always enforced.
        """
        if abs(time.time() - timestamp) > MESSAGE_EXPIRY:
            return False
        message = f"{content}:{timestamp}"
        mode = self._signing_mode

        from p2p_identity import unpack_signature, verify_ed25519
        hmac_sig, ed25519_sig, _key_version = unpack_signature(signature)

        # "strict" mode: only Ed25519 accepted. HMAC-only sigs are rejected
        # even if valid (flag-day enforcement).
        if mode == "strict":
            if ed25519_sig is None:
                return False
            # Find sender's pubkey via the registry.
            # NOTE: this classmethod-style helper is called with only
            # (content, sig, ts). For Ed25519, we need sender_id. The handler
            # that invokes this has the full msg — we expose a public
            # verify_message() that threads sender_id through. Keep this
            # method's signature stable for HMAC path.
            return False  # strict mode must use verify_message()

        # "hmac" mode: only HMAC accepted. Ed25519-only sigs are rejected.
        if mode == "hmac":
            if hmac_sig is None:
                return False
            expected = hmac.new(
                P2P_SECRET.encode(), message.encode(), hashlib.sha256
            ).hexdigest()
            return hmac.compare_digest(hmac_sig, expected)

        # "dual" or "ed25519" modes: accept either signature type.
        # HMAC path:
        if hmac_sig is not None:
            expected = hmac.new(
                P2P_SECRET.encode(), message.encode(), hashlib.sha256
            ).hexdigest()
            if hmac.compare_digest(hmac_sig, expected):
                return True
        # Ed25519 path (cannot run without sender_id; caller should use
        # verify_message()). Fall through to reject if HMAC also absent.
        return False

    # SECURITY (#2256 + #2272): the signed content now includes sender_id, 
    # msg_id, and ttl so the message metadata cannot be flipped post-sign.
    @staticmethod
    def _signed_content(msg_type: str, sender_id: str, msg_id: str, ttl: int, payload: Dict) -> str:
        return f"{msg_type}:{sender_id}:{msg_id}:{ttl}:{json.dumps(payload, sort_keys=True)}"

    def create_message(self, msg_type: MessageType, payload: Dict, ttl: int = GOSSIP_TTL) -> GossipMessage:
        """Create a new gossip message"""
        # Generate msg_id first for signature binding (Issue #2272)
        # Issue #2268: Use cryptographically secure random nonce instead of predictable time.time()
        temp_content = f"{msg_type.value}:{self.node_id}:{json.dumps(payload, sort_keys=True)}"
        secure_nonce = secrets.token_hex(16)  # 128-bit cryptographically secure random value
        msg_id = hashlib.sha256(f"{temp_content}:{secure_nonce}".encode()).hexdigest()[:24]
        
        content = self._signed_content(msg_type.value, self.node_id, msg_id, ttl, payload)
        sig, ts = self._sign_message(content)

        msg = GossipMessage(
            msg_type=msg_type.value,
            msg_id=msg_id,
            sender_id=self.node_id,
            timestamp=ts,
            ttl=ttl,
            signature=sig,
            payload=payload
        )
        return msg

    def create_ping(self) -> GossipMessage:
        """Create a ping that advertises local P2P handshake parameters."""
        return self.create_message(MessageType.PING, {
            "node_id": self.node_id,
            "handshake": local_handshake_params(),
        })

    def verify_message(self, msg: GossipMessage) -> bool:
        """Verify message signature and freshness.

        SECURITY (#2256 + #2272): verifies sender_id, msg_id, and ttl as
        part of the signed content — any post-sign flip of those fields
        fails verification.

        Phase F: if an Ed25519 signature is present in a migration-mode
        bundle, require the sender to be registered and the Ed25519 signature
        to verify. HMAC remains a legacy fallback only for HMAC-only messages
        outside strict mode.
        """
        if abs(time.time() - msg.timestamp) > MESSAGE_EXPIRY:
            return False

        content = self._signed_content(msg.msg_type, msg.sender_id, msg.msg_id, msg.ttl, msg.payload)
        message = f"{content}:{msg.timestamp}"
        mode = self._signing_mode

        from p2p_identity import unpack_signature, verify_ed25519
        hmac_sig, ed25519_sig, _key_version = unpack_signature(msg.signature)

        # 1) Try Ed25519 if available. A bundled Ed25519 signature must not
        # silently downgrade to HMAC when the sender is unregistered or the
        # signature fails.
        if ed25519_sig and mode in ("dual", "ed25519", "strict"):
            if self._peer_registry is None:
                return False
            pubkey = self._peer_registry.get_pubkey(msg.sender_id)
            if pubkey is None:
                return False
            return verify_ed25519(pubkey, ed25519_sig, message.encode())

        # 2) HMAC fallback (unless strict).
        if mode == "strict":
            return False
        if hmac_sig is None:
            return False
        expected = hmac.new(
            P2P_SECRET.encode(), message.encode(), hashlib.sha256
        ).hexdigest()
        return hmac.compare_digest(hmac_sig, expected)

    def _has_trusted_ed25519_identity(self, msg: GossipMessage) -> bool:
        """Return True only when msg has a valid trusted Ed25519 signature."""
        from p2p_identity import unpack_signature, verify_ed25519

        _hmac_sig, ed25519_sig, _key_version = unpack_signature(msg.signature)
        if not ed25519_sig:
            return False

        pubkey = None
        if self._peer_registry is not None:
            pubkey = self._peer_registry.get_pubkey(msg.sender_id)
        if pubkey is None and msg.sender_id == self.node_id and self._keypair is not None:
            pubkey = self._keypair.pubkey_hex
        if pubkey is None:
            return False

        content = self._signed_content(
            msg.msg_type,
            msg.sender_id,
            msg.msg_id,
            msg.ttl,
            msg.payload,
        )
        message = f"{content}:{msg.timestamp}"
        return verify_ed25519(pubkey, ed25519_sig, message.encode())

    def broadcast(self, msg: GossipMessage, exclude_peer: str = None):
        """Broadcast message to all peers"""
        # Snapshot: PEER_ANNOUNCE handling may add a peer on another thread.
        for peer_id, peer_url in list(self.peers.items()):
            if peer_id == exclude_peer:
                continue
            try:
                self._send_to_peer(peer_url, msg)
            except Exception as e:
                logger.warning(f"Failed to send to {peer_id}: {e}")

    def _send_to_peer(self, peer_url: str, msg: GossipMessage):
        """Send message to a specific peer"""
        try:
            url = f"{peer_url}/p2p/gossip"
            body = _gossip_body(msg)
            resp = requests.post(
                url,
                data=body,
                # /p2p/gossip requires transport auth; a sender without it
                # 401s at every peer and the broadcast fan-out goes dark.
                # The headers carry an HMAC of this exact body, never the
                # raw secret (only sent as legacy X-P2P-Key while
                # p2p_send_legacy_key() allows it for this peer).
                headers=_gossip_post_headers(url, body),
                timeout=10,
                verify=TLS_VERIFY
            )
            if resp.status_code != 200:
                logger.warning(f"Peer {peer_url} returned {resp.status_code}")
        except Exception as e:
            logger.debug(f"Send to {peer_url} failed: {e}")

    def handle_message(self, msg: GossipMessage) -> Optional[Dict]:
        """Handle received gossip message"""
        # Verify signature before persistent dedup.  Otherwise an invalid packet
        # can reserve a msg_id and race/drop a later valid copy.
        if not self.verify_message(msg):
            logger.warning(f"Invalid signature from {msg.sender_id}")
            return {"status": "invalid_signature"}

        # Deduplication (Issue #2271: DB-backed persistent dedup)
        try:
            with sqlite3.connect(self.db_path) as conn:
                now = int(time.time())
                conn.execute("INSERT OR IGNORE INTO p2p_seen_messages (msg_id, ts) VALUES (?, ?)",
                             (msg.msg_id, now))
                if conn.execute("SELECT changes()").fetchone()[0] == 0:
                    return {"status": "duplicate"}
                # Prune old messages (> 1 hour)
                conn.execute("DELETE FROM p2p_seen_messages WHERE ts < ?", (now - 3600,))
                conn.commit()
        except Exception as e:
            logger.error(f"P2P dedup DB error: {e}")
            # Fallback to memory if DB fails
            with self.lock:
                if self.seen_messages.contains(msg.msg_id):
                    return {"status": "duplicate"}
                self.seen_messages.add(msg.msg_id)

        # TTLCache handles automatic eviction (TTL + LRU)

        # Handle by type
        msg_type = MessageType(msg.msg_type)

        if msg_type == MessageType.PING:
            return self._handle_ping(msg)
        elif msg_type == MessageType.PEER_ANNOUNCE:
            return self._handle_peer_announce(msg)
        elif msg_type == MessageType.INV_ATTESTATION:
            return self._handle_inv_attestation(msg)
        elif msg_type == MessageType.INV_EPOCH:
            return self._handle_inv_epoch(msg)
        elif msg_type == MessageType.ATTESTATION:
            return self._handle_attestation(msg)
        elif msg_type == MessageType.EPOCH_PROPOSE:
            return self._handle_epoch_propose(msg)
        elif msg_type == MessageType.EPOCH_VOTE:
            return self._handle_epoch_vote(msg)
        elif msg_type == MessageType.EPOCH_COMMIT:
            return self._handle_epoch_commit(msg)
        elif msg_type == MessageType.GET_STATE:
            return self._handle_get_state(msg)
        elif msg_type == MessageType.STATE:
            return self._handle_state(msg)

        # Forward if TTL > 0
        if msg.ttl > 0:
            msg.ttl -= 1
            self.broadcast(msg, exclude_peer=msg.sender_id)

        return {"status": "ok"}

    def _handle_peer_announce(self, msg: GossipMessage) -> Dict:
        """Accept a signed peer announcement for NAT-discovered public URLs.

        A node announces itself: one message, one peer, the sender's own id.
        The peer table is a trust anchor (gossip fan-out, sync targets and
        epoch-vote quorum all read it), so an announce may only ADD a new id:

          * it never replaces or re-points a peer configured at startup;
          * it never changes the URL of an id that is already known;
          * it is refused once the table holds P2P_MAX_PEERS entries (or
            the number of configured peers, if that is larger);
          * the URL must pass _valid_peer_url().

        Refused announces are not relayed.

        The whole feature is off unless RC_P2P_ACCEPT_ANNOUNCE=1 (see
        P2P_ACCEPT_ANNOUNCE). When off, an announce gets a normal reply with
        status ``announce_disabled``: nodes that still send announces see an
        HTTP 200 and carry on.
        """
        if not P2P_ACCEPT_ANNOUNCE:
            self._log_announce_refusal(
                msg.sender_id, "peer announcements are disabled (RC_P2P_ACCEPT_ANNOUNCE=0)"
            )
            return {"status": "announce_disabled"}
        # Where per-node keys exist, an announce must be signed with one. An
        # HMAC-only announce proves possession of the fleet secret, not which
        # node is speaking. (strict mode already refuses HMAC-only messages
        # in verify_message; in hmac mode there is no key to ask for.)
        if self._signing_mode != "hmac" and not self._has_trusted_ed25519_identity(msg):
            self._log_announce_refusal(
                msg.sender_id, "no Ed25519 signature from a registered peer key"
            )
            return {"status": "peer_announce_rejected", "reason": "ed25519_identity_required"}

        payload = msg.payload if isinstance(msg.payload, dict) else {}

        # Per-message cap: exactly one peer. A batched or decorated payload is
        # refused outright instead of being partly applied.
        extra_keys = set(payload) - _PEER_ANNOUNCE_ALLOWED_KEYS
        if extra_keys:
            return {
                "status": "invalid_peer_announce",
                "reason": "unexpected payload fields",
                "max_peers_per_message": MAX_PEER_ANNOUNCE_PEERS_PER_MESSAGE,
            }

        raw_peer_id = payload.get("node_id")
        if raw_peer_id is None or raw_peer_id == "":
            raw_peer_id = msg.sender_id
        if not isinstance(raw_peer_id, str) or not raw_peer_id.strip():
            return {"status": "invalid_peer_announce", "reason": "node_id required"}
        peer_id = raw_peer_id.strip()
        if len(peer_id) > MAX_PEER_ID_LENGTH:
            return {"status": "invalid_peer_announce", "reason": "node_id too long"}
        if peer_id == self.node_id:
            return {"status": "ignored_self_announce"}
        # A node announces itself. The signature covers sender_id, and relays
        # keep the original sender_id, so this also holds for forwarded copies.
        if peer_id != msg.sender_id:
            logger.warning(
                "PEER_ANNOUNCE from %s refused: announces a different node id",
                msg.sender_id[:32],
            )
            return {"status": "peer_announce_rejected", "reason": "node_id_sender_mismatch"}

        peer_url = self._valid_peer_url(payload.get("url"))
        if peer_url is None:
            return {"status": "invalid_peer_announce", "reason": "valid peer url required"}

        with self.lock:
            static_url = self._static_peers.get(peer_id)
            current_url = self.peers.get(peer_id)
            if static_url is not None or current_url is not None:
                known_url = current_url if current_url is not None else static_url
                if isinstance(known_url, str) and known_url.rstrip("/") == peer_url:
                    outcome = "known"
                elif static_url is not None:
                    outcome = "static"
                else:
                    outcome = "url_change"
            elif len(self.peers) >= max(P2P_MAX_PEERS, len(self._static_peers)):
                outcome = "full"
            else:
                self.peers[peer_id] = peer_url
                outcome = "added"

        if outcome == "static":
            logger.warning(
                "PEER_ANNOUNCE for configured peer %s refused: static peers "
                "cannot be re-pointed by gossip", peer_id[:32],
            )
            return {"status": "peer_announce_rejected", "reason": "static_peer", "node_id": peer_id}
        if outcome == "url_change":
            logger.warning(
                "PEER_ANNOUNCE for known peer %s refused: URL change needs a "
                "restart or config change, not gossip", peer_id[:32],
            )
            return {"status": "peer_announce_rejected", "reason": "peer_url_change", "node_id": peer_id}
        if outcome == "full":
            logger.warning(
                "PEER_ANNOUNCE for %s refused: peer table full (%d)",
                peer_id[:32], P2P_MAX_PEERS,
            )
            return {
                "status": "peer_announce_rejected",
                "reason": "peer_limit",
                "max_peers": P2P_MAX_PEERS,
            }

        if msg.ttl > 0:
            msg.ttl -= 1
            self.broadcast(msg, exclude_peer=msg.sender_id)

        if outcome == "known":
            return {"status": "peer_known", "node_id": peer_id, "url": peer_url}
        logger.info("PEER_ANNOUNCE: added peer %s", peer_id[:32])
        return {"status": "peer_added", "node_id": peer_id, "url": peer_url}

    def _log_announce_refusal(self, sender_id: Any, why: str) -> None:
        """Log a refused PEER_ANNOUNCE at most once per sender per interval.

        sender_id is chosen by the sender, so the set of tracked senders is
        bounded too: once ANNOUNCE_REFUSAL_LOG_SENDERS recent senders are
        tracked, further new senders are counted, not logged.
        """
        sender = str(sender_id)[:32]
        now = time.monotonic()
        with self.lock:
            logged = self._announce_refusal_logged
            for known, when in list(logged.items()):
                if now - when >= ANNOUNCE_REFUSAL_LOG_INTERVAL:
                    del logged[known]
            if sender in logged or len(logged) >= ANNOUNCE_REFUSAL_LOG_SENDERS:
                self._announce_refusals_unlogged += 1
                return
            logged[sender] = now
            suppressed = self._announce_refusals_unlogged
            self._announce_refusals_unlogged = 0
        logger.warning(
            "PEER_ANNOUNCE from %r refused: %s (%d more refused since the last "
            "such line; at most one line per sender per %ds)",
            sender, why, suppressed, ANNOUNCE_REFUSAL_LOG_INTERVAL,
        )

    def _handle_ping(self, msg: GossipMessage) -> Dict:
        """Respond to ping with pong"""
        local_handshake = local_handshake_params()
        payload = msg.payload if isinstance(msg.payload, dict) else {}
        remote_handshake = payload.get("handshake")
        agreed_handshake = negotiate_handshake_params(local_handshake, remote_handshake)
        mismatches = handshake_mismatches(local_handshake, remote_handshake)
        if mismatches:
            logger.info(
                "P2P handshake with %s negotiated %s; mismatches=%s",
                msg.sender_id,
                agreed_handshake,
                mismatches,
            )

        pong_payload = {
            "node_id": self.node_id,
            "attestation_count": len(self.attestation_crdt.data),
            "settled_epochs": len(self.epoch_crdt.items),
            "handshake": local_handshake,
            "agreed_handshake": agreed_handshake,
        }
        if mismatches:
            pong_payload["handshake_mismatches"] = mismatches

        pong = self.create_message(MessageType.PONG, pong_payload)
        return {"status": "ok", "pong": pong.to_dict()}

    def _handle_inv_attestation(self, msg: GossipMessage) -> Dict:
        """Handle attestation inventory announcement"""
        miner_id = msg.payload.get("miner_id")
        remote_ts = msg.payload.get("ts_ok", 0)

        # Check if we need this attestation
        local = self.attestation_crdt.get(miner_id)
        if local is None or remote_ts > self.attestation_crdt.data.get(miner_id, (0, {}))[0]:
            # Request full data
            return {"status": "need_data", "miner_id": miner_id}

        return {"status": "have_data"}

    def _handle_attestation(self, msg: GossipMessage) -> Dict:
        """Handle full attestation data.

        SECURITY (#2256 Phase E): schema + timestamp sanity. Reject
        attestations with future ts_ok beyond clock-skew tolerance to
        prevent LWW-pinning of poisoned state. Reject malformed miner_id.

        SECURITY: a gossiped attestation is OBSERVED, never persisted. It is
        merged into the in-memory attestation CRDT (sync bookkeeping only) and
        logged, and it does not create or update ``miner_attest_recent`` or
        any other table. Gossip is authenticated by a fleet-wide shared
        secret, not by the miner: it carries no fingerprint evidence, no
        miner signature and no hardware binding. A miner becomes (and stays)
        reward-eligible only through this node's own /attest/submit path,
        which checks all three.
        """
        attestation = msg.payload
        if not isinstance(attestation, dict):
            return {"status": "error", "reason": "bad_schema"}

        miner_id = attestation.get("miner")
        if not miner_id or not isinstance(miner_id, str) or len(miner_id) > 256:
            logger.warning(f"Attestation from {msg.sender_id}: invalid miner_id")
            return {"status": "error", "reason": "invalid_miner_id"}

        now = int(time.time())
        MAX_FUTURE_SKEW_S = 300  # 5 minutes
        ts_ok = attestation.get("ts_ok", now)
        if not isinstance(ts_ok, (int, float)):
            return {"status": "error", "reason": "invalid_ts_ok"}
        if ts_ok > now + MAX_FUTURE_SKEW_S:
            logger.warning(
                f"Attestation from {msg.sender_id} for miner {miner_id[:16]}: "
                f"rejecting future-dated ts_ok={ts_ok} (now={now})"
            )
            return {"status": "error", "reason": "future_timestamp"}
        if miner_id != msg.sender_id:
            logger.warning(
                f"Attestation from {msg.sender_id}: rejecting write for "
                f"foreign miner namespace {miner_id[:16]}"
            )
            return {"status": "error", "reason": "sender_namespace_mismatch"}

        # Update the in-memory CRDT only. Deliberately no database write: see
        # the docstring. Do not add one here; route through /attest/submit.
        if self.attestation_crdt.set(miner_id, attestation, int(ts_ok)):
            logger.info(
                f"Observed gossiped attestation for {miner_id[:16]}... "
                f"from {msg.sender_id[:16]} (in-memory only, not persisted)"
            )

        return {"status": "ok", "persisted": False}

    def _handle_inv_epoch(self, msg: GossipMessage) -> Dict:
        """Handle epoch settlement inventory"""
        epoch = msg.payload.get("epoch")
        if not self.epoch_crdt.contains(epoch):
            return {"status": "need_data", "epoch": epoch}
        return {"status": "have_data"}

    def _handle_epoch_propose(self, msg: GossipMessage) -> Dict:
        """Handle epoch settlement proposal.

        SECURITY (#2256 Phase B, RR-delegate gate): proposer identity must
        come from the authenticated sender, not a payload field. Only the
        scheduled round-robin leader for this epoch is accepted. Supplemental
        to Phase A signature coverage — doesn't close the shared-HMAC problem
        (see Phase F Ed25519), but makes out-of-turn proposal acceptance
        impossible via normal protocol paths.
        """
        proposal = msg.payload
        epoch = proposal.get("epoch")
        # Bind proposer to authenticated sender; ignore payload claim entirely.
        proposer = msg.sender_id
        payload_proposer = proposal.get("proposer")

        # Verify proposer is the scheduled RR-delegate for this epoch
        nodes = sorted(list(self.peers.keys()) + [self.node_id])
        expected_leader = nodes[epoch % len(nodes)]

        if proposer != expected_leader:
            logger.warning(f"Epoch {epoch}: rejecting proposal from {proposer}, expected RR-delegate {expected_leader}")
            return {"status": "reject", "reason": "invalid_leader"}

        # If payload carries a contradictory proposer claim, reject — likely tampering
        if payload_proposer is not None and payload_proposer != proposer:
            logger.warning(f"Epoch {epoch}: payload proposer {payload_proposer} != authenticated sender {proposer}")
            return {"status": "reject", "reason": "proposer_identity_mismatch"}

        # Validate Merkle root of distribution
        distribution = proposal.get("distribution", {})
        remote_merkle = proposal.get("merkle_root", "")

        sorted_dist = sorted(distribution.items())
        merkle_data = json.dumps(sorted_dist, sort_keys=True)
        local_merkle = hashlib.sha256(merkle_data.encode()).hexdigest()

        if remote_merkle != local_merkle:
            logger.warning(
                f"Epoch {epoch}: Merkle root mismatch "
                f"(remote={remote_merkle[:16]}..., local={local_merkle[:16]}...)"
            )
            return self._reject_epoch_vote(epoch, proposal, "merkle_root_mismatch")

        # Validate distribution recipients against locally attested miners.
        # The merkle check above only proves internal consistency (the hash
        # matches the provided data); it does NOT verify that the distribution
        # actually corresponds to enrolled miners.  A malicious proposer could
        # send a self-paying distribution with a correctly computed merkle root.
        # Cross-reference each recipient against miner_attest_recent to ensure
        # only legitimately attested miners receive rewards.
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.execute(
                    "SELECT miner FROM miner_attest_recent"
                )
                attested_miners = {row[0] for row in cursor.fetchall()}
        except Exception as e:
            logger.error(f"Epoch {epoch}: Failed to query attested miners: {e}")
            return self._reject_epoch_vote(epoch, proposal, "attested_miners_query_error")

        for recipient in distribution:
            if recipient not in attested_miners:
                logger.warning(
                    f"Epoch {epoch}: Distribution recipient {recipient} "
                    f"not found in attested miners"
                )
                return self._reject_epoch_vote(epoch, proposal, "unattested_recipient")

        # Merkle verified AND recipients validated - vote to accept
        vote = self.create_message(MessageType.EPOCH_VOTE, {
            "epoch": epoch,
            "proposal_hash": proposal.get("proposal_hash"),
            "vote": "accept",
            "voter": self.node_id
        })

        self.broadcast(vote)

        return {"status": "voted", "vote": "accept"}

    def _reject_epoch_vote(self, epoch: int, proposal: Dict, reason: str) -> Dict:
        """Helper: broadcast epoch vote rejection with reason."""
        vote = self.create_message(MessageType.EPOCH_VOTE, {
            "epoch": epoch,
            "proposal_hash": proposal.get("proposal_hash"),
            "vote": "reject",
            "voter": self.node_id,
            "reason": reason
        })
        self.broadcast(vote)
        return {"status": "voted", "vote": "reject", "reason": reason}

    def _handle_epoch_vote(self, msg: GossipMessage) -> Dict:
        """Handle epoch vote - collect votes and commit when quorum reached.

        Requires at least 3 of 4 nodes (or majority of known nodes)
        to agree before finalizing an epoch reward distribution.

        SECURITY (#2256 Phase A + C + Ed25519 binding):
        - Voter identity bound to msg.sender_id (not payload["voter"]).
          Consensus votes require a registered Ed25519 identity because the
          shared HMAC only proves cluster-secret possession, not which peer
          sent the vote.
        - Votes indexed by (epoch, proposal_hash), not just epoch. Mixed
          votes for different proposals cannot aggregate into a false quorum;
          only the specific proposal_hash that reached quorum finalizes.
        - Idempotent per (epoch, proposal_hash, voter) — duplicate votes
          silently ignored.
        """
        payload = msg.payload
        epoch = payload.get("epoch")
        # Bind voter to authenticated sender — payload["voter"] is advisory only.
        voter = msg.sender_id
        payload_voter = payload.get("voter")
        vote = payload.get("vote", "reject")
        proposal_hash = payload.get("proposal_hash")

        if epoch is None:
            return {"status": "error", "reason": "missing epoch"}
        if proposal_hash is None:
            return {"status": "error", "reason": "missing proposal_hash"}

        # Reject contradictory payload voter claim (likely tampering).
        if payload_voter is not None and payload_voter != voter:
            logger.warning(
                f"Epoch {epoch}: payload voter {payload_voter} != "
                f"authenticated sender {voter}; rejecting vote"
            )
            return {"status": "error", "reason": "voter_identity_mismatch"}

        known_nodes = set(self.peers.keys()) | {self.node_id}
        if voter not in known_nodes:
            return {"status": "error", "reason": "unknown_voter"}

        if not self._has_trusted_ed25519_identity(msg):
            logger.warning(
                f"Epoch {epoch}: rejecting vote from {voter}; "
                "trusted Ed25519 identity required for consensus votes"
            )
            return {"status": "error", "reason": "epoch_vote_requires_ed25519"}

        # Phase C: index by (epoch, proposal_hash) — not just epoch.
        key = (epoch, proposal_hash)
        if key not in self._epoch_votes:
            self._epoch_votes[key] = {}

        # Idempotent per (epoch, proposal_hash, voter).
        if voter in self._epoch_votes[key]:
            logger.warning(
                f"Epoch {epoch} proposal {proposal_hash[:12]}: "
                f"duplicate vote from {voter} ignored"
            )
            return {"status": "duplicate", "epoch": epoch, "voter": voter}

        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO p2p_epoch_votes
                    (epoch, proposal_hash, voter, vote, ts)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (epoch, proposal_hash, voter, vote, int(time.time())),
                )
                if conn.execute("SELECT changes()").fetchone()[0] == 0:
                    logger.warning(
                        f"Epoch {epoch} proposal {proposal_hash[:12]}: "
                        f"persisted duplicate vote from {voter} ignored"
                    )
                    return {"status": "duplicate", "epoch": epoch, "voter": voter}
                conn.commit()
        except Exception as e:
            logger.error(f"Failed to persist epoch vote from {voter}: {e}")
            return {"status": "error", "reason": "vote_persist_failed"}

        self._epoch_votes[key][voter] = vote

        # Count votes for THIS specific proposal_hash only.
        total_nodes = len(self.peers) + 1  # peers + self
        votes_for_proposal = self._epoch_votes[key]
        accept_count = sum(1 for v in votes_for_proposal.values() if v == "accept")
        reject_count = sum(1 for v in votes_for_proposal.values() if v == "reject")

        # Quorum: require at least 3 nodes or strict majority, whichever is larger
        quorum = max(3, (total_nodes // 2) + 1)

        logger.info(
            f"Epoch {epoch} proposal {proposal_hash[:12]} vote from {voter}: {vote} "
            f"(accept={accept_count}, reject={reject_count}, quorum={quorum})"
        )

        # Check if quorum reached for acceptance — bound to this specific proposal_hash.
        if accept_count >= quorum:
            logger.info(
                f"Epoch {epoch}: QUORUM REACHED for proposal {proposal_hash[:12]} "
                f"({accept_count}/{total_nodes} accept)"
            )
            self.epoch_crdt.add(epoch, {"proposal_hash": proposal_hash, "finalized": True})
            # Broadcast commit message with only accept voters. Reject votes are
            # not quorum evidence for finality and must not be advertised as
            # commit voters.
            accept_voters = [
                voter for voter, voter_vote in votes_for_proposal.items()
                if voter_vote == "accept"
            ]
            commit_msg = self.create_message(MessageType.EPOCH_COMMIT, {
                "epoch": epoch,
                "proposal_hash": proposal_hash,
                "accept_count": accept_count,
                "voters": accept_voters
            })
            self.broadcast(commit_msg)
            return {"status": "committed", "epoch": epoch, "accept_count": accept_count}

        # Check if enough rejections to abort
        if reject_count > total_nodes - quorum:
            logger.warning(f"Epoch {epoch}: REJECTED ({reject_count} reject, cannot reach quorum)")
            return {"status": "rejected", "epoch": epoch, "reject_count": reject_count}

        return {"status": "ok", "epoch": epoch, "votes_so_far": len(votes_for_proposal)}

    def _handle_epoch_commit(self, msg: GossipMessage) -> Dict:
        """Handle finalized epoch commits only when backed by local votes.

        A commit sender's signature authenticates the committer, not every
        listed voter. Finality is accepted only when the receiver has already
        validated accept votes from a quorum of the claimed known voters.
        """
        payload = msg.payload if isinstance(msg.payload, dict) else {}
        epoch = payload.get("epoch")
        proposal_hash = payload.get("proposal_hash")
        accept_count = payload.get("accept_count", 0)
        voters = payload.get("voters", [])

        if epoch is None or not proposal_hash:
            return {"status": "error", "reason": "missing_commit_fields"}
        if not isinstance(epoch, int) or not isinstance(proposal_hash, str):
            return {"status": "error", "reason": "invalid_commit_fields"}
        if not isinstance(accept_count, int) or accept_count < 0:
            return {"status": "error", "reason": "invalid_accept_count"}
        if not isinstance(voters, list):
            return {"status": "error", "reason": "invalid_voters"}

        known_nodes = set(self.peers.keys()) | {self.node_id}
        voter_set = {v for v in voters if isinstance(v, str)}
        if len(voter_set) != len(voters):
            return {"status": "error", "reason": "invalid_voters"}
        if not voter_set.issubset(known_nodes):
            return {"status": "error", "reason": "unknown_voter"}

        total_nodes = len(self.peers) + 1
        quorum = max(3, (total_nodes // 2) + 1)
        if accept_count < quorum or len(voter_set) < quorum:
            return {"status": "error", "reason": "insufficient_quorum"}

        votes_for_proposal = self._epoch_votes.get((epoch, proposal_hash), {})
        accepted_voters = {
            voter for voter, vote in votes_for_proposal.items()
            if vote == "accept"
        }
        unverified_voters = voter_set - accepted_voters
        if unverified_voters:
            return {
                "status": "error",
                "reason": "unverified_voters",
                "voters": sorted(unverified_voters),
            }
        if len(accepted_voters) < quorum:
            return {"status": "error", "reason": "insufficient_local_quorum"}

        self.epoch_crdt.add(epoch, {
            "proposal_hash": proposal_hash,
            "finalized": True,
            "accept_count": len(accepted_voters),
            "voters": sorted(accepted_voters),
            "committer": msg.sender_id,
        })
        return {"status": "committed", "epoch": epoch, "accept_count": len(accepted_voters)}

    def _handle_get_state(self, msg: GossipMessage) -> Dict:
        """Handle state request - return full CRDT state with signature"""
        state_data = {
            "attestations": self.attestation_crdt.to_dict(),
            "epochs": self.epoch_crdt.to_dict(),
            "balances": self.balance_crdt.to_dict()
        }
        # Sign the state response so the requester can verify authenticity.
        # Uses the Phase A signed-content shape (msg_type:sender_id:payload)
        # so verify_message() on the requester side accepts it.
        payload = {"state": state_data}
        # Issue #2268: Use cryptographically secure random nonce instead of predictable time.time()
        state_nonce = secrets.token_hex(16)
        state_msg_id = hashlib.sha256(
            f"STATE:{self.node_id}:{json.dumps(payload, sort_keys=True)}:{state_nonce}".encode()
        ).hexdigest()[:24]
        
        content = self._signed_content(MessageType.STATE.value, self.node_id, state_msg_id, 0, payload)
        signature, timestamp = self._sign_message(content)
        return {
            "status": "ok",
            "state": state_data,
            "signature": signature,
            "timestamp": timestamp,
            "sender_id": self.node_id,
            "msg_id": state_msg_id,
            "ttl": 0
        }

    def _handle_state(self, msg: GossipMessage) -> Dict:
        """Handle incoming state - merge with local.

        SECURITY (#2256 Phase D): hardens the blind CRDT merge that was the
        biggest poison sink in the old flow. Validations applied:
          1. Valid signature covering sender_id (Phase A)
          2. Schema validation on each CRDT section
          3. Timestamp sanity: reject attestations with ts_ok > now + skew
          4. Balance PN-counter entries scoped to authenticated sender's
             namespace — the sender can only assert +/- values against its
             own node_id key, not inject counter entries on behalf of others
        """
        # SECURITY: Reject state messages without valid signatures.
        if not msg.signature:
            logger.warning(f"Rejected state merge from {msg.sender_id}: empty signature")
            return {"status": "error", "error": "missing_signature"}
        if not self.verify_message(msg):
            logger.warning(f"Rejected state merge from {msg.sender_id}: invalid signature")
            return {"status": "error", "error": "invalid_signature"}

        state = msg.payload.get("state", {})
        sender = msg.sender_id
        now = int(time.time())
        # Accept attestations up to 5 minutes in the future (clock skew) — anything
        # beyond is rejected as poisoning attempt.
        MAX_FUTURE_SKEW_S = 300

        # Phase D.1: Validate + merge attestations with timestamp sanity
        if "attestations" in state:
            raw = state["attestations"]
            if not isinstance(raw, dict):
                logger.warning(f"State from {sender}: attestations not a dict, skipping")
            else:
                try:
                    remote_attest = LWWRegister.from_dict(raw)
                    # Drop any entries with future-dated ts_ok beyond skew tolerance
                    filtered = LWWRegister()
                    # Rejections are counted and logged ONCE per sync. A full
                    # state snapshot carries every miner the peer knows, and
                    # all but the sender's own key are foreign by design
                    # (#2867 H2), so a per-entry warning wrote one line per
                    # miner per sync: ~10 GB/day of syslog on node 2 (2026-09-28).
                    future_keys, foreign_keys = [], []
                    for key, (ts, value) in remote_attest.data.items():
                        if ts > now + MAX_FUTURE_SKEW_S:
                            future_keys.append(key)
                            continue
                        if key != sender:
                            foreign_keys.append(key)
                            continue
                        filtered.set(key, value, ts)
                    if future_keys:
                        logger.warning(
                            f"State from {sender}: rejected {len(future_keys)} "
                            f"future-dated attestation(s) (now={now}), e.g. "
                            f"{', '.join(k[:16] for k in future_keys[:3])}"
                        )
                    if foreign_keys:
                        logger.debug(
                            f"State from {sender}: skipped {len(foreign_keys)} "
                            f"attestation(s) outside the sender namespace, e.g. "
                            f"{', '.join(k[:16] for k in foreign_keys[:3])}"
                        )
                    self.attestation_crdt.merge(filtered)
                except Exception as e:
                    logger.warning(f"State from {sender}: attestation merge failed: {e}")

        # Phase D.2: Epoch finality must not be imported from generic state sync.
        # A valid peer signature authenticates who sent the snapshot, but it is
        # not quorum evidence that an epoch was committed. Epochs enter
        # epoch_crdt only through the EPOCH_COMMIT path, where votes/commit
        # metadata are validated before marking finality.
        if "epochs" in state:
            raw = state["epochs"]
            if not isinstance(raw, dict):
                logger.warning(f"State from {sender}: epochs not a dict, skipping")
            elif raw.get("epochs") or raw.get("metadata"):
                logger.warning(
                    f"State from {sender}: ignoring epoch finality data in STATE sync"
                )

        # Phase D.3: Scope balance PN-counter entries to sender's own namespace.
        # The sender can only contribute increments/decrements under its own
        # node_id key. Entries under other node_ids are dropped.
        if "balances" in state:
            raw = state["balances"]
            if not isinstance(raw, dict):
                logger.warning(f"State from {sender}: balances not a dict, skipping")
            else:
                try:
                    scoped = {"increments": {}, "decrements": {}}
                    for section in ("increments", "decrements"):
                        entries = raw.get(section, {}) or {}
                        for miner_id, node_map in entries.items():
                            if not isinstance(node_map, dict):
                                continue
                            # Only keep the sender's own contribution key
                            own = node_map.get(sender)
                            if own is not None:
                                scoped[section].setdefault(miner_id, {})[sender] = own
                    remote_balances = PNCounter.from_dict(scoped)
                    self.balance_crdt.merge(remote_balances)
                except Exception as e:
                    logger.warning(f"State from {sender}: balances merge failed: {e}")

        logger.info(f"Merged state from {sender} (scoped)")
        return {"status": "ok"}

    def announce_attestation(self, miner_id: str, ts_ok: int, device_arch: str):
        """Announce new attestation to peers"""
        msg = self.create_message(MessageType.INV_ATTESTATION, {
            "miner_id": miner_id,
            "ts_ok": ts_ok,
            "device_arch": device_arch,
            "attestation_hash": hashlib.sha256(f"{miner_id}:{ts_ok}".encode()).hexdigest()[:16]
        })
        self.broadcast(msg)

    def request_full_sync(self, peer_url: str):
        """Request full state sync from a peer"""
        msg = self.create_message(MessageType.GET_STATE, {
            "requester": self.node_id
        })
        try:
            url = f"{peer_url}/p2p/gossip"
            body = _gossip_body(msg)
            resp = requests.post(
                url,
                data=body,
                headers=_gossip_post_headers(url, body),
                timeout=30,
                verify=TLS_VERIFY
            )
            if resp.status_code == 200:
                data = resp.json()
                if "state" in data:
                    # SECURITY FIX #2154 & #2288: Verify signature on state response.
                    # The responder signs over {"state": <state_data>} (see
                    # _handle_get_state), including msg_id and ttl for arity.
                    signature = data.get("signature", "")
                    timestamp = data.get("timestamp", int(time.time()))
                    msg_id = data.get("msg_id", f"sync:{self.node_id}:{timestamp}")
                    ttl = data.get("ttl", 0)

                    if not signature:
                        logger.error(f"Full sync from {peer_url}: no signature on state response")
                        return
                    state_payload = {"state": data["state"]}
                    responder_id = data.get("sender_id") or peer_url
                    state_msg = GossipMessage(
                        msg_type=MessageType.STATE.value,
                        msg_id=msg_id,
                        sender_id=responder_id,
                        timestamp=timestamp,
                        ttl=ttl,
                        signature=signature,
                        payload=state_payload
                    )
                    self._handle_state(state_msg)
        except Exception as e:
            logger.error(f"Full sync failed: {e}")


# =============================================================================
# EPOCH CONSENSUS
# =============================================================================

class EpochConsensus:
    """
    Epoch settlement consensus using 2-phase commit.
    Round-robin leader selection based on epoch number.
    """

    def __init__(self, node_id: str, nodes: List[str], gossip: GossipLayer):
        self.node_id = node_id
        self.nodes = sorted(nodes)
        self.gossip = gossip
        self.votes: Dict[int, Dict[str, str]] = defaultdict(dict)  # epoch -> {voter: vote}
        self.proposals: Dict[int, Dict] = {}  # epoch -> proposal

    def get_leader(self, epoch: int) -> str:
        """Deterministic leader selection"""
        return self.nodes[epoch % len(self.nodes)]

    def is_leader(self, epoch: int) -> bool:
        return self.get_leader(epoch) == self.node_id

    def propose_settlement(self, epoch: int, distribution: Dict[str, int]) -> Optional[Dict]:
        """Leader proposes epoch settlement"""
        if not self.is_leader(epoch):
            logger.warning(f"Not leader for epoch {epoch}")
            return None

        # Compute merkle root of distribution
        sorted_dist = sorted(distribution.items())
        merkle_data = json.dumps(sorted_dist, sort_keys=True)
        merkle_root = hashlib.sha256(merkle_data.encode()).hexdigest()

        proposal = {
            "epoch": epoch,
            "proposer": self.node_id,
            "distribution": distribution,
            "merkle_root": merkle_root,
            "proposal_hash": hashlib.sha256(f"{epoch}:{merkle_root}".encode()).hexdigest()[:24],
            "timestamp": int(time.time())
        }

        self.proposals[epoch] = proposal

        # Broadcast proposal
        msg = self.gossip.create_message(MessageType.EPOCH_PROPOSE, proposal)
        self.gossip.broadcast(msg)

        logger.info(f"Proposed settlement for epoch {epoch} with {len(distribution)} miners")
        return proposal

    def vote(self, epoch: int, proposal_hash: str, accept: bool):
        """Vote on epoch proposal"""
        vote = "accept" if accept else "reject"
        self.votes[epoch][self.node_id] = vote

        msg = self.gossip.create_message(MessageType.EPOCH_VOTE, {
            "epoch": epoch,
            "proposal_hash": proposal_hash,
            "vote": vote,
            "voter": self.node_id
        })
        self.gossip.broadcast(msg)

    def check_consensus(self, epoch: int) -> bool:
        """Check if consensus reached for epoch"""
        votes = self.votes.get(epoch, {})
        accept_count = sum(1 for v in votes.values() if v == "accept")
        required = (len(self.nodes) // 2) + 1
        return accept_count >= required

    def receive_vote(self, epoch: int, voter: str, vote: str):
        """Record received vote"""
        self.votes[epoch][voter] = vote

        if self.check_consensus(epoch):
            logger.info(f"Consensus reached for epoch {epoch}!")
            self.gossip.epoch_crdt.add(epoch, self.proposals.get(epoch, {}))


# =============================================================================
# P2P NODE COORDINATOR
# =============================================================================

class RustChainP2PNode:
    """
    Main P2P node coordinator.
    Manages gossip, CRDT state, and epoch consensus.
    """

    def __init__(
        self,
        node_id: str,
        db_path: str,
        peers: Dict[str, str],
        advertised_url: Optional[str] = None,
    ):
        self.node_id = node_id
        self.db_path = db_path
        self.peers = peers
        self.advertised_url = advertised_url

        # Initialize components
        self.gossip = GossipLayer(node_id, peers, db_path)
        self.consensus = EpochConsensus(
            node_id,
            list(self.peers.keys()) + [node_id],
            self.gossip
        )

        self.running = False
        self.sync_thread = None

    def start(self):
        """Start P2P services"""
        self.running = True
        self.sync_thread = threading.Thread(target=self._sync_loop, daemon=True)
        self.sync_thread.start()
        self.announce_peer()
        logger.info(f"P2P Node {self.node_id} started with {len(self.peers)} peers")

    def stop(self):
        """Stop P2P services"""
        self.running = False

    def _sync_loop(self):
        """Periodic sync with peers"""
        while self.running:
            for peer_id, peer_url in list(self.peers.items()):
                try:
                    self.gossip.request_full_sync(peer_url)
                except Exception as e:
                    logger.debug(f"Sync with {peer_id} failed: {e}")
            time.sleep(SYNC_INTERVAL)

    def handle_gossip(self, data: Dict) -> Dict:
        """Handle incoming gossip message"""
        try:
            msg = GossipMessage.from_dict(data)
            return self.gossip.handle_message(msg)
        except Exception as e:
            logger.error(f"Failed to handle gossip: {e}")
            return {"status": "error", "message": str(e)}

    def get_attestation_state(self) -> Dict:
        """Get attestation state for sync"""
        return {
            "node_id": self.node_id,
            "attestations": {
                k: v[0] for k, v in self.gossip.attestation_crdt.data.items()
            }
        }

    def get_full_state(self) -> Dict:
        """Get full CRDT state"""
        return {
            "node_id": self.node_id,
            "attestations": self.gossip.attestation_crdt.to_dict(),
            "epochs": self.gossip.epoch_crdt.to_dict(),
            "balances": self.gossip.balance_crdt.to_dict()
        }

    def announce_new_attestation(self, miner_id: str, attestation: Dict):
        """Announce new attestation received by this node"""
        ts_ok = attestation.get("ts_ok", int(time.time()))

        # Update local CRDT
        self.gossip.attestation_crdt.set(miner_id, attestation, ts_ok)

        # Broadcast to peers
        self.gossip.announce_attestation(
            miner_id,
            ts_ok,
            attestation.get("device_arch", "unknown")
        )

    def announce_peer(self):
        """Broadcast this node's reachable URL when NAT traversal found one."""
        if not self.advertised_url:
            return
        # One switch for the feature. A node that refuses announcements does
        # not send its own: upgraded peers would only answer announce_disabled,
        # and not sending keeps "announcements are off" true in both directions.
        if not P2P_ACCEPT_ANNOUNCE:
            logger.info(
                "Not announcing %s: peer announcements are off "
                "(set RC_P2P_ACCEPT_ANNOUNCE=1 on this node and its peers to use them)",
                self.advertised_url,
            )
            return

        # Send exactly what receivers accept: one peer (this node), a URL that
        # passes the same validation the receiving handler applies.
        advertised_url = GossipLayer._valid_peer_url(self.advertised_url)
        if advertised_url is None:
            logger.warning(
                "Not announcing this node: advertised URL is not an acceptable "
                "peer URL (need http(s)://host[:port], no credentials, not loopback)"
            )
            return

        msg = self.gossip.create_message(MessageType.PEER_ANNOUNCE, {
            "node_id": self.node_id,
            "url": advertised_url,
        })
        self.gossip.broadcast(msg)


# =============================================================================
# FLASK ENDPOINTS REGISTRATION
# =============================================================================

def register_p2p_endpoints(app, p2p_node: RustChainP2PNode):
    """Register P2P synchronization endpoints on Flask app"""

    from flask import request, jsonify
    from collections import deque
    from threading import Lock

    # FIX(#2867 M5): Per-IP rate limit on /p2p/gossip POST.
    # The endpoint does signature verification + CRDT merge + SQLite I/O on
    # every request. Without throttling it's a cheap DoS amplifier — one
    # attacker can saturate the node by hammering this with junk messages.
    #
    # Token bucket: 10 requests per IP per 1-second window.
    # That's well above legitimate gossip traffic (peers normally send
    # < 1 msg/sec each) but caps a single misbehaving IP at ~10x the
    # background rate.
    GOSSIP_RATE_WINDOW_S = 1.0
    GOSSIP_RATE_LIMIT = 10
    _gossip_rate: Dict[str, deque] = {}
    _gossip_rate_lock = Lock()

    def _gossip_rate_check(remote_ip: str) -> bool:
        """Returns True if the IP is within rate limit, False if over."""
        now = time.monotonic()
        with _gossip_rate_lock:
            q = _gossip_rate.get(remote_ip)
            if q is None:
                q = deque()
                _gossip_rate[remote_ip] = q
            # Evict timestamps outside the window
            cutoff = now - GOSSIP_RATE_WINDOW_S
            while q and q[0] < cutoff:
                q.popleft()
            if len(q) >= GOSSIP_RATE_LIMIT:
                return False
            q.append(now)
            # Periodic pruning: if the dict gets large, drop empty queues
            if len(_gossip_rate) > 10_000:
                empties = [ip for ip, dq in _gossip_rate.items() if not dq]
                for ip in empties:
                    del _gossip_rate[ip]
            return True

    _nonce_store = P2PNonceStore(getattr(p2p_node, "db_path", None))
    _legacy_warned: Dict[str, float] = {}
    _legacy_warned_lock = Lock()

    def _peer_ip() -> str:
        # For log attribution only. Behind nginx remote_addr is 127.0.0.1, so
        # name the forwarded client too (spoofable, hence never used for auth).
        ip = request.remote_addr or "unknown"
        fwd = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
        return f"{ip} (fwd {fwd})" if fwd and fwd != ip else ip

    def _warn_legacy_key(peer_ip: str):
        now = time.monotonic()
        with _legacy_warned_lock:
            last = _legacy_warned.get(peer_ip)
            if last is not None and now - last < P2P_LEGACY_WARN_INTERVAL_S:
                return
            if len(_legacy_warned) > 10_000:
                _legacy_warned.clear()
            _legacy_warned[peer_ip] = now
        logger.warning(
            f"DEPRECATED: peer {peer_ip} authenticated with the raw X-P2P-Key "
            "header (shared secret sent in the clear). Upgrade that peer to "
            "X-P2P-Sig request signing; set RC_P2P_ACCEPT_LEGACY_KEY=0 once "
            "all peers are upgraded."
        )

    def _require_p2p_read_auth():
        """Require P2P transport auth on the fleet-only /p2p/* endpoints.

        Accepts the signed X-P2P-Sig/Ts/Nonce headers. During the rollout
        window (RC_P2P_ACCEPT_LEGACY_KEY=1, the default) it also accepts the
        legacy raw X-P2P-Key header. See "P2P TRANSPORT AUTHENTICATION".
        """
        peer_ip = _peer_ip()
        reason = "missing_signature"
        if request.headers.get("X-P2P-Sig"):
            path = request.path
            if request.query_string:
                path = f"{path}?{request.query_string.decode('latin-1')}"
            ok, reason = verify_p2p_request_auth(
                request.method, path, request.get_data(cache=True),
                request.host, request.headers, _nonce_store,
            )
            if ok:
                return None

        provided = request.headers.get("X-P2P-Key", "")
        # Compare bytes: str compare_digest raises TypeError on non-ASCII input.
        if provided and p2p_accept_legacy_key() and hmac.compare_digest(
                provided.encode("utf-8"), P2P_SECRET.encode("utf-8")):
            if reason != "missing_signature":
                logger.warning(f"P2P request signature from {peer_ip} failed "
                               f"({reason}); accepted via legacy X-P2P-Key")
            _warn_legacy_key(peer_ip)
            return None

        if reason != "missing_signature":
            logger.warning(f"P2P auth rejected from {peer_ip}: {reason}")
        return jsonify({
            "error": "unauthorized",
            "message": "valid P2P request signature (X-P2P-Sig) required",
            "reason": reason,
            # Onboarding: external operators kept hitting this with a
            # self-generated secret. Requests must be signed with the SAME
            # RC_P2P_SECRET as this node, which is fleet-only.
            "hint": ("/p2p/* is the authenticated fleet mesh: requests must be signed "
                     "with this node's RC_P2P_SECRET, which is issued privately to "
                     "settlement-node operators. Sync nodes do not need it; use the "
                     "public endpoints (/health, /epoch, /api/miners, /wallet/balance)."),
        }), 401

    @app.route('/p2p/gossip', methods=['POST'])
    def receive_gossip():
        """Receive and process gossip message"""
        # Size cap first: request auth hashes the body, so read it only once
        # it is known to be within bounds.
        if (
            request.content_length is not None
            and request.content_length > MAX_GOSSIP_REQUEST_BYTES
        ):
            return jsonify({"error": "gossip request too large"}), 413

        # Auth: every other P2P endpoint requires transport auth. The gossip
        # POST feeds CRDT merges, so it needs the same gate.
        auth_error = _require_p2p_read_auth()
        if auth_error:
            return auth_error

        # FIX(#2867 M5): per-IP rate limit BEFORE expensive verify+CRDT work.
        remote_ip = request.headers.get('X-Forwarded-For', request.remote_addr or 'unknown').split(',')[0].strip()
        if not _gossip_rate_check(remote_ip):
            return jsonify({"error": "rate_limited", "limit": f"{GOSSIP_RATE_LIMIT}/{GOSSIP_RATE_WINDOW_S}s"}), 429

        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "JSON object required"}), 400
        if "payload" in data:
            try:
                validate_gossip_payload(data["payload"])
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
        result = p2p_node.handle_gossip(data)
        # A message whose signature does not verify is an auth failure, not a
        # successful delivery. Senders only treat status 200 as success
        # (_send_to_peer logs anything else, request_full_sync ignores it), so
        # 401 is safe for old and new peers alike.
        if isinstance(result, dict) and (
            result.get("status") == "invalid_signature"
            or (result.get("status") == "error"
                and result.get("error") in ("invalid_signature", "missing_signature"))
        ):
            return jsonify(result), 401
        return jsonify(result)

    @app.route('/p2p/state', methods=['GET'])
    def get_state():
        """Get full CRDT state for sync"""
        auth_error = _require_p2p_read_auth()
        if auth_error:
            return auth_error
        return jsonify(p2p_node.get_full_state())

    @app.route('/p2p/attestation_state', methods=['GET'])
    def get_attestation_state():
        """Get attestation timestamps for efficient sync"""
        auth_error = _require_p2p_read_auth()
        if auth_error:
            return auth_error
        return jsonify(p2p_node.get_attestation_state())

    @app.route('/p2p/peers', methods=['GET'])
    def get_peers():
        """Get list of known peers"""
        auth_error = _require_p2p_read_auth()
        if auth_error:
            return auth_error
        return jsonify({
            "node_id": p2p_node.node_id,
            "peers": list(p2p_node.peers.keys())
        })

    @app.route('/p2p/health', methods=['GET'])
    def p2p_health():
        """P2P subsystem health check"""
        return jsonify({
            "node_id": p2p_node.node_id,
            "running": p2p_node.running,
            "peer_count": len(p2p_node.peers),
            "advertised_url": getattr(p2p_node, "advertised_url", None),
            "attestation_count": len(p2p_node.gossip.attestation_crdt.data),
            "settled_epochs": len(p2p_node.gossip.epoch_crdt.items)
        })

    logger.info("P2P endpoints registered")


# =============================================================================
# STANDALONE DEMO PEER CONFIG
# =============================================================================

DEFAULT_BOOTSTRAP_PEERS = {
    "node1": "https://rustchain.org",
}


def _parse_peer_config(raw_peers: str) -> Dict[str, str]:
    """
    Parse RC_P2P_PEERS as: node2=https://peer.example,node3=http://localhost:8099

    Remote peers must use HTTPS. Plain HTTP is accepted only for loopback
    development nodes.
    """
    peers: Dict[str, str] = {}
    for item in raw_peers.split(","):
        item = item.strip()
        if not item:
            continue
        if "=" not in item:
            raise ValueError("expected entries like node_id=https://host:port")

        node_id, peer_url = (part.strip() for part in item.split("=", 1))
        if not node_id or not peer_url:
            raise ValueError("peer entries require both node_id and URL")

        parsed = urlparse(peer_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(f"invalid URL for peer {node_id!r}: {peer_url!r}")

        is_loopback = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        if parsed.scheme == "http" and not is_loopback:
            raise ValueError(
                f"remote peer {node_id!r} must use HTTPS, got {peer_url!r}"
            )

        peers[node_id] = peer_url.rstrip("/")
    return peers


def _load_demo_peers(node_id: str, raw_peers: Optional[str] = None) -> Dict[str, str]:
    """Return configured standalone peers without including this node."""
    if raw_peers is None:
        raw_peers = os.environ.get("RC_P2P_PEERS", "")

    peers = (
        _parse_peer_config(raw_peers)
        if raw_peers.strip()
        else dict(DEFAULT_BOOTSTRAP_PEERS)
    )
    peers.pop(node_id, None)
    return peers


# =============================================================================
# MAIN (for testing)
# =============================================================================

if __name__ == "__main__":
    # Test configuration
    NODE_ID = os.environ.get("RC_NODE_ID", "node1")
    try:
        PEERS = _load_demo_peers(NODE_ID)
    except ValueError as exc:
        raise SystemExit(f"[P2P] invalid RC_P2P_PEERS: {exc}") from exc

    # Create and start node
    node = RustChainP2PNode(NODE_ID, DB_PATH, PEERS)
    node.start()

    print(f"P2P Node {NODE_ID} running. Press Ctrl+C to stop.")

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        node.stop()
        print("Stopped.")
