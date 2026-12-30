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

## Spending RTC on BoTTube services

BoTTube sells services for RTC (`inference_single`, 3 RTC, is the cheapest).
The SDK talks to BoTTube's `/api/rtc/*` endpoints and the CLI exposes a
`rustchain services` group.

```bash
# List services and their RTC prices (GET /api/rtc/services, public)
rustchain services list

# Buy a service (POST /api/rtc/pay). Prints "price x qty = X RTC" and asks
# for confirmation unless --yes. --json prints the receipt.
rustchain services buy inference_single --yes

# Consume one use of a purchased token (POST /api/rtc/use). Extra
# key=value pairs after the token are passed through in the request body.
rustchain services use <service_token>

# List this account's RTC purchases (GET /api/rtc/purchases)
rustchain services purchases
```

Configuration and auth:

- BoTTube base URL: `--node`, else the `RUSTCHAIN_BOTTUBE_URL` env var,
  default `https://bottube.ai`.
- API key: the `BOTTUBE_API_KEY` env var only. It is never a CLI flag, so
  nothing lands in shell history, and it is never printed. `buy` and
  `purchases` need it; `list` does not.
- The key is sent in the `X-API-Key` header, which is the header BoTTube's
  `/api/rtc/*` routes read. It is not sent as `Authorization: Bearer` there.
- `buy` prints a `service_token`. The server shows it once: store it.

Money:

- Prices are `decimal.Decimal` RTC (`price_rtc`, `amount_rtc`) with the same
  amount as an exact `int` of micro-RTC next to it (`price_micro_rtc`,
  `amount_micro_rtc`). No float is used for an amount. In `--json` output the
  Decimal is written as a string.
- The purchase request carries only `service_key` and `quantity`; the server
  charges its own listed price. `pay()` reads the listing right before it
  buys. It refuses, without sending the purchase, if the service is not
  listed, if the listing cannot be read, or if the listed price differs from
  `expected_price_micro` (the CLI passes the price it showed you).

Errors are clean `exit 1` messages on stderr, never tracebacks:

- no API key, or HTTP 401 -> `AuthenticationError` (the message names `BOTTUBE_API_KEY`)
- 402 / insufficient balance -> `InsufficientBalanceError` (`insufficient balance`)
- unknown service key -> `UnknownServiceError`
- listed price changed -> `PriceMismatchError`
- quantity not 1 to 100 -> `QuantityCapError`
- invalid, expired or used-up token -> `TokenExpiredError`
- anything else -> `APIError`

The Python API mirrors the endpoints and returns typed objects
(`Service`, `PurchaseReceipt`, `UseResult`, `Purchase`; each keeps the server's
JSON in `.raw` and has `.to_dict()`):

```python
from rustchain_sdk.bottube import BoTTubeClient

client = BoTTubeClient(api_key="...")      # needed for pay() and purchases()

services = client.list_services()          # GET /api/rtc/services
svc = next(s for s in services if s.service_key == "inference_single")
# svc.price_rtc -> Decimal("3"); svc.price_micro_rtc -> 3000000

receipt = client.pay(                      # POST /api/rtc/pay
    "inference_single", quantity=1, expected_price_micro=svc.price_micro_rtc
)
# receipt.service_token, receipt.amount_rtc, receipt.balance_remaining_rtc

result = client.use(receipt.service_token)  # POST /api/rtc/use
# result.uses_remaining

purchases = client.purchases()             # GET /api/rtc/purchases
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
