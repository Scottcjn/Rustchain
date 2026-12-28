"""
Vanity agent wallets + agent-hardware binding (bounty #30).

A vanity address binds an *agent name* to a wallet *and* the physical machine
that wallet was created on:

    RTC-<agent-name>-<hash>

where ``<hash>`` is the first 6 hex characters of::

    sha256(agent_name + hardware_fingerprint + public_key)

The agent name is validated (alphanumeric, 3-20 chars) and checked against a
small anti-impersonation blocklist (``admin``, ``system``, ...). The binding
record (``bind_agent``) mixes the hardware fingerprint into its hash so the
same agent name on a *different* machine produces a *different* binding hash:
one agent per physical machine.

All functions are pure/deterministic for a given (name, fingerprint, key) and
never crash on missing hardware information (``hardware_fingerprint`` falls
back gracefully to whatever ``platform``/``uuid``/``os`` can report).
"""

import hashlib
import os
import platform
import random
import uuid

from typing import Any, Dict, Optional, Tuple

from .wallet import RustChainWallet, _load_ed25519

#: Agent names that are reserved for system wallets and must be rejected
#: (case-insensitive) to prevent impersonation.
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
    """Normalize a keypair seed to at most 32 bytes without crashing."""
    if isinstance(seed, bytes):
        data = seed
    elif isinstance(seed, int):
        if seed < 0:
            data = b""
        else:
            length = max(1, (seed.bit_length() + 7) // 8)
            data = seed.to_bytes(length, byteorder="big")
    elif isinstance(seed, str):
        stripped = seed.strip()
        if len(stripped) % 2 == 0 and all(c in "0123456789abcdefABCDEF" for c in stripped) and len(stripped) <= 64:
            try:
                data = bytes.fromhex(stripped)
            except ValueError:
                data = stripped.encode("utf-8")
        else:
            data = stripped.encode("utf-8")
    else:
        data = str(seed).encode("utf-8")
    return (data[:32] if len(data) >= 32 else data.ljust(32, b"\x00"))


def _seed_to_pubkey_hex(seed: Any) -> str:
    """Derive a deterministic public-key hex string from a keypair seed.

    Prefers real Ed25519 (so bindings line up with the wallet's key type);
    falls back to a sha256-derived stand-in if ``cryptography`` is missing so
    ``bind_agent`` never crashes.
    """
    seed_bytes = _seed_to_bytes(seed)
    try:
        Ed25519PrivateKey, Encoding, PublicFormat = _load_ed25519()
        priv = Ed25519PrivateKey.from_private_bytes(seed_bytes[:32])
        pub = priv.public_key()
        return pub.public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    except Exception:
        return hashlib.sha256(b"rustchain-vanity-pubkey:" + seed_bytes[:32]).hexdigest()


def compute_vanity_hash(agent_name: str, fingerprint: str, public_key: str) -> str:
    """First 6 hex chars of sha256(agent_name + fingerprint + public_key)."""
    payload = (agent_name + fingerprint + public_key).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:6]


def format_vanity_address(agent_name: str, fingerprint: str, public_key: str) -> str:
    """Deterministic vanity address ``RTC-<agent-name>-<hash>``."""
    return f"RTC-{agent_name}-{compute_vanity_hash(agent_name, fingerprint, public_key)}"


def _derive_pubkey_bytes(private_key: bytes) -> bytes:
    """Derive the raw Ed25519 public-key bytes for a 32-byte private key."""
    Ed25519PrivateKey, Encoding, PublicFormat = _load_ed25519()
    priv = Ed25519PrivateKey.from_private_bytes(private_key[:32])
    return priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def _wallet_from_entropy(entropy: bytes) -> "RustChainWallet":
    """Build a wallet from raw entropy bytes (used by the mine loop).

    The public key is derived exactly once and passed to the wallet so the
    address and the vanity hash reuse the same derivation (the mine loop runs
    this thousands of times).
    """
    private_key = entropy[:32]
    pub = _derive_pubkey_bytes(private_key)
    address = RustChainWallet.ADDRESS_PREFIX + hashlib.sha256(pub).hexdigest()[:40]
    return RustChainWallet(address=address, private_key=private_key, public_key=pub)


def generate_vanity_wallet(
    agent_name: str,
    fingerprint: str,
    strength: int = 128,
) -> Tuple["RustChainWallet", str]:
    """Create a wallet and return it together with its computed vanity address.

    Returns:
        ``(wallet, vanity_address)`` where ``vanity_address`` is
        ``RTC-<agent_name>-<6 hex>`` derived from the wallet's public key.
    """
    validate_agent_name(agent_name)
    if strength not in (128, 256):
        raise ValueError("Strength must be 128 (12 words) or 256 (24 words)")
    wallet = RustChainWallet.create(strength=strength)
    vanity_address = format_vanity_address(agent_name, fingerprint, wallet.public_key_hex)
    return wallet, vanity_address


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
    rng: Optional[random.Random] = None,
) -> Optional[Dict[str, Any]]:
    """Try up to ``limit`` random keypairs for a vanity address matching ``prefix``.

    ``prefix`` is matched against the 6-hex ``hash`` tail of the vanity address
    (and, as a convenience, against the full vanity address). Matching is
    case-insensitive.

    Returns a dict describing the best match (longest prefix match, then
    lexicographically smallest vanity address for a deterministic tie-break),
    or ``None`` when ``limit`` candidates are exhausted without a match.

    ``rng`` defaults to ``random.Random()``; injecting a seeded
    ``random.Random(42)`` makes the search deterministic for tests.
    """
    validate_agent_name(agent_name)
    if not isinstance(prefix, str) or prefix == "":
        raise ValueError("prefix must be a non-empty string")
    if rng is None:
        rng = random.Random()
    limit = max(0, int(limit))
    prefix_norm = prefix.lower()

    candidates = []
    attempts = 0
    for _ in range(limit):
        wallet = _wallet_from_entropy(rng.randbytes(32))
        pubkey_hex = wallet.public_key_hex
        h = compute_vanity_hash(agent_name, fingerprint, pubkey_hex)
        vanity_address = format_vanity_address(agent_name, fingerprint, pubkey_hex)
        attempts += 1
        if h.startswith(prefix_norm) or vanity_address.startswith(prefix_norm):
            match_len = _prefix_match_len(h, prefix_norm)
            candidates.append(
                (
                    match_len,
                    vanity_address,
                    {
                        "vanity_address": vanity_address,
                        "wallet_address": wallet.address,
                        "public_key": pubkey_hex,
                        "hash": h,
                        "agent_name": agent_name,
                        "fingerprint": fingerprint,
                        "attempts": attempts,
                    },
                )
            )

    if not candidates:
        return None
    best = min(candidates, key=lambda c: (-c[0], c[1]))
    return best[2]


def bind_agent(agent_name: str, fingerprint: str, keypair_seed: Any) -> Dict[str, str]:
    """Bind an agent name to a keypair on a specific hardware fingerprint.

    The returned ``binding_hash`` mixes ``agent_name``, ``fingerprint`` and the
    derived ``public_key`` so the *same* agent name on a *different* machine
    (different fingerprint) produces a *different* binding hash (one agent per
    physical machine).

    Returns:
        ``{"agent_name", "fingerprint", "public_key", "binding_hash"}``
    """
    validate_agent_name(agent_name)
    if fingerprint is None:
        fingerprint = hardware_fingerprint()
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
