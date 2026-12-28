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
| `TOO_STABLE_MAX_STD` | 0.0 | a drift metric with std==0 across >=4 snapshots is a frozen deterministic emulator; real hardware must drift |
| `VARIABLE_CV_MAX` | 0.8 | relative spread (std/\|mean\|) above this means the entropy swings far wider than its own mean — randomizer tell |
| `VARIABLE_SWING_FACTOR` | 2.0 | a single consecutive entropy swing >2x the running mean is too large for real hardware |
| `THERMAL_SIGN_FLIP_RATIO` | 0.75 | thermal entropy flipping sign on >=75% of consecutive samples is erratic randomizer output; real thermal entropy is signed-stable |

SIMD identity / arch / cpu-model keys are treated as *constant-by-design* (real
hardware doesn't change them between attestations) and never count toward
`too_stable`.

### Wiring

Called from `node/fingerprint_checks.py:validate_all_checks` (after the per-miner
fingerprint dict is built): it records the fingerprint and attaches
`temporal_verdict` to the attestation payload dict, logging
`[temporal] miner <id>: <verdict> <reasons>`. Best-effort — a failure there never
breaks attestation.

### Tests

`python -m pytest tools/tests/test_temporal_validation.py -q`
`python -m ruff check tools/temporal_validation.py tools/tests/test_temporal_validation.py --select E9,F63,F7,F82`
`python tools/temporal_validation.py --help`