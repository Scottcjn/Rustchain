# RustChain Python SDK

> Official Python SDK for the RustChain blockchain network — async-capable, BIP39 wallet support, full RPC coverage.

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://opensource.org/licenses/MIT)
[![Python: 3.8+](https://img.shields.io/badge/Python-3.8+-green.svg)](https://www.python.org/)

## Install

```bash
pip install rustchain
```

For development:
```bash
pip install -e ".[dev]"
```

## Quick Start

```python
import asyncio
from rustchain_sdk import GovernanceManager, RustChainClient, RustChainWallet

async def main():
    # Connect to a RustChain node
    client = RustChainClient("https://rustchain.org")

    async with client:
        # Check node health
        health = await client.health()
        print("Node status:", health)

        # Check wallet balance
        balance = await client.get_balance("C4c7r9WPsnEe6CUfegMU9M7ReHD1pWg8qeSfTBoRcLbg")
        print("Balance:", balance)

        # Create a new wallet
        wallet = RustChainWallet.create()
        print("New wallet address:", wallet.address)
        print("Seed phrase:", " ".join(wallet.seed_phrase))

        # Send a transfer
        result = await client.wallet_transfer_with_wallet(
            wallet,
            to_address="RTCrecipient...",
            amount=10.5,  # RTC
            fee=0,
        )
        print("TX result:", result)

        # Sign and submit a governance vote from the same wallet.
        governance = GovernanceManager(client, wallet)
        vote = await governance.vote(proposal_id=42, vote="yes")
        print("Vote result:", vote)

asyncio.run(main())
```

## CLI

```bash
# Create a new wallet
rustchain wallet create

# Check balance
rustchain wallet balance RTC1a2b3c4d5e6f...

# Send RTC
rustchain wallet send <from> <to> <amount> --seed "word1 word2 ..."

# Node status
rustchain node status

# Current epoch
rustchain epoch info

# List miners
rustchain miners list

# Attest a miner
rustchain attest <wallet_address> --seed "word1 word2 ..."
```

## Vanity agent wallets & hardware binding

Vanity addresses bind an *agent name* to a wallet **and** the machine that
wallet was created on:

```
RTC-<agent-name>-<hash>
```

where `<hash>` is the first 6 hex characters of
`sha256(agent_name + hardware_fingerprint + public_key)`.

Agent name rules:

- alphanumeric only (`A-Z`, `a-z`, `0-9`), 3-20 characters
- rejected (clean `ValueError`, never a traceback) if too short/long or
  non-alphanumeric
- anti-impersonation blocklist (case-insensitive): `admin`, `system`,
  `node`, `miner`, `faucet`, `rustchain`, `foundation`, `treasury`, `bot`

The hardware fingerprint is a sha256 hex of `platform.uname()`,
`uuid.getnode()` and `os.cpu_count()`, computed defensively so it never
crashes when a field is unavailable.

The agent-hardware binding record mixes the fingerprint into its hash, so the
same agent name on a **different** machine produces a **different** binding
hash (one agent per physical machine).

```python
from rustchain_sdk.vanity import (
    validate_agent_name,
    hardware_fingerprint,
    format_vanity_address,
    generate_vanity_wallet,
    mine_vanity_prefix,
    bind_agent,
)

fp = hardware_fingerprint()                 # stable sha256 hex for this machine
wallet, addr = generate_vanity_wallet("alpha", fp)   # (RustChainWallet, "RTC-alpha-<6hex>")
addr = format_vanity_address("alpha", fp, wallet.public_key_hex)

# Mine for a vanity address whose 6-hex hash starts with a prefix (deterministic
# when a seeded random.Random is injected via `rng`):
match = mine_vanity_prefix("alpha", fp, "a", limit=20000, rng=random.Random(42))

# Agent-hardware binding record (same name + different fingerprint -> different
# binding_hash):
record = bind_agent("alpha", fp, keypair_seed)
# {"agent_name": "alpha", "fingerprint": fp, "public_key": "...", "binding_hash": "..."}
```

### CLI

```bash
# Vanity address (+ wallet address) for an agent name
rustchain vanity address --name alpha
rustchain vanity address --name alpha --fingerprint <hex> --prefix a --json

# Agent-hardware binding record
rustchain vanity bind --name alpha --json

# Mine for a vanity address whose hash starts with a prefix
rustchain vanity mine --name alpha --prefix a --limit 20000 --json
```

`--json` output keys:

| command | keys |
|---|---|
| `vanity address` | `command`, `agent_name`, `fingerprint`, `vanity_address`, `wallet_address`, `public_key`, `prefix`, `prefix_match` |
| `vanity bind` | `command`, `agent_name`, `fingerprint`, `public_key`, `binding_hash` |
| `vanity mine` | `command`, `agent_name`, `fingerprint`, `prefix`, `found`, `vanity_address`, `wallet_address`, `public_key`, `hash`, `attempts` (when found) / `found: false` + `attempts` when exhausted |

Validation errors exit with code 1 and a message on stderr; with `--json` the
error is `{"error": "..."}` on stderr (never a traceback).

## API Reference

### RustChainClient

| Method | Description |
|--------|-------------|
| `health()` | Node health check |
| `get_epoch()` | Current epoch info |
| `get_miners()` | List active miners |
| `get_balance(address)` | Wallet balance |
| `get_wallet_history(address, limit)` | Transaction history |
| `transfer_signed(...)` | Submit signed transfer |
| `attest_challenge(miner_public_key)` | Request attestation challenge |
| `attest_submit(...)` | Submit attestation |
| `beacon_submit(envelope)` | Submit beacon envelope |
| `governance_propose(...)` | Submit governance proposal |
| `governance_vote(...)` | Cast governance vote |
| `GovernanceManager(client, wallet)` | Sign and submit governance votes/proposals with a wallet |
| `explorer_blocks(limit)` | Recent blocks |
| `explorer_transactions(address, limit)` | Transactions |
| `get_epoch_rewards(epoch)` | Epoch rewards |
| `wallet_transfer_with_wallet(wallet, ...)` | Sign & send with wallet |

### RustChainWallet

```python
# Create wallet
wallet = RustChainWallet.create()           # 12 words by default
wallet = RustChainWallet.create(strength=256)  # 24 words

# From seed phrase
wallet = RustChainWallet.from_seed_phrase(["abandon", "ability", ...])

# Sign transfer
transfer = wallet.sign_transfer(to_address, amount, fee)

# Export/Import
data = wallet.export()
restored = RustChainWallet.import_(data)

# Properties
wallet.address       # RTC address
wallet.public_key_hex
wallet.seed_phrase   # Keep secret!
```

### GovernanceManager

```python
from rustchain_sdk import GovernanceManager

governance = GovernanceManager(client, wallet)

# Dry-run/audit the exact signed payload.
payload = governance.sign_vote(proposal_id=42, vote="abstain")

# Submit a signed vote through RustChainClient.governance_vote().
result = await governance.vote(proposal_id=42, vote="yes")

# Submit proposals using the wallet address as proposer.
proposal = await governance.propose(
    proposal_type="param_change",
    description="Lower testnet quorum",
    payload={"key": "quorum", "value": 0.4},
)
```

Vote signatures are generated over canonical JSON with the domain
`rustchain.governance.vote.v1`, so governance signatures are not reusable as
transfer or attestation signatures.

## Exceptions

All exceptions inherit from `RustChainError`:

- `ConnectionError` — Node unreachable or SSL error
- `APIError` — RPC returned an error (non-2xx status)
- `ValidationError` — Invalid input parameters
- `WalletError` — Wallet operation failed
- `AttestationError` — Attestation flow error
- `GovernanceError` — Governance operation failed

## Requirements

- Python 3.8+
- `httpx>=0.25.0` (async HTTP)
- `click>=8.0.0` (CLI)

Optional:
- `cryptography>=41.0.0` (for real Ed25519 signatures)

## License

MIT — kuanglaodi2-sudo
