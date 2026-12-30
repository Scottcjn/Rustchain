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

## Wallet CLI (`rustchain-wallet`)

The SDK installs two console_script entry points — `rustchain` and
`rustchain-wallet` — that run the same CLI, so the bounty's wallet command
names work verbatim (bounty #39):

```bash
# Create a new wallet (BIP39 seed phrase + Ed25519 keypair)
rustchain-wallet create
rustchain-wallet wallet create --json   # {"version": 1, "address": "RTC...", "seed_phrase": [...], "derivation_path": "..."}

# Check balance (address only)
rustchain-wallet balance <address>
rustchain-wallet wallet balance <address>

# Send RTC from a keystore file (signed transfer via POST /wallet/transfer/signed)
rustchain-wallet send <to> <amount> --from <keystore.json>
rustchain-wallet wallet send <to> <amount> --keystore <keystore.json>

# Seed phrase form (still supported)
rustchain-wallet wallet send <from> <to> <amount> --seed "word1 word2 ..."
```

> **The keystore file is not encrypted.** It is the seed phrase in plain JSON,
> the same thing `rustchain wallet create --json` prints. Anyone who can read
> the file can spend the wallet. Keep it mode 600 (`chmod 600 keystore.json`);
> on POSIX the CLI prints a warning on stderr when the file is readable by
> group or others. `--from` is an alias for `--keystore`; passing both is an
> error.

Keystore file shape — identical to `rustchain wallet create --json` output
(the keystore `address` is checked against the sender; a mismatch exits 1
with `Address mismatch`):

```json
{
  "seed_phrase": ["abandon", "ability", "...", "about"],
  "address": "RTC1a2b3c4d5e6f..."
}
```

Error behavior: a missing/unreadable keystore file or invalid keystore JSON
exits 1 with a `keystore` message on stderr (never a traceback); the seed
phrase form keeps exiting 1 on bad word counts; unknown transfer results
keep exiting 3 (check the sender balance before retrying).

## Vanity agent labels & hardware binding

A vanity **label** ties an *agent name* to a wallet's public key and a machine
fingerprint:

```
RTC-<agent-name>-<hash>
```

where `<hash>` is the first 6 hex characters of
`sha256(agent_name + hardware_fingerprint + public_key)`.

> **A vanity label is a display name, not a wallet address.** The node only
> accepts `RTC` + 40 hex characters. Never send RTC to a vanity label; use the
> `wallet_address` shown beside it.

What this does and does not give you:

- The hash is 6 hex characters (24 bits), so two agents can share a label.
  Treat it as a nickname, never as proof of identity.
- The hardware fingerprint is a sha256 of `platform.uname()`, `uuid.getnode()`
  and `os.cpu_count()`, **computed on the client and not verified by anyone**.
  It can be passed in as any string. A binding record therefore documents a
  claim; it does not enforce "one agent per physical machine".
- The blocklist is an exact, case-insensitive match. `admin` is rejected;
  `Admin1` is not.

Agent name rules:

- alphanumeric only (`A-Z`, `a-z`, `0-9`), 3-20 characters
- rejected (clean `ValueError`, never a traceback) if too short/long or
  non-alphanumeric
- reserved names (case-insensitive): `admin`, `system`, `node`, `miner`,
  `faucet`, `rustchain`, `foundation`, `treasury`, `bot`

Key handling:

- Labels and binding records are computed for a wallet **you already hold**
  (its seed phrase or public key). No key is ever derived from the agent name,
  the fingerprint or any other public value.
- Mining draws every candidate from `secrets.token_bytes`. The mined wallet is
  an ordinary 12-word seed-phrase wallet.
- `cryptography` is required. There is no fallback key if it is missing, and
  raw keypair seeds must be exactly 32 bytes.

```python
from rustchain_sdk.vanity import (
    validate_agent_name,
    hardware_fingerprint,
    format_vanity_label,
    generate_vanity_wallet,
    mine_vanity_prefix,
    bind_agent,
)

fp = hardware_fingerprint()                 # self-reported sha256 hex for this machine
wallet, label = generate_vanity_wallet("alpha", fp)   # (RustChainWallet, "RTC-alpha-<6hex>")
label = format_vanity_label("alpha", fp, wallet.public_key_hex)

# Mine a new wallet whose 6-hex hash starts with a prefix. The result contains
# "seed_phrase": that is the wallet's secret. Store it; never log or print it.
match = mine_vanity_prefix("alpha", fp, "a", limit=20000)

# Binding record for a wallet you hold (public values only):
record = bind_agent("alpha", fp, public_key=wallet.public_key_hex)
# {"agent_name": "alpha", "fingerprint": fp, "public_key": "...", "binding_hash": "..."}
```

### CLI

```bash
# Vanity label for an existing wallet (give --seed or --public-key)
rustchain vanity label --name alpha --public-key <64 hex>
rustchain vanity label --name alpha --seed "word1 word2 ..." --prefix a --json

# Binding record for an existing wallet (public values only)
rustchain vanity bind --name alpha --public-key <64 hex> --json

# Mine a NEW wallet whose vanity hash starts with a prefix. --out is required:
# the seed phrase is written there (new file, mode 0600, never overwritten)
# and is never printed.
rustchain vanity mine --name alpha --prefix a --limit 20000 --out alpha.wallet.json --json
```

The `--out` file holds the seed phrase **unencrypted**, in the same shape as
`RustChainWallet.export()`. Move it somewhere safe and keep it private.

`--json` output keys:

| command | keys |
|---|---|
| `vanity label` | `command`, `agent_name`, `fingerprint`, `vanity_label`, `wallet_address`, `public_key`, `prefix`, `prefix_match` |
| `vanity bind` | `command`, `agent_name`, `fingerprint`, `public_key`, `binding_hash` |
| `vanity mine` | `command`, `agent_name`, `fingerprint`, `prefix`, `found`, `vanity_label`, `wallet_address`, `public_key`, `hash`, `attempts`, `wallet_file` (when found) / `found: false` + `attempts` when exhausted |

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
| `governance_propose(...)` | Submit a signed governance proposal |
| `governance_vote(...)` | Submit a signed governance vote |
| `governance_proposals_page(...)` | One page of proposals |
| `get_governance_proposal(id)` | One proposal with its votes |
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

# Read (no wallet needed: GovernanceManager(client) also works).
page = await governance.list_proposals(limit=20)
detail = await governance.get_proposal(1)

# Build the exact signed request without sending it.
body = governance.sign_vote(proposal_id=1, vote="yes")

# Sign and submit.
proposal = await governance.propose("Title", "What this proposal changes and why")
result = await governance.vote(proposal_id=proposal["id"], vote="yes")
print(result["vote_weight"])
```

These call the node's `/governance/propose`, `/governance/proposals`,
`/governance/proposal/<id>` and `/governance/vote` routes. Requests are signed
with the wallet's Ed25519 key over canonical JSON (sorted keys, compact
separators); each uses a fresh single-use nonce. Votes are `yes` or `no`.

The node applies the rules: a proposer needs a balance above the node's
minimum, a voter needs a recent miner attestation and a balance, and the node
sets each vote's weight. A rejected request raises `GovernanceError` with the
node's error code (for example `inactive_miner` or `already_voted`).

From the command line:

```
rustchain governance list
rustchain governance show 1
rustchain governance propose "Title" "Description" --seed "..."
rustchain governance vote 1 yes --seed "..."
```

`--sign-only` prints the signed request instead of sending it. The seed can be
given in `RUSTCHAIN_SEED_PHRASE` instead of `--seed`.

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
