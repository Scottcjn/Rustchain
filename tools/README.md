# tools

Command-line utilities and analysis helpers for RustChain.

## `temporal_validation.py` — Entropy Profile Temporal Validation (bounty #19)

Self-contained, stdlib-only module that tracks how a miner's hardware
fingerprint evolves across attestations and flags statistical anomalies.

Real hardware is **consistent-but-drifting** (clock drift CV in a narrow band
that shifts slowly with temperature/aging; cache timing stable with seasonal
thermal variation; thermal entropy varies with ambient conditions but
predictably). Fake/emulated fingerprints are either perfectly identical
(deterministic emulator) or wildly different each time (naive randomizer).

### API

- `FingerprintHistory(miner_id, db_path=...)` — SQLite store
  (`miner_fingerprint_history`: `miner_id TEXT, ts INTEGER, fingerprint_json TEXT`,
  `PRIMARY KEY(miner_id, ts)`). Keeps the last `HISTORY_PER_MINER` (10) snapshots
  per miner; older rows are pruned on insert (bounded 10-row window, no full scan).
- `FingerprintHistory.stats(miner_id)` — running mean / sample variance / std per
  numeric metric key found in the stored JSON (`clock_drift_cv`, `thermal_entropy`,
  `cache_timing_entropy`, …).
- `validate_temporal_consistency(fingerprint, history) -> dict` — returns
  `{miner_id, verdict, score, reasons, metrics}` where `verdict` is one of
  `real` | `too_stable` | `too_variable` | `insufficient_data`.
- CLI: `python tools/temporal_validation.py --miner <id> --fingerprint <json|path> [--db path] [--json]`
  prints the verdict; exit code `0` for `real`/`insufficient_data`, `2` for
  `too_stable`/`too_variable` (so monitoring can alert).

### Thresholds (each documented in the module with a one-line rationale)

| Constant | Value | Rationale |
|---|---|---|
| `HISTORY_PER_MINER` | 10 | keep only the last 10 attestation fingerprints per miner; bounded window keeps the hot path cheap |
| `MIN_SNAPSHOTS_FOR_VERDICT` | 4 | below 4 snapshots we log `insufficient_data` only — too few points to prove drift or noise |
| `TOO_STABLE_MAX_STD` | 0.0 | all drift metrics bit-identical (std==0) across >=4 snapshots means a replayed or hard-coded fingerprint; catches nothing that adds noise |
| `VARIABLE_CV_MAX` | 0.8 | relative spread (std/\|mean\|) above this means the entropy swings far wider than its own mean — randomizer tell |
| `VARIABLE_SWING_FACTOR` | 2.0 | a single consecutive entropy swing >2x the running mean is too large for real hardware |
| `THERMAL_SIGN_FLIP_RATIO` | 0.75 | thermal entropy flipping sign on >=75% of consecutive samples is erratic randomizer output; real thermal entropy is signed-stable |

SIMD identity / arch / cpu-model keys are treated as *constant-by-design* (real
hardware doesn't change them between attestations) and never count toward
`too_stable`.

### Scope: offline analysis only, not wired into anything

This tool is **not** called by the miner or the node, and its verdict changes no
attestation and no reward. Run it by hand on captured fingerprints.

The node already scores temporal consistency itself, in
`node/rustchain_v2_integrated_v2.2.1_rip200.py`: `append_fingerprint_snapshot`
/ `fetch_miner_fingerprint_sequence` keep the last 10 profiles per miner in the
node database, `validate_temporal_consistency` checks four metrics against
`TEMPORAL_DRIFT_BANDS`, and `apply_temporal_consistency_to_weight` uses the
result when it sets the miner's reward weight. That code is the authority. This
file shares a function name and a table name (`miner_fingerprint_history`) with
it but has a different table layout, so:

- give it its own database file. It refuses a database that already holds the
  node's table, and it never changes a database's journal mode;
- do not import it into the node.

Separately, `node/hardware_binding_v2.py` stores one entropy profile per bound
machine and compares each new attestation with it (30% tolerance on stable
fields, wider on volatile ones) to stop a machine being re-bound to another
wallet. That is an identity check against a single baseline; it does not look
at how values move over time.

### What `too_stable` does and does not catch

`too_stable` fires only when **every** drift metric is bit-identical across at
least 4 snapshots, i.e. the same fingerprint was replayed or hard-coded. One
unchanged field is ignored, because several real fields are integers or
rounded and repeat on honest hardware. An emulator that adds any noise at all
is not caught by this rule.

### Tests

`python -m pytest tools/tests/test_temporal_validation.py -q`
`python -m ruff check tools/temporal_validation.py tools/tests/test_temporal_validation.py --select E9,F63,F7,F82`
`python tools/temporal_validation.py --help`