"""Tests for rustchain_export.py (bounty #49).

pytest suite, no live network:
- httpx.MockTransport fixture pages for /miners, /epoch, /rewards,
  /attestation/status, /wallet/balance
- fake sqlite db with 3 rows per table
- assertions: files written, CSV parses (headers + rows), JSON matches API
  shapes, date filter excludes out-of-range rows, large-dataset run (100k
  synthetic rows, subprocess, exits 0), manifest/counts written.
"""

import csv
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import rustchain_export as exporter

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "rustchain_export.py"

FROM = "2025-12-01"
TO = "2026-02-01"
IN_RANGE_A = 1765680000  # 2025-12-13
IN_RANGE_B = 1767000000  # 2025-12-28
OUT_OF_RANGE = 1770000000  # 2026-02-02 (after TO)


def _miner(miner_id, ts, arch="x86_64", earnings=None):
    row = {
        "miner": miner_id,
        "architecture": arch,
        "last_attestation": ts,
        "device_arch": arch,
        "device_family": "PC",
        "hardware_type": "PC",
    }
    if earnings is not None:
        row["total_earnings"] = earnings
    return row


def _epoch(epoch, ts, pot_size=1.5, settlement_status="settled"):
    return {"epoch": epoch, "timestamp": ts, "pot_size": pot_size, "settlement_status": settlement_status}


def _reward(epoch, miner_id, reward_rtc):
    return {"epoch": epoch, "miner_id": miner_id, "reward_rtc": reward_rtc, "timestamp": IN_RANGE_A}


def _attestation(miner_id, ts, device_info="x86_64 | PC"):
    return {"miner_id": miner_id, "timestamp": ts, "device_info": device_info}


def _balance(miner_id, balance_rtc):
    return {"miner_id": miner_id, "balance_rtc": balance_rtc}


API_MINERS = [
    _miner("aliceRTC", IN_RANGE_A, "G4", 3.5),
    _miner("bobRTC", IN_RANGE_B, "x86_64", 0.5),
    _miner("oldRTC", OUT_OF_RANGE, "PowerPC"),
]
API_EPOCHS = [_epoch(62, IN_RANGE_A, 1.5, "settled"), _epoch(63, IN_RANGE_B, 2.0, "pending")]
API_REWARDS = [_reward(62, "aliceRTC", 1.25), _reward(62, "bobRTC", 0.5), _reward(63, "oldRTC", 0.1)]
API_ATTESTATIONS = [
    _attestation("aliceRTC", IN_RANGE_A),
    _attestation("bobRTC", IN_RANGE_B),
    _attestation("oldRTC", OUT_OF_RANGE),
]
API_BALANCES = {"aliceRTC": 3.5, "bobRTC": 0.5, "oldRTC": 0.0}


def _api_handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/miners":
        return httpx.Response(200, json=API_MINERS)
    if path == "/epoch":
        return httpx.Response(200, json=API_EPOCHS[0])
    if path == "/rewards":
        return httpx.Response(200, json=API_REWARDS)
    if path == "/attestation/status":
        return httpx.Response(200, json=API_ATTESTATIONS)
    if path.startswith("/wallet/balance"):
        miner_id = request.url.params.get("miner_id", "")
        return httpx.Response(200, json={"miner_id": miner_id, "balance_rtc": API_BALANCES.get(miner_id, 0.0)})
    return httpx.Response(404, json={"error": "not found"})


@pytest.fixture
def api_client():
    transport = httpx.MockTransport(_api_handler)
    return exporter.make_client("https://node.example", 10.0, False, transport=transport)


def _run(argv, client=None):
    return exporter.main(argv, client=client)


def _read_csv(out_dir, table):
    with (out_dir / f"{table}.csv").open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        return list(reader)


def _read_json(out_dir, table):
    return json.loads((out_dir / f"{table}.json").read_text(encoding="utf-8"))


def _read_counts(out_dir):
    return json.loads((out_dir / "_counts.json").read_text(encoding="utf-8"))


def _manifest_lines(out_dir):
    return (out_dir / "_manifest.sha256").read_text(encoding="utf-8").splitlines()


# ---------------------------------------------------------------------------
# API mode
# ---------------------------------------------------------------------------


def test_api_csv_writes_all_files_with_canonical_headers(tmp_path, api_client):
    out = tmp_path / "out"
    rc = _run(["--mode", "api", "--format", "csv", "--output", str(out)], client=api_client)

    assert rc == 0
    for table in exporter.TABLES:
        path = out / f"{table}.csv"
        assert path.is_file(), path
        rows = _read_csv(out, table)
        assert rows, table
        assert list(rows[0].keys()) == exporter.CANONICAL_HEADERS[table]

    assert (out / "_counts.json").is_file()
    assert (out / "_manifest.sha256").is_file()


def test_api_json_matches_api_shapes(tmp_path, api_client):
    out = tmp_path / "out"
    rc = _run(["--mode", "api", "--format", "json", "--output", str(out)], client=api_client)

    assert rc == 0
    for table in exporter.TABLES:
        data = _read_json(out, table)
        assert isinstance(data, list)
        assert data, table
        for row in data:
            assert isinstance(row, dict)
            assert set(row.keys()) == set(exporter.CANONICAL_HEADERS[table])

    balances = _read_json(out, "balances")
    assert len(balances) == 3
    assert balances[0]["miner_id"] == "aliceRTC"
    assert balances[0]["balance_rtc"] == 3.5


def test_api_jsonl_one_object_per_line(tmp_path, api_client):
    out = tmp_path / "out"
    rc = _run(["--mode", "api", "--format", "jsonl", "--output", str(out)], client=api_client)

    assert rc == 0
    lines = (out / "miners.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    for line in lines:
        row = json.loads(line)
        assert set(row.keys()) == set(exporter.CANONICAL_HEADERS["miners"])


def test_date_filter_excludes_out_of_range_rows(tmp_path, api_client):
    out = tmp_path / "out"
    rc = _run(
        ["--mode", "api", "--format", "csv", "--output", str(out), "--from", FROM, "--to", TO],
        client=api_client,
    )

    assert rc == 0
    miners = _read_csv(out, "miners")
    assert [row["miner_id"] for row in miners] == ["aliceRTC", "bobRTC"]
    attestations = _read_csv(out, "attestations")
    assert [row["miner_id"] for row in attestations] == ["aliceRTC", "bobRTC"]
    counts = _read_counts(out)
    assert counts["tables"]["miners"] == 2
    assert counts["tables"]["attestations"] == 2
    assert counts["tables"]["epochs"] == 1


# ---------------------------------------------------------------------------
# SQLite mode
# ---------------------------------------------------------------------------


def _make_db(path: Path, in_range_only: bool = False) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE miner_attest_recent (
            miner TEXT PRIMARY KEY,
            device_arch TEXT,
            device_family TEXT,
            hardware_type TEXT,
            ts_ok INTEGER,
            entropy_score REAL,
            warthog_bonus REAL
        );
        CREATE TABLE balances (
            miner_id TEXT PRIMARY KEY,
            amount_i64 INTEGER DEFAULT 0
        );
        CREATE TABLE epoch_state (
            epoch INTEGER PRIMARY KEY,
            settled INTEGER DEFAULT 0,
            settled_ts INTEGER
        );
        CREATE TABLE epoch_rewards (
            epoch INTEGER,
            miner_id TEXT,
            share_i64 INTEGER
        );
        """
    )
    rows = [
        ("aliceRTC", "G4", "PowerPC G4", "PowerPC G4", IN_RANGE_A, 0.5, 2.5),
        ("bobRTC", "x86", "x86_64", "PC", IN_RANGE_B, 0.1, 1.0),
        ("oldRTC", "PowerPC", "PowerPC", "PowerPC", OUT_OF_RANGE, 0.3, 0.8),
    ]
    if in_range_only:
        rows = rows[:2]
    conn.executemany("INSERT INTO miner_attest_recent VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    conn.executemany("INSERT INTO balances VALUES (?, ?)", [("aliceRTC", 1250000), ("bobRTC", 500000), ("carolRTC", 999999)])
    conn.executemany(
        "INSERT INTO epoch_state VALUES (?, ?, ?)",
        [(62, 1, IN_RANGE_A), (63, 0, IN_RANGE_B), (64, 1, OUT_OF_RANGE)],
    )
    conn.executemany(
        "INSERT INTO epoch_rewards VALUES (?, ?, ?)",
        [(62, "aliceRTC", 1250000), (62, "bobRTC", 500000), (63, "oldRTC", 999999)],
    )
    conn.commit()
    conn.close()


def test_db_mode_three_rows_per_table(tmp_path):
    db = tmp_path / "rustchain.sqlite"
    _make_db(db)
    out = tmp_path / "out"
    rc = exporter.main(["--mode", "db", "--db", str(db), "--format", "csv", "--output", str(out)])

    assert rc == 0
    for table in exporter.TABLES:
        rows = _read_csv(out, table)
        assert rows, table
        assert list(rows[0].keys()) == exporter.CANONICAL_HEADERS[table]

    counts = _read_counts(out)
    assert counts["tables"]["miners"] == 3
    assert counts["tables"]["attestations"] == 3
    assert counts["tables"]["epochs"] == 3
    assert counts["tables"]["rewards"] == 3
    assert counts["tables"]["balances"] == 3

    balances = {row["miner_id"]: row["balance_rtc"] for row in _read_csv(out, "balances")}
    assert balances == {"aliceRTC": "1.25", "bobRTC": "0.5", "carolRTC": "0.999999"}


def test_db_date_filter_excludes_out_of_range(tmp_path):
    db = tmp_path / "rustchain.sqlite"
    _make_db(db)
    out = tmp_path / "out"
    rc = exporter.main(
        ["--mode", "db", "--db", str(db), "--format", "csv", "--output", str(out), "--from", FROM, "--to", TO]
    )

    assert rc == 0
    counts = _read_counts(out)
    assert counts["tables"]["miners"] == 2
    assert counts["tables"]["attestations"] == 2
    assert counts["tables"]["epochs"] == 2
    assert counts["tables"]["rewards"] == 3
    assert counts["tables"]["balances"] == 3


def test_db_mode_json_and_jsonl(tmp_path):
    db = tmp_path / "rustchain.sqlite"
    _make_db(db)
    out_json = tmp_path / "out_json"
    rc = exporter.main(["--mode", "db", "--db", str(db), "--format", "json", "--output", str(out_json)])
    assert rc == 0
    epochs = _read_json(out_json, "epochs")
    assert isinstance(epochs, list) and len(epochs) == 3
    assert all(set(row.keys()) == set(exporter.CANONICAL_HEADERS["epochs"]) for row in epochs)

    out_jsonl = tmp_path / "out_jsonl"
    rc = exporter.main(["--mode", "db", "--db", str(db), "--format", "jsonl", "--output", str(out_jsonl)])
    assert rc == 0
    lines = (out_jsonl / "rewards.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    assert set(json.loads(lines[0]).keys()) == set(exporter.CANONICAL_HEADERS["rewards"])


# ---------------------------------------------------------------------------
# Parquet
# ---------------------------------------------------------------------------


def test_parquet_flag_writes_parquet_files(tmp_path, api_client):
    pytest.importorskip("pyarrow")
    out = tmp_path / "out"
    rc = _run(["--mode", "api", "--format", "csv", "--output", str(out), "--parquet"], client=api_client)

    assert rc == 0
    for table in exporter.TABLES:
        assert (out / f"{table}.parquet").is_file(), table
        assert (out / f"{table}.csv").is_file(), table


def test_parquet_flag_graceful_without_pyarrow(tmp_path, api_client, monkeypatch):
    monkeypatch.setattr(exporter, "pa", None)
    monkeypatch.setattr(exporter, "pq", None)
    out = tmp_path / "out"
    rc = _run(["--mode", "api", "--format", "csv", "--output", str(out), "--parquet"], client=api_client)

    assert rc == 0
    for table in exporter.TABLES:
        assert not (out / f"{table}.parquet").exists()


# ---------------------------------------------------------------------------
# Validation artifacts: _counts.json + _manifest.sha256
# ---------------------------------------------------------------------------


def test_counts_and_manifest_written_and_correct(tmp_path, api_client):
    out = tmp_path / "out"
    rc = _run(["--mode", "api", "--format", "csv", "--output", str(out)], client=api_client)

    assert rc == 0
    counts = _read_counts(out)
    assert counts["mode"] == "api"
    assert counts["format"] == "csv"
    assert set(counts["tables"].keys()) == set(exporter.TABLES)
    for table in exporter.TABLES:
        assert counts["tables"][table] == len(_read_csv(out, table))

    manifest_lines = _manifest_lines(out)
    names = set()
    for line in manifest_lines:
        assert line.count("  ") >= 1, line
        digest, name = line.split("  ", 1)
        names.add(name)
        target = out / name
        assert target.is_file(), target
        assert hashlib.sha256(target.read_bytes()).hexdigest() == digest
    for table in exporter.TABLES:
        assert f"{table}.csv" in names
    assert "_counts.json" in names


# ---------------------------------------------------------------------------
# Default output dir + node URL resolution
# ---------------------------------------------------------------------------


def test_default_output_dir_is_data(tmp_path, monkeypatch):
    db = tmp_path / "rustchain.sqlite"
    _make_db(db)
    monkeypatch.chdir(tmp_path)
    rc = exporter.main(["--mode", "db", "--db", str(db), "--format", "json"])

    assert rc == 0
    assert (tmp_path / "data" / "miners.json").is_file()
    assert (tmp_path / "data" / "_counts.json").is_file()
    assert (tmp_path / "data" / "_manifest.sha256").is_file()


def test_resolve_node_url_env_default(monkeypatch):
    monkeypatch.delenv("RUSTCHAIN_NODE_URL", raising=False)
    assert exporter.resolve_node_url(None) == "https://50.28.86.131"
    monkeypatch.setenv("RUSTCHAIN_NODE_URL", "https://env.example")
    assert exporter.resolve_node_url(None) == "https://env.example"
    assert exporter.resolve_node_url("https://cli.example") == "https://cli.example"


# ---------------------------------------------------------------------------
# Large dataset: 100k synthetic rows, subprocess, exits 0
# ---------------------------------------------------------------------------


def _make_large_db(path: Path, rows: int = 100000) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE miner_attest_recent (
            miner TEXT, device_arch TEXT, device_family TEXT, hardware_type TEXT,
            ts_ok INTEGER, entropy_score REAL, warthog_bonus REAL
        );
        CREATE TABLE balances (miner_id TEXT, amount_i64 INTEGER);
        CREATE TABLE epoch_state (epoch INTEGER, settled INTEGER, settled_ts INTEGER);
        CREATE TABLE epoch_rewards (epoch INTEGER, miner_id TEXT, share_i64 INTEGER);
        """
    )
    conn.executemany(
        "INSERT INTO miner_attest_recent VALUES (?, ?, ?, ?, ?, ?, ?)",
        [(f"miner{i % 50}", "x86_64", "PC", "PC", IN_RANGE_A + i, 0.1, 1.0) for i in range(rows)],
    )
    conn.executemany(
        "INSERT INTO balances VALUES (?, ?)",
        [(f"miner{i}", 1000) for i in range(rows)],
    )
    conn.executemany(
        "INSERT INTO epoch_state VALUES (?, ?, ?)",
        [(i, 1, IN_RANGE_A + i) for i in range(rows)],
    )
    conn.executemany(
        "INSERT INTO epoch_rewards VALUES (?, ?, ?)",
        [(i, f"miner{i}", 1000) for i in range(rows)],
    )
    conn.commit()
    conn.close()


def test_large_dataset_100k_subprocess_exits_zero(tmp_path):
    db = tmp_path / "large.sqlite"
    _make_large_db(db)
    out = tmp_path / "out"

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--mode", "db", "--db", str(db), "--output", str(out), "--format", "csv"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stderr

    counts = json.loads((out / "_counts.json").read_text(encoding="utf-8"))
    assert counts["tables"]["miners"] == 100000
    assert counts["tables"]["attestations"] == 100000
    assert counts["tables"]["balances"] == 100000
    assert (out / "_manifest.sha256").is_file()


def test_cli_help_exits_zero():
    result = subprocess.run([sys.executable, str(SCRIPT), "--help"], cwd=str(REPO_ROOT), capture_output=True, text=True)
    assert result.returncode == 0
    assert "--parquet" in result.stdout


# ---------------------------------------------------------------------------
# Unit guards kept from the original suite
# ---------------------------------------------------------------------------


def test_balance_normalization():
    assert exporter.balance_amount_rtc({"amount_i64": 1}) == 0.000001
    assert exporter.balance_amount_rtc({"amount_i64": 500_000}) == 0.5
    assert exporter.balance_amount_rtc({"balance_urtc": 999_999}) == 0.999999
    assert exporter.balance_amount_rtc({"balance_rtc": 0.5}) == 0.5
    assert exporter.balance_amount_rtc({}) == 0.0


def test_csv_sanitize_neutralizes_formula_injection(tmp_path):
    path = tmp_path / "malicious.csv"
    rows = [
        {"miner_id": "=cmd|'/c calc'!A0", "architecture": "x86"},
        {"miner_id": "safeRTC", "architecture": "G4"},
    ]
    exporter.write_csv(path, rows, exporter.CANONICAL_HEADERS["miners"])
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        result = list(reader)
    assert result[0]["miner_id"] == "'=cmd|'/c calc'!A0"
    assert result[1]["miner_id"] == "safeRTC"
    assert list(result[0].keys()) == exporter.CANONICAL_HEADERS["miners"]


def test_in_range_filter_edges():
    assert exporter.in_range(None, 100, 200) is True
    assert exporter.in_range("", 100, 200) is True
    assert exporter.in_range(150, 100, 200) is True
    assert exporter.in_range(50, 100, 200) is False
    assert exporter.in_range(250, 100, 200) is False
    assert exporter.in_range(100, 100, None) is True


def test_parse_date_variants():
    assert exporter.parse_date(None) is None
    assert exporter.parse_date("2025-12-01") == 1764547200
    assert exporter.parse_date(str(1764547200)) == 1764547200
    assert exporter.parse_date("2025-12-01T00:00:00Z") == 1764547200