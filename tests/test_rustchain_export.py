"""Tests for rustchain_export.py (bounty #49).

pytest suite, no live network:
- httpx.MockTransport pages shaped like the node's real routes:
  /api/miners, /epoch, /rewards/epoch/<n>, /wallet/balance
- fake sqlite db with 3 rows per table
- assertions: files written, CSV parses (headers + rows), JSON matches API
  shapes, date filter excludes out-of-range rows, large-dataset run (100k
  synthetic rows, subprocess, exits 0), manifest/counts written.
"""

import csv
import hashlib
import json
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


def _miner(miner_id, ts, arch="x86_64"):
    """One row shaped like the node's GET /api/miners response."""
    return {
        "miner": miner_id,
        "device_arch": arch,
        "device_family": "PC",
        "hardware_type": "PC",
        "antiquity_multiplier": 1.0,
        "entropy_score": 0.1,
        "first_attest": ts - 1000,
        "last_attest": ts,
    }


API_MINERS = [
    _miner("aliceRTC", IN_RANGE_A, "G4"),
    _miner("bobRTC", IN_RANGE_B, "x86_64"),
    _miner("oldRTC", OUT_OF_RANGE, "PowerPC"),
]
# GET /epoch reports the epoch in progress.
API_EPOCH = {
    "blocks_per_epoch": 144,
    "enrolled_miners": 3,
    "epoch": 63,
    "epoch_pot": 1.5,
    "slot": 9100,
    "total_supply_rtc": 8388608,
}
# GET /rewards/epoch/62 (the last settled epoch): raw micro-RTC + RTC.
API_REWARDS_62 = [
    {"miner_id": "aliceRTC", "share_i64": 1250000, "share_rtc": 1.25},
    {"miner_id": "bobRTC", "share_i64": 250000, "share_rtc": 0.25},
]
API_BALANCES_I64 = {"aliceRTC": 3500000, "bobRTC": 500000, "oldRTC": 0}
REAL_API_PATHS = {"/api/miners", "/epoch", "/rewards/epoch/62", "/wallet/balance"}


def _make_api_handler(calls=None, rewards_status=200):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if calls is not None:
            calls.append(path)
        if path == "/api/miners":
            return httpx.Response(200, json={"miners": API_MINERS})
        if path == "/epoch":
            return httpx.Response(200, json=API_EPOCH)
        if path == "/rewards/epoch/62":
            if rewards_status != 200:
                return httpx.Response(rewards_status, text="<html>Forbidden</html>")
            return httpx.Response(
                200, json={"epoch": 62, "limit": 1000, "offset": 0, "rewards": API_REWARDS_62}
            )
        if path == "/wallet/balance":
            miner_id = request.url.params.get("miner_id", "")
            amount = API_BALANCES_I64.get(miner_id, 0)
            return httpx.Response(
                200, json={"miner_id": miner_id, "amount_i64": amount, "amount_rtc": amount / 1_000_000}
            )
        # Anything else is not a route on the node.
        return httpx.Response(404, text="<html>404 Not Found</html>")

    return handler


def _client(handler):
    return exporter.make_client("https://node.example", 10.0, False, transport=httpx.MockTransport(handler))


@pytest.fixture
def api_client():
    return _client(_make_api_handler())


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


def test_db_rewards_export_raw_and_converted_amounts(tmp_path):
    """share_i64 stays raw; amount_rtc is the converted value (1500000 -> 1.5)."""
    db = tmp_path / "rewards.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE epoch_rewards (epoch INTEGER, miner_id TEXT, share_i64 INTEGER)")
    conn.execute("INSERT INTO epoch_rewards VALUES (5, 'm1', 1500000)")
    conn.commit()
    conn.close()
    out = tmp_path / "out"

    rc = exporter.main(["--mode", "db", "--db", str(db), "--format", "csv", "--output", str(out)])

    assert rc == 0
    rows = _read_csv(out, "rewards")
    assert list(rows[0].keys()) == ["epoch", "miner_id", "share_i64", "amount_rtc"]
    assert rows == [{"epoch": "5", "miner_id": "m1", "share_i64": "1500000", "amount_rtc": "1.5"}]
    assert float(rows[0]["amount_rtc"]) == 1.5
    # No column may carry raw micro units under an RTC name.
    assert "reward_rtc" not in rows[0]

    out_json = tmp_path / "out_json"
    assert exporter.main(["--mode", "db", "--db", str(db), "--format", "json", "--output", str(out_json)]) == 0
    assert _read_json(out_json, "rewards") == [
        {"epoch": 5, "miner_id": "m1", "share_i64": 1500000, "amount_rtc": 1.5}
    ]


def test_db_miner_earnings_match_reward_amounts(tmp_path):
    db = tmp_path / "rustchain.sqlite"
    _make_db(db)
    out = tmp_path / "out"
    assert exporter.main(["--mode", "db", "--db", str(db), "--format", "csv", "--output", str(out)]) == 0
    earnings = {row["miner_id"]: row["total_earnings_rtc"] for row in _read_csv(out, "miners")}
    rewards = {row["miner_id"]: row["amount_rtc"] for row in _read_csv(out, "rewards")}
    assert earnings == rewards == {"aliceRTC": "1.25", "bobRTC": "0.5", "oldRTC": "0.999999"}


def test_db_streams_are_lazy_iterators(tmp_path):
    """Each table is a generator reading from its own cursor, not a prebuilt list."""
    db = tmp_path / "rustchain.sqlite"
    _make_db(db)
    options = exporter.ExportOptions(
        mode="db", output_format="csv", output_dir=tmp_path, node_url="", db_path=db,
        start_ts=None, end_ts=None, timeout=1.0, insecure=False, parquet=False,
    )
    streams = exporter.db_streams(options)
    rewards = streams["rewards"]
    assert iter(rewards) is rewards and not isinstance(rewards, list)
    first = next(rewards)
    assert first["miner_id"] == "aliceRTC"
    assert [row["miner_id"] for row in rewards] == ["bobRTC", "oldRTC"]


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
    assert exporter.resolve_node_url(None) == "https://rustchain.org"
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

# ---------------------------------------------------------------------------
# API mode talks only to routes the node really serves
# ---------------------------------------------------------------------------


def test_api_mode_requests_only_real_node_routes(tmp_path):
    calls = []
    out = tmp_path / "out"
    rc = _run(["--mode", "api", "--format", "csv", "--output", str(out)], client=_client(_make_api_handler(calls)))

    assert rc == 0
    assert set(calls) == REAL_API_PATHS
    for gone in ("/miners", "/rewards", "/attestation/status"):
        assert gone not in calls


def test_api_mode_maps_real_response_shapes(tmp_path, api_client):
    out = tmp_path / "out"
    assert _run(["--mode", "api", "--format", "json", "--output", str(out)], client=api_client) == 0

    miners = _read_json(out, "miners")
    assert miners[0] == {
        "miner_id": "aliceRTC",
        "architecture": "G4",
        "last_attestation_ts": IN_RANGE_A,
        "total_earnings_rtc": "",  # the API reports balances, not earnings
    }
    assert _read_json(out, "epochs") == [
        {"epoch": 63, "timestamp": "", "pot_size": 1.5, "settlement_status": ""}
    ]
    assert _read_json(out, "rewards") == [
        {"epoch": 62, "miner_id": "aliceRTC", "share_i64": 1250000, "amount_rtc": 1.25},
        {"epoch": 62, "miner_id": "bobRTC", "share_i64": 250000, "amount_rtc": 0.25},
    ]
    assert _read_json(out, "attestations")[0] == {
        "miner_id": "aliceRTC",
        "timestamp": IN_RANGE_A,
        "device_info": "G4 | PC | PC",
    }
    assert _read_json(out, "balances")[0] == {"miner_id": "aliceRTC", "balance_rtc": 3.5}


@pytest.mark.parametrize("status", [403, 404])
def test_api_mode_leaves_rewards_out_when_route_is_refused(tmp_path, capsys, status):
    out = tmp_path / "out"
    client = _client(_make_api_handler(rewards_status=status))

    rc = _run(["--mode", "api", "--format", "csv", "--output", str(out)], client=client)

    assert rc == 0
    assert not (out / "rewards.csv").exists()
    for table in ("miners", "epochs", "attestations", "balances"):
        assert (out / f"{table}.csv").is_file()
    counts = _read_counts(out)
    assert "rewards" not in counts["tables"]
    assert f"HTTP {status}" in counts["skipped"]["rewards"]
    captured = capsys.readouterr()
    assert "table 'rewards' left out" in captured.err
    assert json.loads(captured.out)["skipped"]["rewards"]


def test_api_mode_fails_cleanly_when_miners_route_is_missing(tmp_path, capsys):
    def handler(request):
        return httpx.Response(404, text="<html>404 Not Found</html>")

    rc = _run(["--mode", "api", "--format", "csv", "--output", str(tmp_path / "out")], client=_client(handler))

    assert rc == 1
    assert "HTTP 404" in capsys.readouterr().err


def test_api_export_uses_public_endpoints_with_stdlib_only(tmp_path, monkeypatch):
    """Restored from main: API mode works through fetch_json with no httpx."""
    calls = []

    def fake_fetch(node_url, endpoint, timeout, insecure):
        calls.append(endpoint)
        if endpoint == "/api/miners":
            return [
                {
                    "miner": "aliceRTC",
                    "device_family": "PowerPC",
                    "device_arch": "G4",
                    "hardware_type": "PowerPC G4",
                    "antiquity_multiplier": 2.5,
                    "entropy_score": 0.5,
                    "last_attest": 1770112912,
                }
            ]
        if endpoint.startswith("/wallet/balance"):
            return {"amount_rtc": 3.5}
        if endpoint == "/epoch":
            return {"epoch": 62, "slot": 9010, "epoch_pot": 1.5, "enrolled_miners": 1, "blocks_per_epoch": 144}
        if endpoint.startswith("/rewards/epoch/61"):
            return {"epoch": 61, "rewards": [{"miner_id": "aliceRTC", "share_i64": 1500000, "share_rtc": 1.5}]}
        raise AssertionError(endpoint)

    monkeypatch.setattr(exporter, "httpx", None)
    monkeypatch.setattr(exporter, "fetch_json", fake_fetch)
    out_dir = tmp_path / "api"

    rc = exporter.main(["--mode", "api", "--format", "jsonl", "--output", str(out_dir)])

    assert rc == 0
    assert "/api/miners" in calls
    assert "/epoch" in calls
    rows = [json.loads(line) for line in (out_dir / "miners.jsonl").read_text(encoding="utf-8").splitlines()]
    assert rows[0]["miner_id"] == "aliceRTC"
    balances = [json.loads(line) for line in (out_dir / "balances.jsonl").read_text(encoding="utf-8").splitlines()]
    assert balances == [{"miner_id": "aliceRTC", "balance_rtc": 3.5}]
    rewards = [json.loads(line) for line in (out_dir / "rewards.jsonl").read_text(encoding="utf-8").splitlines()]
    assert rewards == [{"epoch": 61, "miner_id": "aliceRTC", "share_i64": 1500000, "amount_rtc": 1.5}]


# ---------------------------------------------------------------------------
# Tests restored from main
# ---------------------------------------------------------------------------


def test_db_export_writes_csv_with_date_filter(tmp_path):
    db = tmp_path / "rustchain.sqlite"
    _make_db(db)
    out = tmp_path / "out"

    rc = exporter.main(
        ["--mode", "db", "--db", str(db), "--format", "csv", "--output", str(out), "--from", "2025-12-20"]
    )

    assert rc == 0
    # aliceRTC attested before the --from date; bobRTC and oldRTC after it.
    assert [row["miner_id"] for row in _read_csv(out, "miners")] == ["bobRTC", "oldRTC"]
    assert {row["miner_id"]: row["balance_rtc"] for row in _read_csv(out, "balances")} == {
        "aliceRTC": "1.25",
        "bobRTC": "0.5",
        "carolRTC": "0.999999",
    }
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))[0]
    assert manifest["tables"]["miners"] == 2
    assert manifest["format"] == "csv"


def test_empty_csv_still_has_header_line(tmp_path):
    path = tmp_path / "empty.csv"
    exporter.write_csv(path, [], ["col1", "col2"])
    assert path.read_text(encoding="utf-8").strip() == "col1,col2"


def test_balance_amount_normalizes_micro_columns_by_source():
    assert exporter.balance_amount_rtc({"amount_i64": 1}) == 0.000001
    assert exporter.balance_amount_rtc({"amount_i64": 500_000}) == 0.5
    assert exporter.balance_amount_rtc({"balance_urtc": 999_999}) == 0.999999
    assert exporter.balance_amount_rtc({"balance_rtc": 0.5}) == 0.5


def test_csv_write_sanitizes_malicious_miner_id(tmp_path):
    path = tmp_path / "malicious.csv"
    rows = [
        {"miner_id": "=cmd|'/c calc'!A0", "device_arch": "x86"},
        {"miner_id": "safeRTC", "device_arch": "G4"},
    ]
    exporter.write_csv(path, rows)
    with path.open(newline="", encoding="utf-8") as handle:
        result = list(csv.DictReader(handle))
    assert result[0]["miner_id"] == "'=cmd|'/c calc'!A0"
    assert result[1]["miner_id"] == "safeRTC"
