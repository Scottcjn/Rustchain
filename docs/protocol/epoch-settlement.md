# RustChain Epoch Settlement

Epoch settlement is how RustChain distributes the **epoch pot** (1.5 RTC)
among enrolled miners at the end of each epoch, then anchors the result to
Ergo. Companion to the [protocol overview](./overview.md) and
[attestation flow](./attestation-flow.md). Canonical detail lives in
[epoch-settlement.md](../epoch-settlement.md) (repo root) and the
[token economics](../token-economics.md).

> Settlement is an epoch-scoped accounting operation. The reward formula is
> proportional to eligible weight; the exact live response and node
> implementation remain authoritative.

## 1. Epoch structure

```
Epoch duration: ~24 hours (144 slots x 10 minutes)

Slot 0    Slot 1    Slot 2    ...    Slot 143   Slot 144 (settlement)
+---------+---------+---------+------+----------+-------------------+
| Attest  | Attest  | Attest  | ...  | Attest   | Calculate & distribute |
+---------+---------+---------+------+----------+-------------------+
          ^                                        ^
    Miners submit attestations            Rewards credited to wallets
    every 10 minutes                      Settlement hash -> Ergo
```

| Metric | Value |
| --- | --- |
| Epoch duration | ~24 h |
| Slots per epoch | 144 |
| Slot duration | 10 min (600 s) |
| Epoch pot | 1.5 RTC (fixed, no halving) |
| Settlement delay | ~5 min (Ergo anchoring) |

## 2. Reward calculation

### Step 1 — Collect enrolled miners

At slot 144 the node queries active enrollments for the epoch, keeping only
devices that attested within the last 20 minutes (`last_attest > now - 1200`).

```python
def get_enrolled_miners(epoch):
    return db.query("""
        SELECT miner_id, multiplier, last_attest
        FROM enrollments
        WHERE epoch = ?
          AND last_attest > ?
    """, (epoch, time.time() - 1200))
```

### Step 2 — Total antiquity weight

Each miner's weight is its antiquity multiplier (see
[overview](./overview.md#4-antiquity-multipliers)).

```python
def calculate_total_weight(miners):
    total = 0.0
    for miner in miners:
        total += miner["multiplier"]
    return total
```

Example: G4=2.5, G5=2.0, two x86=1.0 each, M1=1.2 → total weight **7.7**.

### Step 3 — Individual rewards

Each miner receives a proportional share of the pot:

```python
def calculate_reward(miner_multiplier, total_weight, epoch_pot=1.5):
    return epoch_pot * (miner_multiplier / total_weight)
```

### Step 4 — Normalize

Floating-point sums rarely equal exactly 1.5 RTC, so the largest reward is
adjusted to absorb the residual:

```python
def normalize_rewards(rewards, epoch_pot=1.5):
    total = sum(rewards.values())
    if abs(total - epoch_pot) < 0.001:
        largest = max(rewards, key=rewards.get)
        rewards[largest] += (epoch_pot - total)
    return rewards
```

### Worked example

```
Epoch pot: 1.5 RTC   Total weight: 7.7

Miner A (G4, 2.5x):  1.5 x (2.5 / 7.7) = 0.487 RTC
Miner B (G5, 2.0x):  1.5 x (2.0 / 7.7) = 0.390 RTC
Miner C (x86, 1.0x): 1.5 x (1.0 / 7.7) = 0.195 RTC
Miner D (x86, 1.0x): 1.5 x (1.0 / 7.7) = 0.195 RTC
Miner E (M1, 1.2x):  1.5 x (1.2 / 7.7) = 0.234 RTC
                     ─────────
Total distributed:    1.501 RTC  (normalized to 1.5)
```

## 3. Settlement flow diagram

```mermaid
flowchart TD
    A[Slot 144 reached] --> B[Query enrolled miners from DB]
    B --> C{Any enrolled miners?}
    C -- No --> D[Record EMPTY_EPOCH settlement]
    D --> E[Rollover pot to next epoch]
    C -- Yes --> F[Filter active: last_attest within 20 min]
    F --> G[Sum antiquity multipliers = total weight]
    G --> H[Per-miner reward = pot x multiplier / total weight]
    H --> I[Normalize rewards to 1.5 RTC]
    I --> J[Credit RTC to miner wallets]
    J --> K[Generate settlement hash SHA-256]
    K --> L[Anchor hash to Ergo box register R4]
    L --> M[Record settlement + Ergo tx id in DB]
    M --> N[Notify via GET /wallet/balance]
    N --> O[Increment epoch counter]
```

## 4. Settlement hash

```python
def generate_settlement_hash(epoch, rewards):
    settlement_data = {
        "epoch": epoch,
        "timestamp": int(time.time()),
        "total_pot": 1.5,
        "total_distributed": sum(rewards.values()),
        "miner_count": len(rewards),
        "rewards": rewards,
    }
    return hashlib.sha256(
        json.dumps(settlement_data, sort_keys=True).encode()
    ).hexdigest()
```

The hash is anchored to the Ergo private chain in a box's R4 register (label
in R5, timestamp in R6), giving external immutability and a verifiable
timestamp. Anyone can confirm a settlement on the Ergo explorer by checking
that R4 contains the settlement hash. See [BCOS.md](../../BCOS.md).

## 5. Distribution steps

1. **Credit wallets.** For each miner, add the reward to `balances`, increment
   `total_earned` and `epochs_participated`, and set `last_epoch`. Create the
   wallet row if it does not exist.
2. **Record settlement.** Insert a row in `settlements` with the epoch,
   pot, distributed total, miner count, settlement hash, and Ergo tx id.
3. **Anchor to Ergo.** Post the settlement hash to the Ergo anchor address.
4. **Notify.** The new balance is visible via `GET /wallet/balance?miner_id=...`.

### Database schema

```sql
CREATE TABLE enrollments (
    id INTEGER PRIMARY KEY,
    miner_id TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    hw_hash TEXT NOT NULL,
    multiplier REAL NOT NULL,
    first_attest INTEGER NOT NULL,
    last_attest INTEGER NOT NULL,
    UNIQUE(miner_id, epoch)
);

CREATE TABLE settlements (
    id INTEGER PRIMARY KEY,
    epoch INTEGER NOT NULL UNIQUE,
    timestamp INTEGER NOT NULL,
    total_pot REAL NOT NULL,
    total_distributed REAL NOT NULL,
    miner_count INTEGER NOT NULL,
    settlement_hash TEXT NOT NULL,
    ergo_tx_id TEXT,
    rewards_json TEXT NOT NULL
);

CREATE TABLE wallets (
    miner_id TEXT PRIMARY KEY,
    balance_rtc REAL NOT NULL DEFAULT 0.0,
    total_earned REAL NOT NULL DEFAULT 0.0,
    epochs_participated INTEGER NOT NULL DEFAULT 0,
    first_epoch INTEGER,
    last_epoch INTEGER
);
```

## 6. Edge cases

| Case | Behavior |
| --- | --- |
| **No enrolled miners** | Pot rolls over to the next epoch (`next_epoch_pot = 1.5 + 1.5`). Settlement recorded as `EMPTY_EPOCH`. |
| **Single miner** | That miner receives the full 1.5 RTC pot regardless of multiplier. |
| **Inactive miner** | Excluded if `last_attest` older than ~20 min at epoch close; earns nothing for that epoch. |
| **Rounding drift** | Largest reward absorbs the residual so the distributed total equals the pot. |

## 7. Settlement timeline (epoch 75 example)

```
2026-02-26 00:00:00 UTC  Epoch 75 starts
2026-02-26 00:10:00 UTC  Slot 1  (10 miners attest)
2026-02-26 00:20:00 UTC  Slot 2  (10 miners attest)
...
2026-02-26 23:50:00 UTC  Slot 143 (9 attest, 1 dropped)
2026-02-27 00:00:00 UTC  Slot 144 — settlement triggered
2026-02-27 00:01:23 UTC  Rewards calculated
2026-02-27 00:02:45 UTC  Wallets credited
2026-02-27 00:03:12 UTC  Settlement hash generated
2026-02-27 00:04:56 UTC  Anchored to Ergo (TX: abc123...)
2026-02-27 00:05:00 UTC  Epoch 76 starts
```

## 8. Monitoring

```bash
# Watch settlement in node logs
tail -f /var/log/rustchain/node.log | grep SETTLEMENT

# Query a past settlement
curl -sk https://50.28.86.131/rewards/epoch/75

# Confirm your balance after settlement
curl -sk "https://50.28.86.131/wallet/balance?miner_id=scott"
```

Node log lines look like:

```
[2026-02-27 00:00:00] SETTLEMENT: Epoch 75 ended
[2026-02-27 00:01:23] SETTLEMENT: 9 miners enrolled, total weight 7.7
[2026-02-27 00:02:45] SETTLEMENT: Distributed 1.5 RTC
[2026-02-27 00:04:56] SETTLEMENT: Anchored to Ergo (TX: abc123...)
```

### Troubleshooting

- **Settlement delayed >10 min:** check Ergo node connectivity, that the
  database is not locked, and node log errors.
- **Reward seems wrong:** confirm you were active at epoch end
  (`last_attest`), then compute `1.5 x (your_multiplier / total_weight)`.
- **Missing reward:** check enrollment (`/lottery/eligibility?miner_id=NAME`),
  that you attested in the last 20 minutes, and your wallet balance.

## 9. Where settlement is enforced

| Concern | Location |
| --- | --- |
| RIP-200 reward settlement | `node/rewards_implementation_rip200.py` (`/rewards/settle`, `/wallet/balance`) |
| Epoch route | `node/api_v1.py` (`/epoch`, `/epoch/current`, `/epoch/info`) |
| Ergo anchoring | `node/rustchain_ergo_anchor.py` (`/anchor/*`) |
| Historical settlement query | `/rewards/epoch/{epoch}` |

## 10. Further reading

- [Protocol overview](./overview.md) — consensus and multipliers
- [Attestation flow](./attestation-flow.md) — enrollment that feeds settlement
- [Token economics](../token-economics.md) — supply, emissions, fees
- [Glossary](./glossary.md) — epoch, pot, antiquity, micro-RTC
- Repo-root canonical: [epoch-settlement.md](../epoch-settlement.md),
  [tokenomics v1](../tokenomics_v1.md)