# Attestation Data Export Pipeline (bounty #49)

`rustchain_export.py` exports RustChain miner, epoch, reward, attestation, and
balance data to **CSV**, **JSON**, **JSONL**, and optionally **Parquet**.

The exporter has two modes that share a single writer:

- **Live node API mode** (`--mode api`, default): fetches from a node over HTTP
  via `httpx`. The node URL comes from `--node`, else the `RUSTCHAIN_NODE_URL`
  environment variable, else the default `https://50.28.86.131`.
- **Local SQLite mode** (`--mode db --db <path>`): reads the node's local
  database directly for complete historical exports.

Both modes produce identical output files and validation artifacts.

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
| `rewards.csv` / ... | `epoch`, `miner_id`, `reward_rtc` |
| `attestations.csv` / ... | `miner_id`, `timestamp`, `device_info` |
| `balances.csv` / ... | `miner_id`, `balance_rtc` |

Plus validation artifacts:

- `data/_counts.json` — row counts per table (and mode/format/generated_at).
- `data/_manifest.sha256` — sha256 digest of every file written (`<sha256>  <file>`).

## Endpoints used (api mode)

- `GET /miners`
- `GET /epoch`
- `GET /rewards`
- `GET /attestation/status`
- `GET /wallet/balance?miner_id=...`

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

The suite uses `httpx.MockTransport` fixture pages (no live network), a fake
SQLite database with 3 rows per table, asserts CSV parses with the canonical
headers and that JSON matches the API shapes, verifies the date filter excludes
out-of-range rows, runs a 100k-row export as a subprocess that must exit 0, and
checks `_counts.json` / `_manifest.sha256` are written and correct.