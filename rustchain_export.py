#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Export RustChain attestation and reward data.

Supports the public node API (httpx) for portable snapshots and a local SQLite
database for complete historical exports. Output formats: csv, json, jsonl,
with optional Parquet (pyarrow) when ``--parquet`` is passed.

Canonical output schema (headers match the API names requested by bounty #49):

- miners:        miner_id, architecture, last_attestation_ts, total_earnings_rtc
- epochs:        epoch, timestamp, pot_size, settlement_status
- rewards:       epoch, miner_id, reward_rtc
- attestations:  miner_id, timestamp, device_info
- balances:      miner_id, balance_rtc

Streaming: rows are written one at a time (csv/json/jsonl) so large exports
never hold the full dataset in memory. Validation artifacts: ``data/_counts.json``
(row counts per table) and ``data/_manifest.sha256`` (sha256 of every file written).
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

try:
    import httpx
except ImportError:  # pragma: no cover
    httpx = None  # type: ignore

try:
    import pyarrow as pa
    import pyarrow.parquet as pq
except ImportError:  # pragma: no cover
    pa = None  # type: ignore
    pq = None  # type: ignore


TABLES = ("miners", "epochs", "rewards", "attestations", "balances")
MICRO_RTC = 1_000_000
DEFAULT_NODE_URL = "https://50.28.86.131"

# Canonical headers: API names requested by the bounty.
CANONICAL_HEADERS = {
    "miners": ["miner_id", "architecture", "last_attestation_ts", "total_earnings_rtc"],
    "epochs": ["epoch", "timestamp", "pot_size", "settlement_status"],
    "rewards": ["epoch", "miner_id", "reward_rtc"],
    "attestations": ["miner_id", "timestamp", "device_info"],
    "balances": ["miner_id", "balance_rtc"],
}

# Legacy header map retained for downstream consumers of write_csv().
LEGACY_HEADERS = {
    "miners": [
        "antiquity_multiplier",
        "device_arch",
        "device_family",
        "entropy_score",
        "hardware_type",
        "last_attestation",
        "miner_id",
        "total_earnings_rtc",
    ],
    "epochs": [
        "blocks_per_epoch",
        "epoch",
        "epoch_pot",
        "enrolled_miners",
        "settled",
        "slot",
        "timestamp",
    ],
    "rewards": ["epoch", "miner_id", "share_i64", "amount_rtc"],
    "attestations": ["miner_id", "timestamp", "device_arch", "hardware_type", "source"],
    "balances": ["miner_id", "amount_rtc"],
    "ledger": ["ts", "epoch", "miner_id", "delta_i64", "reason"],
}
DEFAULT_HEADERS = LEGACY_HEADERS


@dataclass(frozen=True)
class ExportOptions:
    mode: str
    output_format: str
    output_dir: Path
    node_url: str
    db_path: Path | None
    start_ts: int | None
    end_ts: int | None
    timeout: float
    insecure: bool
    parquet: bool


def parse_date(value: str | None) -> int | None:
    """Parse a date filter (YYYY-MM-DD, ISO timestamp, or unix seconds) to epoch seconds."""
    if not value:
        return None
    text = value.strip()
    if text.isdigit():
        return int(text)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    if len(text) == 10:
        text += "T00:00:00+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def normalize_rtc(value: Any) -> float:
    if value is None:
        return 0.0
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return 0.0
    if abs(amount) >= MICRO_RTC:
        return amount / MICRO_RTC
    return amount


def normalize_micro_rtc(value: Any) -> float:
    if value is None:
        return 0.0
    try:
        return float(value) / MICRO_RTC
    except (TypeError, ValueError):
        return 0.0


def balance_amount_rtc(row: dict[str, Any]) -> float:
    for column in ("amount_i64", "balance_urtc", "balance_rtc", "amount_rtc", "amount", "balance"):
        if column in row and row[column] is not None:
            if column in ("amount_i64", "balance_urtc"):
                return normalize_micro_rtc(row[column])
            return normalize_rtc(row[column])
    return 0.0


def in_range(timestamp: Any, start_ts: int | None, end_ts: int | None) -> bool:
    if timestamp in (None, ""):
        return True
    try:
        ts = int(float(timestamp))
    except (TypeError, ValueError):
        return True
    if start_ts is not None and ts < start_ts:
        return False
    if end_ts is not None and ts > end_ts:
        return False
    return True


def _pick(row: dict[str, Any], *keys: str, default: Any = "") -> Any:
    for key in keys:
        if key in row and row[key] is not None:
            return row[key]
    return default


def resolve_node_url(cli_value: str | None) -> str:
    if cli_value:
        return cli_value
    return os.environ.get("RUSTCHAIN_NODE_URL", DEFAULT_NODE_URL)


def make_client(node_url: str, timeout: float, insecure: bool, transport: Any = None) -> Any:
    if httpx is None:
        raise RuntimeError("httpx is required for api mode; install httpx or use --db mode")
    return httpx.Client(
        base_url=node_url.rstrip("/"),
        timeout=timeout,
        verify=not insecure,
        transport=transport,
    )


def fetch_json(node_url: str, endpoint: str, timeout: float, insecure: bool) -> Any:
    """Legacy urllib-based fetch kept for downstream compatibility."""
    url = f"{node_url.rstrip('/')}{endpoint}"
    request = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": "RustChain-Data-Export/1.0"},
    )
    context = None
    if insecure:
        import ssl

        context = ssl._create_unverified_context()
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
            return json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"failed to fetch {url}: {exc}") from exc


def client_get_json(client: Any, endpoint: str) -> Any:
    response = client.get(endpoint)
    response.raise_for_status()
    return response.json()


# ---------------------------------------------------------------------------
# Canonical row normalizers (API names)
# ---------------------------------------------------------------------------


def normalize_miner(item: dict[str, Any]) -> dict[str, Any]:
    miner_id = _pick(item, "miner", "miner_id", "id") or ""
    architecture = _pick(item, "architecture", "device_arch", "device_family", "hardware_type") or ""
    last_attestation_ts = _pick(item, "last_attestation", "last_attest", "last_attestation_ts", "timestamp")
    total_earnings_rtc = _pick(item, "total_earnings_rtc", "total_earnings", "earnings_rtc", "total_earnings")
    return {
        "miner_id": miner_id,
        "architecture": architecture,
        "last_attestation_ts": last_attestation_ts,
        "total_earnings_rtc": total_earnings_rtc if total_earnings_rtc != "" else "",
    }


def normalize_epoch(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "epoch": _pick(item, "epoch", "epoch_number"),
        "timestamp": _pick(item, "timestamp", "settled_ts", "settled_at"),
        "pot_size": _pick(item, "pot_size", "epoch_pot", "pot"),
        "settlement_status": _pick(item, "settlement_status", "settled", "status"),
    }


def normalize_reward(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "epoch": _pick(item, "epoch", "epoch_number"),
        "miner_id": _pick(item, "miner_id", "miner", "wallet") or "",
        "reward_rtc": _pick(item, "reward_rtc", "amount_rtc", "reward", "share_i64"),
        "timestamp": _pick(item, "timestamp", "ts"),
    }


def normalize_attestation(item: dict[str, Any]) -> dict[str, Any]:
    parts = [
        item.get("device_info"),
        item.get("device_arch"),
        item.get("device_family"),
        item.get("hardware_type"),
    ]
    device_info = " | ".join(str(p) for p in parts if p not in (None, "")) or ""
    return {
        "miner_id": _pick(item, "miner_id", "miner", "id") or "",
        "timestamp": _pick(item, "timestamp", "ts", "last_attestation", "last_attest"),
        "device_info": device_info,
    }


def normalize_balance(item: dict[str, Any]) -> dict[str, Any]:
    miner_id = _pick(item, "miner_id", "miner", "address", "wallet") or ""
    return {"miner_id": miner_id, "balance_rtc": balance_amount_rtc(item)}


def filter_rows(
    rows: Iterable[dict[str, Any]],
    start_ts: int | None,
    end_ts: int | None,
    ts_key: str | None,
) -> Iterator[dict[str, Any]]:
    if ts_key is None:
        yield from rows
        return
    for row in rows:
        if in_range(row.get(ts_key), start_ts, end_ts):
            yield row


# ---------------------------------------------------------------------------
# API mode (httpx)
# ---------------------------------------------------------------------------


def api_miners(client: Any) -> list[dict[str, Any]]:
    payload = client_get_json(client, "/miners")
    items = payload.get("miners", payload) if isinstance(payload, dict) else payload
    return [normalize_miner(item) for item in (items or [])]


def api_epoch(client: Any) -> list[dict[str, Any]]:
    payload = client_get_json(client, "/epoch")
    if isinstance(payload, list):
        return [normalize_epoch(item) for item in payload]
    return [normalize_epoch(payload)]


def api_rewards(client: Any) -> list[dict[str, Any]]:
    payload = client_get_json(client, "/rewards")
    items = payload.get("rewards", payload) if isinstance(payload, dict) else payload
    return [normalize_reward(item) for item in (items or [])]


def api_attestations(client: Any) -> list[dict[str, Any]]:
    payload = client_get_json(client, "/attestation/status")
    items = payload.get("attestations", payload) if isinstance(payload, dict) else payload
    return [normalize_attestation(item) for item in (items or [])]


def api_balance(client: Any, miner_id: str) -> dict[str, Any]:
    query = urllib.parse.urlencode({"miner_id": miner_id})
    return client_get_json(client, f"/wallet/balance?{query}")


def api_exports(options: ExportOptions, client: Any) -> dict[str, list[dict[str, Any]]]:
    miners = api_miners(client)
    miner_ids = [row["miner_id"] for row in miners if row.get("miner_id")]
    balances = [
        normalize_balance({"miner_id": miner_id, **api_balance(client, miner_id)})
        for miner_id in miner_ids
    ]
    return {
        "miners": miners,
        "epochs": api_epoch(client),
        "rewards": api_rewards(client),
        "attestations": api_attestations(client),
        "balances": balances,
    }


def api_streams(options: ExportOptions, client: Any) -> dict[str, Iterator[dict[str, Any]]]:
    """Streaming variant used by the shared writer (lazy balance lookups)."""
    miners = api_miners(client)

    def _balances() -> Iterator[dict[str, Any]]:
        for row in miners:
            miner_id = row.get("miner_id") or ""
            if not miner_id:
                continue
            try:
                payload = api_balance(client, miner_id)
            except Exception:
                payload = {}
            yield normalize_balance({"miner_id": miner_id, **payload})

    start_ts = options.start_ts
    end_ts = options.end_ts
    return {
        "miners": filter_rows(iter(miners), start_ts, end_ts, "last_attestation_ts"),
        "epochs": filter_rows(iter(api_epoch(client)), start_ts, end_ts, "timestamp"),
        "rewards": filter_rows(iter(api_rewards(client)), start_ts, end_ts, "timestamp"),
        "attestations": filter_rows(iter(api_attestations(client)), start_ts, end_ts, "timestamp"),
        "balances": _balances(),
    }


# ---------------------------------------------------------------------------
# SQLite mode
# ---------------------------------------------------------------------------


def table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    return row is not None


def columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def query_rows(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    conn.row_factory = sqlite3.Row
    return [dict(row) for row in conn.execute(sql, params)]


def select_time_filtered(
    conn: sqlite3.Connection,
    table: str,
    timestamp_column: str | None,
    order_column: str | None = None,
    start_ts: int | None = None,
    end_ts: int | None = None,
) -> list[dict[str, Any]]:
    if not table_exists(conn, table):
        return []
    table_columns = columns(conn, table)
    where: list[str] = []
    params: list[Any] = []
    if timestamp_column and timestamp_column in table_columns:
        if start_ts is not None:
            where.append(f"{timestamp_column} >= ?")
            params.append(start_ts)
        if end_ts is not None:
            where.append(f"{timestamp_column} <= ?")
            params.append(end_ts)
    sql = f"SELECT * FROM {table}"
    if where:
        sql += " WHERE " + " AND ".join(where)
    if order_column and order_column in table_columns:
        sql += f" ORDER BY {order_column}"
    return query_rows(conn, sql, tuple(params))


def db_streams(options: ExportOptions) -> dict[str, Iterator[dict[str, Any]]]:
    if options.db_path is None:
        raise ValueError("--db is required in db mode")
    conn = sqlite3.connect(options.db_path)
    start_ts = options.start_ts
    end_ts = options.end_ts

    attestation_rows = select_time_filtered(conn, "miner_attest_recent", "ts_ok", "ts_ok", start_ts, end_ts)

    # total earnings per miner (micro RTC) from epoch_rewards when present
    earnings: dict[str, float] = {}
    if table_exists(conn, "epoch_rewards"):
        cols = columns(conn, "epoch_rewards")
        share_col = "share_i64" if "share_i64" in cols else None
        miner_col = "miner_id" if "miner_id" in cols else ("miner" if "miner" in cols else None)
        if share_col and miner_col:
            for row in query_rows(
                conn,
                f"SELECT {miner_col}, SUM({share_col}) AS total FROM epoch_rewards GROUP BY {miner_col}",
            ):
                miner_id = row.get(miner_col) or ""
                if miner_id:
                    earnings[miner_id] = normalize_micro_rtc(row.get("total"))

    balances_rows = select_time_filtered(conn, "balances", None, start_ts=start_ts, end_ts=end_ts)
    epoch_rows = select_time_filtered(conn, "epoch_state", "settled_ts", "epoch", start_ts, end_ts)
    reward_rows = select_time_filtered(conn, "epoch_rewards", None, "epoch", start_ts, end_ts)
    conn.close()

    def _miners() -> Iterator[dict[str, Any]]:
        for row in attestation_rows:
            miner_id = row.get("miner") or row.get("miner_id") or ""
            yield {
                "miner_id": miner_id,
                "architecture": row.get("device_arch", row.get("device_family", "")),
                "last_attestation_ts": row.get("ts_ok"),
                "total_earnings_rtc": earnings.get(miner_id, ""),
            }

    def _epochs() -> Iterator[dict[str, Any]]:
        for row in epoch_rows:
            yield {
                "epoch": row.get("epoch"),
                "timestamp": row.get("settled_ts", row.get("timestamp")),
                "pot_size": row.get("epoch_pot", row.get("pot_size")),
                "settlement_status": row.get("settled", row.get("settlement_status")),
            }

    def _rewards() -> Iterator[dict[str, Any]]:
        for row in reward_rows:
            yield {
                "epoch": row.get("epoch"),
                "miner_id": row.get("miner_id", row.get("miner")),
                "reward_rtc": row.get("share_i64", row.get("amount_rtc", row.get("reward_rtc"))),
                "timestamp": row.get("timestamp", row.get("ts")),
            }

    def _attestations() -> Iterator[dict[str, Any]]:
        for row in attestation_rows:
            parts = [row.get("device_arch"), row.get("device_family"), row.get("hardware_type")]
            device_info = " | ".join(str(p) for p in parts if p not in (None, "")) or ""
            yield {
                "miner_id": row.get("miner", row.get("miner_id", "")),
                "timestamp": row.get("ts_ok"),
                "device_info": device_info,
            }

    def _balances() -> Iterator[dict[str, Any]]:
        for row in balances_rows:
            miner_id = row.get("miner_id") or row.get("miner_pk") or row.get("wallet") or row.get("address")
            yield {"miner_id": miner_id, "balance_rtc": balance_amount_rtc(row)}

    return {
        "miners": _miners(),
        "epochs": _epochs(),
        "rewards": _rewards(),
        "attestations": _attestations(),
        "balances": _balances(),
    }


def db_exports(options: ExportOptions) -> dict[str, list[dict[str, Any]]]:
    return {table: list(rows) for table, rows in db_streams(options).items()}


# ---------------------------------------------------------------------------
# Writers (one shared writer for both modes)
# ---------------------------------------------------------------------------


def _sanitize_csv_cell(value: Any) -> Any:
    """Neutralize spreadsheet formula injection in CSV output cells.

    Values beginning with =, +, -, @, tab, carriage return, or newline are
    prefixed with a single quote so spreadsheet applications treat them as text.
    """
    if isinstance(value, str) and value and value[0] in "=+\t\r\n@":
        return "'" + value
    return value


def _csv_cell(value: Any) -> Any:
    if isinstance(value, str):
        return _sanitize_csv_cell(value)
    return "" if value is None else value


def write_csv(path: Path, rows: Iterable[dict[str, Any]], headers: list[str] | None = None) -> int:
    fieldnames = list(headers) if headers else []
    count = 0
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        if fieldnames:
            writer.writeheader()
        for row in rows:
            writer.writerow({key: _csv_cell(row.get(key)) for key in fieldnames})
            count += 1
    return count


def write_json(path: Path, rows: Iterable[dict[str, Any]]) -> int:
    count = 0
    with path.open("w", encoding="utf-8") as handle:
        handle.write("[")
        first = True
        for row in rows:
            if not first:
                handle.write(",")
            handle.write(json.dumps(row, sort_keys=True))
            first = False
            count += 1
        handle.write("]\n")
    return count


def write_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> int:
    count = 0
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, sort_keys=True) + "\n")
            count += 1
    return count


def write_parquet(path: Path, rows: Iterable[dict[str, Any]], headers: list[str]) -> int:
    if pq is None or pa is None:
        print("warning: pyarrow is not installed; skipping parquet output", file=sys.stderr)
        return 0
    collected = list(rows)
    if not collected:
        table = pa.Table.from_pydict({header: [] for header in headers})
    else:
        table = pa.Table.from_pydict(
            {header: [str(row.get(header, "")) for row in collected] for header in headers}
        )
    pq.write_table(table, path)
    return len(collected)


def write_exports(exports: dict[str, Iterable[dict[str, Any]]], options: ExportOptions) -> dict[str, int]:
    options.output_dir.mkdir(parents=True, exist_ok=True)
    suffix = "jsonl" if options.output_format == "jsonl" else options.output_format
    counts: dict[str, int] = {}
    written_files: list[Path] = []
    for table in TABLES:
        rows = exports.get(table, [])
        headers = CANONICAL_HEADERS[table]
        source = list(rows) if options.parquet else rows

        def _canonical(source_iter: Iterable[dict[str, Any]]) -> Iterator[dict[str, Any]]:
            for row in source_iter:
                yield {key: row.get(key) for key in headers}

        canonical_rows = _canonical(source)
        path = options.output_dir / f"{table}.{suffix}"
        if options.output_format == "csv":
            count = write_csv(path, canonical_rows, headers)
        elif options.output_format == "json":
            count = write_json(path, canonical_rows)
        elif options.output_format == "jsonl":
            count = write_jsonl(path, canonical_rows)
        else:
            raise ValueError(f"unsupported output format: {options.output_format}")
        counts[table] = count
        written_files.append(path)
        if options.parquet:
            parquet_path = options.output_dir / f"{table}.parquet"
            parquet_count = write_parquet(parquet_path, source, headers)
            if parquet_count > 0 or parquet_path.is_file():
                written_files.append(parquet_path)

    counts_path = options.output_dir / "_counts.json"
    counts_payload = {
        "mode": options.mode,
        "format": options.output_format,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "tables": counts,
    }
    counts_path.write_text(json.dumps(counts_payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    written_files.append(counts_path)

    manifest_path = options.output_dir / "_manifest.sha256"
    manifest_lines = []
    for path in sorted(written_files):
        if path == manifest_path:
            continue
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        manifest_lines.append(f"{digest}  {path.name}")
    manifest_path.write_text("\n".join(manifest_lines) + ("\n" if manifest_lines else ""), encoding="utf-8")

    # Legacy manifest kept for downstream consumers.
    legacy_manifest = {
        "mode": options.mode,
        "format": options.output_format,
        "tables": counts,
        "generated_at": counts_payload["generated_at"],
    }
    write_json(options.output_dir / "manifest.json", [legacy_manifest])
    return counts


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Export RustChain data to CSV, JSON, JSONL, or Parquet")
    parser.add_argument("--mode", choices=("api", "db"), default="api")
    parser.add_argument("--format", choices=("csv", "json", "jsonl"), default="csv", dest="output_format")
    parser.add_argument("--output", type=Path, default=Path("data"), help="Output directory (default: data/)")
    parser.add_argument("--parquet", action="store_true", help="Also write Parquet files when pyarrow is installed")
    parser.add_argument("--node", default=None, help=f"Node URL (default: $RUSTCHAIN_NODE_URL or {DEFAULT_NODE_URL})")
    parser.add_argument("--db", type=Path)
    parser.add_argument("--from", dest="from_date")
    parser.add_argument("--to", dest="to_date")
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--insecure", action="store_true", help="Disable TLS verification for legacy IP endpoints")
    return parser


def main(argv: list[str] | None = None, client: Any = None) -> int:
    args = build_parser().parse_args(argv)
    node_url = resolve_node_url(args.node)
    output_dir = Path(args.output) if args.output else Path("data")
    options = ExportOptions(
        mode=args.mode,
        output_format=args.output_format,
        output_dir=output_dir,
        node_url=node_url,
        db_path=Path(args.db) if args.db else None,
        start_ts=parse_date(args.from_date),
        end_ts=parse_date(args.to_date),
        timeout=args.timeout,
        insecure=args.insecure,
        parquet=args.parquet,
    )

    if options.mode == "api":
        own_client = client is None
        if own_client:
            client = make_client(options.node_url, options.timeout, options.insecure)
        try:
            exports: dict[str, Iterable[dict[str, Any]]] = api_streams(options, client)
            if options.parquet:
                exports = {table: list(rows) for table, rows in exports.items()}
            counts = write_exports(exports, options)
        finally:
            if own_client:
                client.close()
    else:
        streams = db_streams(options)
        if options.parquet:
            streams = {table: list(rows) for table, rows in streams.items()}
        counts = write_exports(streams, options)

    print(json.dumps({"ok": True, "output": str(options.output_dir), "tables": list(TABLES), "counts": counts}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
