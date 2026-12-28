# Attestation nonce binding & replay prevention (bounty #18)

Server-side nonce tracking for the miner attestation flow
(`POST /attest/submit`, implemented in
`node/rustchain_v2_integrated_v2.2.1_rip200.py::_submit_attestation_impl`).

## What changed

`attestation/nonce_store.py` is a dependency-free (stdlib only) per-miner nonce
store:

- **Keyed lookup, no full-table scan.** Entries are a dict keyed by the tuple
  `(miner_public_key, nonce)`; every check is an O(1) hash lookup. Cleanup is an
  amortised sweep (at most once every 256 inserts) plus an explicit `prune()`
  that drops entries older than `2 * NONCE_FRESHNESS_SECONDS` (600s). The
  existing sqlite `nonces`/`used_nonces` tables (indexed PRIMARY KEY lookups)
  remain the authoritative cross-process store; this module is an additive fast
  path with a clearer error taxonomy.
- **Documented default window.** `NONCE_FRESHNESS_SECONDS = 300` (5 minutes).
  A nonce is valid for 300s after first-seen. Repeats inside the window are
  rejected; a client-supplied `timestamp` (or `report.server_time`), when
  present, must be within ±150s of server time.
- **Distinct machine-readable errors:**

  | case | http | `error` | `code` |
  |---|---|---|---|
  | duplicate (miner,nonce) within window | 409 | `nonce already used` | `NONCE_ALREADY_USED` |
  | nonce older than the freshness window | 400 | `stale nonce` | `STALE_NONCE` |
  | client timestamp too old | 400 | `timestamp too old` | `TIMESTAMP_TOO_OLD` |
  | client timestamp too new | 400 | `timestamp too new` | `TIMESTAMP_TOO_NEW` |
  | missing nonce | 400 | `missing nonce` | `MISSING_NONCE` |
  | echoed nonce not issued to this miner | 409 | `challenge_invalid` | `CHALLENGE_INVALID` |

- **Challenge-echo binding.** `POST /attest/challenge` records each server-issued
  nonce per miner (`nonce_record_challenge`). `/attest/submit` fast-path checks
  the echoed nonce against the miner's live challenges
  (`nonce_consume_challenge`). Legacy/unbound challenges (no miner identity at
  challenge time) are recorded under the empty-string key and never cause a
  false rejection — the sqlite path stays authoritative.

## Compatibility / migration for older miners

- Older miners that send their own self-chosen nonces keep working: they simply
  must not repeat the same `(miner, nonce)` within the 300s window. Per-miner
  keying means two different miners reusing the same nonce string do not
  collide.
- A payload with no client timestamp is accepted (no client-clock requirement);
  if a `timestamp` / `report.server_time` is present it is checked against
  ±window/2.
- Migration note for operators: **the server now remembers attestation nonces
  for 300s; a replayed nonce is rejected with HTTP 409 `nonce already used`**.
  Miners should request a fresh challenge from `POST /attest/challenge` before
  each attestation and echo the returned nonce exactly.

## Tests

```
python -m pytest attestation/tests/test_nonce_binding.py -q
```

Covers: duplicate same-miner rejection, cross-miner allowance, stale nonce via
time travel, fresh nonce after prune, same-payload replay, challenge echo,
1000 mixed inserts bounded after time jumps, timestamp freshness, prune
behaviour, and wiring markers in the node handler.