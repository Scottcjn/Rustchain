"""The public Hall of Fame JSON: no locked fields, no test rows, no markup."""
import importlib.util
import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("hof_snapshot", ROOT / "tools/site/hall_of_fame_snapshot.py")
hof = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hof)

NOW = hof.GENESIS_TIMESTAMP + 392 * hof.SLOTS_PER_EPOCH * hof.BLOCK_TIME + 5 * hof.BLOCK_TIME + 60


def make_db(rows, enroll=()):
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE hall_of_rust (id INTEGER PRIMARY KEY, fingerprint_hash TEXT, miner_id TEXT, device_arch TEXT,"
        " device_model TEXT, manufacture_year INTEGER, rust_score REAL, total_attestations INTEGER,"
        " capacitor_plague INTEGER, is_deceased INTEGER, last_attestation INTEGER, total_rtc_earned REAL)")
    conn.execute("CREATE TABLE epoch_enroll (epoch INTEGER, miner_pk TEXT, weight INTEGER)")
    for i, (miner, arch, model, year, score, att) in enumerate(rows):
        conn.execute("INSERT INTO hall_of_rust VALUES (NULL,?,?,?,?,?,?,?,0,0,?,9.5)",
                     ("fp-secret-%d" % i, miner, arch, model, year, score, att, NOW - 60))
    conn.executemany("INSERT INTO epoch_enroll VALUES (?,?,1)", enroll)
    return conn


def test_markup_is_removed_and_locked_fields_never_appear():
    conn = make_db([('g4"><img src=x onerror=alert(1)>', "G4", "<script>x</script>", 2001, 500.0, 900)])
    text = json.dumps(hof.build(conn, NOW))
    assert "<" not in text and ">" not in text and '\\"' not in text
    for word in ("fp-secret", "fingerprint", "rtc", "balance", "9.5"):
        assert word not in text.lower()


def test_test_rows_and_one_off_rows_are_left_out():
    conn = make_db([
        ("bucket-spoof-live-492a", "G4", "x", 2001, 900.0, 1376), ("rate-test-1", "modern", "x", 2022, 800.0, 273517),
        ("ghost-g4-attack-test", "G4", "x", 2001, 700.0, 500), ("one-off", "G4", "EPYC", 2001, 600.0, 2),
        ("contestant-7", "G4", "PowerBook", 2001, 300.0, 1500)],
        enroll=[(1, "rate-test-1"), (1, "contestant-7"), (2, "contestant-7"), (20424, "contestant-7")])
    data = hof.build(conn, NOW)
    assert [m["miner_id"] for m in data["categories"]["ancient_iron"]] == ["contestant-7"]
    assert data["categories"]["most_dedicated"] == [
        {"miner_id": "contestant-7", "epochs_participated": 2, "first_epoch": 1, "last_epoch": 2}]
    assert data["stats"]["total_machines"] == 1 and data["stats"]["active_miners_now"] == 1


def test_epoch_block_and_arch_case_folding():
    conn = make_db([("a", "G4", "m", 2001, 200.0, 500), ("a", "g4", "m", 1999, 100.0, 500)])
    data = hof.build(conn, NOW)
    assert data["epoch"]["current"] == 392 and data["epoch"]["slot_in_epoch"] == 5
    assert data["epoch"]["seconds_remaining"] == 139 * 600 - 60
    assert [(g["device_arch"], g["machine_count"], g["oldest_year"]) for g in data["categories"]["exotic_arch"]] == [("g4", 2, 1999)]
    assert data["categories"]["fleet_commanders"][0]["machine_count"] == 2


def test_empty_database_still_renders(tmp_path):
    out = tmp_path / "hof.json"
    hof.write_atomic(str(out), hof.build(make_db([]), NOW))
    assert json.loads(out.read_text())["stats"]["total_machines"] == 0
    assert [p.name for p in tmp_path.iterdir()] == ["hof.json"]
