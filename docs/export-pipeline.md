# Attestation Data Export Pipeline (bounty #49)

`rustchain_export.py` exports RustChain miner, epoch, reward, attestation, and
balance data to **CSV**, **JSON**, **JSONL**, and optionally **Parquet**.

The exporter has two modes that share a single writer:

- **Live node API mode** (`--mode api`, default): fetches from a node over HTTP
  with the standard library (no extra dependency). The node URL comes from
  `--node`, else the `RUSTCHAIN_NODE_URL` environment variable, else the
  default `https://rustchain.org`.
- **Local SQLite mode** (`--mode db --db <path>`): reads the node's local
  database directly for complete historical exports.

Both modes write the same file layout and validation artifacts. API mode can
only export what the node's public routes return (see below).

## Usage

```bash
# CSV export to the default data/ directory
python3 rustchain_export.py --format csv --output data/

# JSON + Parquet export against the live node
python3 rustchain_export.py --format json --parquet --output data/

# JSONL stream from a local SQLite db
python3 rustchain_export.py --mode db --db rustchain.sqlite --format jsonl --output data/

# Date-range filtering (applies to timestamp-bearing tables: miners, epochs,
# rewards, attestations; balances are current state and are never filtered)
python3 rustchain_export.py --mode db --db rustchain.sqlite --format csv --output data/ --from 2025-12-01 --to 2026-02-01

# Legacy IP node endpoints that need TLS verification disabled
python3 rustchain_export.py --mode api --node https://50.28.86.131 --insecure --format csv --output data/
```

`--from`/`--to` accept `YYYY-MM-DD`, ISO 8601 timestamps, or Unix seconds.

## Output files

Each run writes, into `--output` (default `data/`):

| File | Schema (API names) |
| --- | --- |
| `miners.csv` / `.json` / `.jsonl` / `.parquet` | `miner_id`, `architecture`, `last_attestation_ts`, `total_earnings_rtc` |
| `epochs.csv` / ... | `epoch`, `timestamp`, `pot_size`, `settlement_status` |
| `rewards.csv` / ... | `epoch`, `miner_id`, `share_i64` (raw micro-RTC integer), `amount_rtc` (the same value in RTC) |
| `attestations.csv` / ... | `miner_id`, `timestamp`, `device_info` |
| `balances.csv` / ... | `miner_id`, `balance_rtc` |

Plus validation artifacts:

- `data/_counts.json` — row counts per table, mode/format/generated_at, and
  `skipped`: any table that was left out, with the reason.
- `data/_manifest.sha256` — sha256 digest of every file written (`<sha256>  <file>`).

## Endpoints used (api mode)

Only routes the node serves are called:

- `GET /api/miners` → `miners`, and `attestations` (the node has no public
  route that lists attestations, so this table holds each miner's latest
  attestation)
- `GET /epoch` → `epochs` (one row: the epoch in progress)
- `GET /wallet/balance?miner_id=...` → `balances`
- `GET /rewards/epoch/<epoch>` → `rewards` for the last settled epoch
  (`/epoch` minus one)

Limits of API mode:

- `total_earnings_rtc` is blank; the API reports balances, not earnings. Use
  db mode for earnings.
- Not every deployment exposes `/rewards/epoch/<epoch>` to the public. When the
  node refuses it, no `rewards` file is written, a note is printed on stderr,
  and the reason is recorded under `skipped` in `_counts.json`.
- If `/api/miners` or `/epoch` cannot be fetched the run stops with exit code 1.

## Tables read (db mode)

- `miner_attest_recent` → `miners` and `attestations`
- `epoch_state` → `epochs`
- `epoch_rewards` → `rewards` (per-miner per-epoch rewards) and total miner earnings
- `balances` → `balances` (current RTC balances, micro-RTC normalized)

Missing tables export as empty files with the canonical header, so partial
backup snapshots still validate.

## Streaming and memory

CSV/JSON/JSONL are written row-by-row (no full in-memory buffer), so large
datasets (100k+ rows) do not OOM. `--parquet` writes `.parquet` files when
`pyarrow` is importable; without pyarrow the flag is ignored with a warning and
the primary format files are still written.

## Tests

```bash
python -m pytest tests/test_rustchain_export.py -q
python -m ruff check rustchain_export.py tests/test_rustchain_export.py --select E9,F63,F7,F82
```

The suite uses `httpx.MockTransport` pages shaped like the node's real
responses (no live network), a fake
SQLite database with 3 rows per table, asserts CSV parses with the canonical
headers and that JSON matches the API shapes, verifies the date filter excludes
out-of-range rows, runs a 100k-row export as a subprocess that must exit 0, and
checks `_counts.json` / `_manifest.sha256` are written and correct.