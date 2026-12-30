"""
Vanity agent labels + agent-hardware binding (bounty #30).

A vanity *label* ties an agent name to a wallet's public key and to a machine
fingerprint::

    RTC-<agent-name>-<hash>

where ``<hash>`` is the first 6 hex characters of::

    sha256(agent_name + hardware_fingerprint + public_key)

The label is a display name. It is NOT a wallet address: the node only accepts
``RTC`` + 40 hex characters, so never send RTC to a vanity label.

The hardware fingerprint is computed on the client from values the client
reports about itself. Nothing verifies it, so the binding record documents a
claim; it does not enforce "one agent per physical machine".

Key handling rules for this module:

* private keys only ever come from the wallet's own secret (a seed phrase) or
  from ``secrets`` -- never from public inputs such as the agent name;
* there is no fallback when ``cryptography`` is missing: deriving a public key
  raises instead of inventing one;
* raw keypair seeds must be exactly 32 bytes (no padding, no truncation).
"""

import hashlib
import os
import platform
import secrets
import uuid

from typing import Any, Callable, Dict, List, Optional, Tuple

from .wallet import (
    RustChainWallet,
    _BIP39_WORDLIST,
    _expand_entropy_for_word_count,
    _load_ed25519,
    _to_words,
)

#: Agent names that are reserved for system wallets and must be rejected
#: (case-insensitive, exact match) to prevent impersonation.
BLOCKED_AGENT_NAMES = frozenset({
    "admin",
    "system",
    "node",
    "miner",
    "faucet",
    "rustchain",
    "foundation",
    "treasury",
    "bot",
})

#: Bytes of entropy per mined candidate (128 bits -> a 12-word seed phrase).
MINE_ENTROPY_BYTES = 16

_AGENT_NAME_RE = None


def _agent_name_re():
    """Lazy-compile the alphanumeric 3-20 pattern (never crashes at import)."""
    global _AGENT_NAME_RE
    if _AGENT_NAME_RE is None:
        import re

        _AGENT_NAME_RE = re.compile(r"^[A-Za-z0-9]{3,20}$")
    return _AGENT_NAME_RE


def validate_agent_name(name: Any) -> str:
    """Validate an agent name and return it.

    Rules:
      * must be a ``str``
      * alphanumeric only (``A-Z a-z 0-9``)
      * length between 3 and 20 inclusive
      * must not be in :data:`BLOCKED_AGENT_NAMES` (case-insensitive)

    Raises:
        ValueError: with a human-readable reason (never a traceback).
    """
    if not isinstance(name, str):
        raise ValueError("agent name must be a string")
    if not _agent_name_re().match(name):
        raise ValueError(
            "agent name must be 3-20 alphanumeric characters (A-Z, a-z, 0-9): "
            f"got {name!r}"
        )
    if name.lower() in BLOCKED_AGENT_NAMES:
        raise ValueError(
            f"agent name {name!r} is reserved for system wallets and cannot be used"
        )
    return name


def hardware_fingerprint() -> str:
    """Return a stable sha256 hex fingerprint of the current machine.

    Built from ``platform.uname()``, ``uuid.getnode()`` and ``os.cpu_count()``
    using only the standard library. Every field is fetched defensively: if a
    value is unavailable this never raises, it just records a placeholder so
    the function always returns a hex string.
    """
    parts = []
    try:
        uname = platform.uname()
        parts.append("uname:" + str(uname))
    except Exception:
        parts.append("uname:unavailable")
    try:
        parts.append("node:" + str(uuid.getnode()))
    except Exception:
        parts.append("node:unavailable")
    try:
        count = os.cpu_count()
        parts.append("cpu:" + ("unknown" if count is None else str(count)))
    except Exception:
        parts.append("cpu:unavailable")
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def _seed_to_bytes(seed: Any) -> bytes:
    """Return a 32-byte Ed25519 keypair seed, or raise ``ValueError``.

    Accepts exactly 32 raw bytes or exactly 64 hex characters. Anything else is
    rejected: padding a short seed with zeros would produce a guessable key.
    """
    if isinstance(seed, (bytes, bytearray)):
        data = bytes(seed)
    elif isinstance(seed, str):
        stripped = seed.strip()
        if len(stripped) != 64:
            raise ValueError("keypair seed must be 32 bytes (64 hex characters)")
        try:
            data = bytes.fromhex(stripped)
        except ValueError:
            raise ValueError("keypair seed must be 32 bytes (64 hex characters)") from None
    else:
        raise ValueError("keypair seed must be 32 raw bytes or 64 hex characters")
    if len(data) != 32:
        raise ValueError("keypair seed must be exactly 32 bytes")
    return data


def _seed_to_pubkey_hex(seed: Any) -> str:
    """Derive the Ed25519 public-key hex for a 32-byte keypair seed.

    Raises if ``cryptography`` is unavailable; there is no stand-in key.
    """
    return _derive_pubkey_bytes(_seed_to_bytes(seed)).hex()


def _normalize_public_key(public_key: Any) -> str:
    """Validate a 32-byte Ed25519 public key given as hex; return lowercase hex."""
    if not isinstance(public_key, str):
        raise ValueError("public key must be a hex string")
    stripped = public_key.strip().lower()
    if len(stripped) != 64 or any(c not in "0123456789abcdef" for c in stripped):
        raise ValueError("public key must be 32 bytes (64 hex characters)")
    return stripped


def address_from_public_key(public_key: str) -> str:
    """Native wallet address (``RTC`` + 40 hex) for a public key hex string."""
    pub = bytes.fromhex(_normalize_public_key(public_key))
    return RustChainWallet.ADDRESS_PREFIX + hashlib.sha256(pub).hexdigest()[:40]


def compute_vanity_hash(agent_name: str, fingerprint: str, public_key: str) -> str:
    """First 6 hex chars of sha256(agent_name + fingerprint + public_key)."""
    payload = (agent_name + fingerprint + public_key).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:6]


def format_vanity_label(agent_name: str, fingerprint: str, public_key: str) -> str:
    """Deterministic vanity label ``RTC-<agent-name>-<hash>`` (not an address)."""
    return f"RTC-{agent_name}-{compute_vanity_hash(agent_name, fingerprint, public_key)}"


def _derive_pubkey_bytes(private_key: bytes) -> bytes:
    """Derive the raw Ed25519 public-key bytes for a 32-byte private key."""
    Ed25519PrivateKey, Encoding, PublicFormat = _load_ed25519()
    priv = Ed25519PrivateKey.from_private_bytes(private_key[:32])
    return priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def _wallet_from_entropy(entropy: bytes) -> "RustChainWallet":
    """Build a normal seed-phrase wallet from 16 bytes of entropy.

    Mirrors ``RustChainWallet.create`` so a mined wallet can be restored from
    its 12-word seed phrase like any other wallet.
    """
    if not isinstance(entropy, (bytes, bytearray)) or len(entropy) != MINE_ENTROPY_BYTES:
        raise ValueError(f"entropy source must return exactly {MINE_ENTROPY_BYTES} bytes")
    words = _to_words(_expand_entropy_for_word_count(bytes(entropy), 12), _BIP39_WORDLIST)
    return RustChainWallet.from_seed_phrase(words)


def _secure_entropy() -> bytes:
    """Default candidate entropy: the operating system's secure generator."""
    return secrets.token_bytes(MINE_ENTROPY_BYTES)


def generate_vanity_wallet(
    agent_name: str,
    fingerprint: str,
    strength: int = 128,
) -> Tuple["RustChainWallet", str]:
    """Create a wallet and return it together with its vanity label.

    Returns:
        ``(wallet, vanity_label)`` where ``vanity_label`` is
        ``RTC-<agent_name>-<6 hex>`` derived from the wallet's public key. The
        caller owns the wallet and must store its seed phrase.
    """
    validate_agent_name(agent_name)
    if strength not in (128, 256):
        raise ValueError("Strength must be 128 (12 words) or 256 (24 words)")
    wallet = RustChainWallet.create(strength=strength)
    vanity_label = format_vanity_label(agent_name, fingerprint, wallet.public_key_hex)
    return wallet, vanity_label


def _prefix_match_len(value: str, prefix: str) -> int:
    """Number of leading characters of ``prefix`` matched by ``value``."""
    i = 0
    while i < len(prefix) and i < len(value) and value[i].lower() == prefix[i].lower():
        i += 1
    return i


def mine_vanity_prefix(
    agent_name: str,
    fingerprint: str,
    prefix: str,
    limit: int = 20000,
    entropy_source: Optional[Callable[[], bytes]] = None,
) -> Optional[Dict[str, Any]]:
    """Try up to ``limit`` fresh wallets for a vanity label matching ``prefix``.

    ``prefix`` is matched (case-insensitively) against the 6-hex ``hash`` tail
    of the vanity label.

    Returns a dict describing the best match (longest prefix match, then
    lexicographically smallest label for a deterministic tie-break), or
    ``None`` when ``limit`` candidates are exhausted without a match.

    The returned dict contains ``seed_phrase`` -- the SECRET that controls
    ``wallet_address``. Store it safely and never log or print it.

    ``entropy_source`` is a callable returning 16 bytes per candidate. It
    defaults to ``secrets.token_bytes``; only tests should pass anything else.
    A predictable source produces keys an attacker can regenerate.
    """
    validate_agent_name(agent_name)
    if not isinstance(prefix, str) or prefix == "":
        raise ValueError("prefix must be a non-empty string")
    if entropy_source is None:
        entropy_source = _secure_entropy
    limit = max(0, int(limit))
    prefix_norm = prefix.lower()

    best: Optional[Tuple[int, str, Dict[str, Any]]] = None
    attempts = 0
    for _ in range(limit):
        wallet = _wallet_from_entropy(entropy_source())
        pubkey_hex = wallet.public_key_hex
        h = compute_vanity_hash(agent_name, fingerprint, pubkey_hex)
        attempts += 1
        if not h.startswith(prefix_norm):
            continue
        vanity_label = format_vanity_label(agent_name, fingerprint, pubkey_hex)
        match_len = _prefix_match_len(h, prefix_norm)
        if best is not None and (-match_len, vanity_label) >= (-best[0], best[1]):
            continue
        seed_words: List[str] = list(wallet.seed_phrase)
        best = (
            match_len,
            vanity_label,
            {
                "vanity_label": vanity_label,
                "wallet_address": wallet.address,
                "public_key": pubkey_hex,
                "hash": h,
                "agent_name": agent_name,
                "fingerprint": fingerprint,
                "attempts": attempts,
                "seed_phrase": seed_words,
            },
        )

    if best is None:
        return None
    return best[2]


def bind_agent(
    agent_name: str,
    fingerprint: Optional[str],
    keypair_seed: Any = None,
    public_key: Optional[str] = None,
) -> Dict[str, str]:
    """Record an agent name against a wallet public key and a fingerprint.

    Give exactly one of ``public_key`` (64 hex characters, preferred) or
    ``keypair_seed`` (the wallet's own 32-byte private key). The seed must be
    the wallet's real secret; never derive it from the agent name, the
    fingerprint or any other public value.

    The returned ``binding_hash`` mixes ``agent_name``, ``fingerprint`` and
    ``public_key``, so the same name with a different fingerprint gives a
    different hash. The fingerprint is self-reported and unverified.

    Returns:
        ``{"agent_name", "fingerprint", "public_key", "binding_hash"}`` -- all
        public values; the seed is never returned.
    """
    validate_agent_name(agent_name)
    if (keypair_seed is None) == (public_key is None):
        raise ValueError("give exactly one of keypair_seed or public_key")
    if fingerprint is None:
        fingerprint = hardware_fingerprint()
    if public_key is not None:
        public_key = _normalize_public_key(public_key)
    else:
        public_key = _seed_to_pubkey_hex(keypair_seed)
    binding_hash = hashlib.sha256(
        (agent_name + fingerprint + public_key).encode("utf-8")
    ).hexdigest()
    return {
        "agent_name": agent_name,
        "fingerprint": fingerprint,
        "public_key": public_key,
        "binding_hash": binding_hash,
    }
