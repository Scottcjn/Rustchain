#!/usr/bin/env python3
"""Write the public JSON behind rustchain.org/hall-of-fame/.

Opens the node database read-only and writes one small file that nginx serves
at /api/hall_of_fame. Run from cron; the node process is not involved.

Left out on purpose: reward amounts, balances and hardware fingerprint hashes
(the node keeps those behind the admin key), and rows made by security tests.

Miner names and device models are supplied by miners and the page inserts them
into HTML, so every string is reduced to a safe character set here.
"""
import argparse
import json
import os
import re
import sqlite3
import tempfile
import time

GENESIS_TIMESTAMP = 1764706927
BLOCK_TIME = 600
SLOTS_PER_EPOCH = 144
MIN_ATTESTATIONS = 100  # below this a row is a probe or a one-off, not a machine
ACTIVE_WINDOW_S = 86400
TOP_N = 10

_UNSAFE = re.compile(r"[^A-Za-z0-9 ._:@()+,/-]")
_TEST_ID = re.compile(r"(^|[-_])(test|spoof|attack|fake|probe)([-_]|$)", re.I)
_BADGES = ((200, "Oxidized Legend"), (150, "Tetanus Master"), (100, "Patina Veteran"),
           (70, "Rust Warrior"), (50, "Corroded Knight"), (30, "Tarnished Squire"))


def clean(value):
    return _UNSAFE.sub("", str(value))[:80] if value is not None else None


def badge(score):
    return next((name for floor, name in _BADGES if score >= floor), "Fresh Metal")


def is_real(row):
    return (row["total_attestations"] or 0) >= MIN_ATTESTATIONS and not _TEST_ID.search(row["miner_id"] or "")


def machine(row, year_now):
    year = row["manufacture_year"] or None
    score = float(row["rust_score"] or 0)
    return {
        "miner_id": clean(row["miner_id"]), "device_arch": clean(row["device_arch"]),
        "device_model": clean(row["device_model"]), "manufacture_year": year,
        "age_years": max(0, year_now - year) if year else None,
        "rust_score": round(score, 2), "badge": badge(score),
        "total_attestations": row["total_attestations"] or 0,
        "capacitor_plague": bool(row["capacitor_plague"]), "is_deceased": bool(row["is_deceased"]),
    }


def build(conn, now):
    conn.row_factory = sqlite3.Row
    year_now = time.gmtime(now).tm_year
    rows = [r for r in conn.execute("SELECT * FROM hall_of_rust ORDER BY rust_score DESC, id") if is_real(r)]
    slot = max(0, now - GENESIS_TIMESTAMP) // BLOCK_TIME
    epoch, in_epoch = divmod(slot, SLOTS_PER_EPOCH)
    epoch_end = GENESIS_TIMESTAMP + (epoch + 1) * SLOTS_PER_EPOCH * BLOCK_TIME

    by_arch, by_miner = {}, {}
    for r in rows:
        by_arch.setdefault((clean(r["device_arch"]) or "unknown").lower(), []).append(r)
        by_miner.setdefault(r["miner_id"], []).append(r)

    def group(items):
        years = [i["manufacture_year"] for i in items if i["manufacture_year"]]
        scores = [float(i["rust_score"] or 0) for i in items]
        return {"machine_count": len(items), "oldest_year": min(years) if years else None,
                "top_rust_score": round(max(scores), 2), "avg_rust_score": round(sum(scores) / len(scores), 2),
                "total_attestations": sum(i["total_attestations"] or 0 for i in items)}

    exotic = [dict(group(v), device_arch=k) for k, v in by_arch.items() if k not in ("unknown", "default")]
    exotic.sort(key=lambda g: (-g["machine_count"], g["device_arch"]))
    fleet = [dict(group(v), miner_id=clean(k),
                  architectures=", ".join(sorted({clean(i["device_arch"]) or "?" for i in v})))
             for k, v in by_miner.items() if len(v) > 1]
    fleet.sort(key=lambda g: (-g["machine_count"], -g["total_attestations"]))
    dedicated = [
        {"miner_id": clean(r["miner_pk"]), "epochs_participated": r["n"],
         "first_epoch": r["lo"], "last_epoch": r["hi"]}
        for r in conn.execute(
            "SELECT miner_pk, COUNT(*) n, MIN(epoch) lo, MAX(epoch) hi FROM epoch_enroll"
            " WHERE epoch BETWEEN 0 AND ? GROUP BY miner_pk ORDER BY n DESC, miner_pk LIMIT 60", (epoch,))
        if not _TEST_ID.search(r["miner_pk"] or "")][:TOP_N]

    years = [r["manufacture_year"] for r in rows if r["manufacture_year"]]
    scores = [float(r["rust_score"] or 0) for r in rows]
    machines = [machine(r, year_now) for r in rows]
    return {
        "generated_at": now,
        "epoch": {"current": epoch, "slot_in_epoch": in_epoch, "slots_per_epoch": SLOTS_PER_EPOCH,
                  "block_time": BLOCK_TIME, "seconds_remaining": epoch_end - now},
        "stats": {
            "total_machines": len(rows), "total_attestations": sum(r["total_attestations"] or 0 for r in rows),
            "oldest_year": min(years) if years else None,
            "highest_rust_score": round(max(scores), 2) if scores else 0,
            "average_rust_score": round(sum(scores) / len(scores), 1) if scores else 0,
            "active_miners_now": len({r["miner_id"] for r in rows if (r["last_attestation"] or 0) > now - ACTIVE_WINDOW_S}),
        },
        "categories": {"ancient_iron": machines[:TOP_N], "most_dedicated": dedicated,
                       "exotic_arch": exotic[:TOP_N], "fleet_commanders": fleet[:TOP_N]},
    }


def write_atomic(path, payload):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)), prefix=".hof-")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(payload, fh, separators=(",", ":"))
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--db", required=True)
    ap.add_argument("--output", required=True)
    args = ap.parse_args()
    conn = sqlite3.connect("file:%s?mode=ro" % args.db, uri=True, timeout=20)
    try:
        write_atomic(args.output, build(conn, int(time.time())))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
