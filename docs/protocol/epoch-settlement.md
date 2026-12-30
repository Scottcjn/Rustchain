# RustChain Epoch Settlement

Epoch settlement splits the **epoch pot** (1.5 RTC) among the miners enrolled
for an epoch, in proportion to their weight. This file is written from the
node code on `main`; every query and function below is quoted from it. The
older [epoch-settlement.md](../epoch-settlement.md) one directory up covers
the same subject; where the two disagree, check the code named here.
Companion files: [protocol overview](./overview.md),
[attestation flow](./attestation-flow.md).

## 1. Epoch structure

| Metric | Value | Source |
| --- | --- | --- |
| Slot (block) time | 600 s | `BLOCK_TIME` |
| Slots per epoch | 144 (about 24 h) | `EPOCH_SLOTS`, `blocks_per_epoch` in `GET /epoch` |
| Epoch pot | 1.5 RTC = 1,500,000 micro-RTC, fixed, no halving | `PER_EPOCH_URTC` in `node/rewards_implementation_rip200.py` |
| Supply cap | 8,388,608 RTC (2^23) | `TOTAL_SUPPLY_URTC` |

## 2. Who is in the settlement

The miner list for an epoch is the `epoch_enroll` table, which has one row
per epoch and miner:

```sql
CREATE TABLE IF NOT EXISTS epoch_enroll (epoch INTEGER, miner_pk TEXT, weight INTEGER, PRIMARY KEY (epoch, miner_pk))
```

Rows are written when an attestation is accepted and by
`POST /epoch/enroll`, both with `INSERT OR IGNORE`, so the first enrollment
of a miner in an epoch stands. Settlement reads it with:

```sql
SELECT miner_pk, weight FROM epoch_enroll WHERE epoch = ?
```

(`calculate_epoch_rewards_time_aged` in
`node/rip_200_round_robin_1cpu1vote.py`, and `finalize_epoch` in the
integrated node.) Only when an epoch has no `epoch_enroll` rows does
`calculate_epoch_rewards_time_aged` fall back to `miner_attest_recent`,
taking miners whose last attestation is within `ATTESTATION_TTL = 86400`
seconds (24 hours) of the epoch window.

An earlier draft of this file described an `enrollments` table and a
20-minute activity filter. Neither exists in the node.

## 3. Weights

`epoch_enroll.weight` is an integer in fixed-point units
(`EPOCH_WEIGHT_SCALE = 1_000_000_000` units per 1.0x). It is set at
enrollment from the miner's antiquity multiplier (see
[overview](./overview.md#4-antiquity-multipliers--vintage-hardware-is-rewarded)).

At settlement:

- A miner whose fingerprint did not pass gets weight 0
  (`# STRICT: VMs/emulators with failed fingerprint get ZERO weight`), and is
  also enrolled with `FAILED_FINGERPRINT_WEIGHT_UNITS = 0`.
- Otherwise the enrolled weight is used. If there is no enrolled weight (the
  fallback path), the weight is the time-aged multiplier for the stored
  architecture.
- A Warthog dual-mining bonus may then be applied to a nonzero weight.

## 4. Splitting the pot

The split is integer arithmetic in micro-RTC, so there is no floating-point
residue to correct. From `node/rip_200_round_robin_1cpu1vote.py`:

```python
def _distribute_reward_by_weight(
    weighted_miners: List[Tuple[str, int]], total_reward_urtc: int
) -> Dict[str, int]:
    eligible_miners = [(m, int(w)) for m, w in weighted_miners if int(w) > 0]
    if not eligible_miners:
        return {}

    total_reward = max(int(total_reward_urtc), 0)
    if total_reward == 0:
        return {miner_id: 0 for miner_id, _ in eligible_miners}

    total_weight = sum(weight for _, weight in eligible_miners)
    if total_weight <= 0:
        return {}

    allocated = 0
    allocations = []
    for order, (miner_id, weight) in enumerate(eligible_miners):
        product = total_reward * weight
        share, remainder = divmod(product, total_weight)
        allocated += share
        allocations.append([miner_id, share, remainder, order])

    leftover = total_reward - allocated
    if leftover > 0:
        for allocation in sorted(
            allocations,
            key=lambda row: (-row[2], row[3]),
        )[:leftover]:
            allocation[1] += 1

    return {miner_id: share for miner_id, share, _remainder, _order in allocations}
```

Each miner gets `floor(pot * weight / total_weight)` micro-RTC, and the few
micro-RTC left over go one each to the miners with the largest remainders.
The shares always sum to the pot exactly.

### Worked example

This is arithmetic on the formula above, not output from a node. Pot
1,500,000 micro-RTC; weights 2.5, 2.0, 1.2, 0.8, 0.8 (total 7.3):

| Miner | Weight | Share (micro-RTC) | RTC |
| --- | --- | --- | --- |
| A (G4) | 2.5 | 513,699 | 0.513699 |
| B (G5) | 2.0 | 410,959 | 0.410959 |
| C (M1) | 1.2 | 246,575 | 0.246575 |
| D (modern x86_64) | 0.8 | 164,384 | 0.164384 |
| E (modern x86_64) | 0.8 | 164,383 | 0.164383 |
| Total | 7.3 | 1,500,000 | 1.5 |

The floor shares sum to 1,499,997. The three leftover micro-RTC go one each
to the largest remainders: B, then A, then D (D and E tie, and D is earlier
in the list).

## 5. What settlement writes

From `settle_epoch_rip200` in `node/rewards_implementation_rip200.py`, in one
transaction:

1. Return early if `epoch_state.settled` is already 1 for the epoch.
2. Clamp the pot to the remaining supply:
   `min(PER_EPOCH_URTC, max(0, TOTAL_SUPPLY_URTC - total_balances(db)))`.
3. Compute the shares. If no miner is eligible, roll back and return
   `{"ok": false, "error": "no_eligible_miners"}`; nothing is carried into
   the next epoch's pot.
4. For each miner:

```sql
INSERT INTO balances (miner_id, amount_i64) VALUES (?, ?)
  ON CONFLICT(miner_id) DO UPDATE SET amount_i64 = amount_i64 + ?;
INSERT INTO ledger (ts, epoch, miner_id, delta_i64, reason) VALUES (?, ?, ?, ?, ?);
INSERT INTO epoch_rewards (epoch, miner_id, share_i64) VALUES (?, ?, ?);
```

5. Mark the epoch:
   `UPDATE epoch_state SET settled = 1, settled_ts = ? WHERE epoch = ?`
   (or insert the row if it does not exist).

The integrated node also has its own `finalize_epoch`, called when the
headers for an epoch reach `EPOCH_SLOTS`; it reads the same `epoch_enroll`
query and the same `epoch_state.settled` flag. An administrator can run
settlement for an epoch through `POST /rewards/settle`, which requires the
`X-Admin-Key` header.

```mermaid
flowchart TD
    A[Epoch has its 144 slots] --> B{epoch_state.settled = 1?}
    B -- yes --> Z[Stop]
    B -- no --> C[Read epoch_enroll for the epoch]
    C --> D[Weight 0 for failed fingerprints]
    D --> E{Any weight above 0?}
    E -- no --> F[No rewards written; epoch stays unsettled]
    E -- yes --> G[Integer split of the pot by weight]
    G --> H[Write balances, ledger, epoch_rewards]
    H --> I[Set epoch_state.settled = 1]
```

## 6. Edge cases

| Case | Behavior in code |
| --- | --- |
| No eligible miners | No rewards; `no_eligible_miners`. The pot does not roll over |
| Single eligible miner | Receives the whole pot |
| Failed fingerprint | Weight 0, no share |
| Supply cap reached | Epoch marked settled with nothing distributed (`supply_cap_reached`) |
| Settlement called twice | Second call returns `already_settled` |

## 7. Ergo anchoring

Anchoring is separate from settlement. `settle_epoch_rip200` does not call
it. `node/rustchain_ergo_anchor.py` periodically commits RustChain state to
an Ergo chain and stores, in the box registers, the RustChain height (R4), a
commitment hash (R5) and a timestamp (R6). The node lists recorded anchors at
`GET /anchor/list`. This document does not describe a "settlement hash"; an
earlier draft did, and no such hash is computed in the settlement code.

## 8. Checking a settlement

```bash
# Current epoch and how many miners are enrolled
curl -sk https://50.28.86.131/epoch

# Your balance
curl -sk "https://rustchain.org/wallet/balance?miner_id=dual-g4-125"
```

`GET /rewards/epoch/<epoch>` returns the per-miner `share_i64` and
`share_rtc` of a settled epoch, but both public addresses refused it on
2026-12-30 (see the [API reference](./api-reference.md#10-other-read-routes)).
On the node itself:

```sql
SELECT miner_id, share_i64 FROM epoch_rewards WHERE epoch = ?;
```

## 9. Where settlement is in the code

| Concern | Location |
| --- | --- |
| Settlement transaction, `POST /rewards/settle` | `node/rewards_implementation_rip200.py` (`settle_epoch_rip200`) |
| Weights and the split | `node/rip_200_round_robin_1cpu1vote.py` (`calculate_epoch_rewards_time_aged`, `_distribute_reward_by_weight`) |
| Automatic settlement, enrollment, `GET /epoch` | `node/rustchain_v2_integrated_v2.2.1_rip200.py` (`finalize_epoch`, `enroll_epoch`) |
| Ergo anchoring | `node/rustchain_ergo_anchor.py` |

## 10. Further reading

- [Protocol overview](./overview.md)
- [Attestation flow](./attestation-flow.md)
- [Token economics](../token-economics.md)
- [Glossary](./glossary.md)
