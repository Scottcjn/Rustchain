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

## Spend RTC on BoTTube services

RTC earned through mining and bounties can be spent on real BoTTube
services (API passes, AI video renders, POWER8 inference) through the
`/api/rtc/*` gateway. The SDK wraps all four endpoints with typed
results and `Decimal` amounts — no float ever carries money.

```python
from rustchain_sdk.bottube import BoTTubeClient

client = BoTTubeClient.from_env()  # API key from BOTTUBE_API_KEY (explicit opt-in)
purchase = client.pay("inference_single")          # 3 RTC, one POWER8 chat
result = client.use(purchase.service_token)        # consume one use
history = client.purchases()                       # history + balance
```

The three-line flow: `pay` debits the RTC balance and returns a service
token (shown once — store it), `use` consumes one use of that token, and
`purchases` lists history with the current balance. `list_services()`
returns the catalog with `Decimal` prices. Errors are typed:
`InsufficientBalanceError` (HTTP 402, carries balance/cost/need),
`UnknownServiceError`, `QuantityLimitError` (quantity must be 1–100),
`ExpiredTokenError`, `TokenExhaustedError`, and `InvalidTokenError`.
The plain `BoTTubeClient()` constructor never reads the environment
(existing callers are unaffected); `from_env()` opts in to
`BOTTUBE_API_KEY`. If `pay()` fails ambiguously — timeout, connection
reset, HTTP 408/5xx, or a 200 with no usable token — it raises
`PaymentOutcomeUnknownError`: the RTC may already be spent, so run
`services purchases` before retrying. A 200 that carries a token
always returns it, with any unparseable sibling fields (`amount_rtc`,
`expires_at`, …) as `None` and the raw body on `purchase.raw`.

The same flow from the CLI (the API key is read from `BOTTUBE_API_KEY`,
never a flag, so it stays out of shell history):

```bash
rustchain services list
rustchain services buy inference_single        # prints 3 RTC × 1, asks first
rustchain services use <token>                 # or set BOTTUBE_SERVICE_TOKEN
rustchain services purchases --json
```

`buy` prints `price × qty` and asks for confirmation unless `--yes` is
given; every `services` command accepts `--json`. See
`examples/rtc_purchase_proof.py` for a dry-run-first purchase proof.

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
