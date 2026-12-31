# SPDX-License-Identifier: MIT
"""
Bounty Payout Ledger — track RTC bounty payouts across all statuses.
Flat-file module using raw sqlite3, matching RustChain node patterns.
See: node/rustchain_v2_integrated_v2.2.1_rip200.py for DB conventions.

Statuses: queued → pending → confirmed | voided
"""
import os
import hmac
import time
import sqlite3
import uuid
import json
import logging
from decimal import Decimal, InvalidOperation
from flask import request, jsonify, render_template_string

logger = logging.getLogger(__name__)

DB_PATH = os.environ.get("RUSTCHAIN_DB", "rustchain.db")
MICRO_RTC_PER_RTC = Decimal("1000000")
TERMINAL_STATUSES = {"confirmed", "voided"}


class LedgerStateError(Exception):
    """Raised when a payout ledger status transition is not allowed."""

PAYOUT_LEDGER_COLUMNS = [
    ("id", "TEXT"),
    ("bounty_id", "TEXT NOT NULL DEFAULT ''"),
    ("bounty_title", "TEXT"),
    ("contributor", "TEXT NOT NULL DEFAULT ''"),
    ("wallet_address", "TEXT"),
    ("amount_micro_rtc", "INTEGER NOT NULL DEFAULT 0"),
    ("status", "TEXT NOT NULL DEFAULT 'queued'"),
    ("pr_url", "TEXT"),
    ("tx_hash", "TEXT"),
    ("notes", "TEXT"),
    ("created_at", "INTEGER NOT NULL DEFAULT 0"),
    ("updated_at", "INTEGER NOT NULL DEFAULT 0"),
]


def _get_columns():
    return [name for name, _definition in PAYOUT_LEDGER_COLUMNS]


def _select_columns_sql():
    return ", ".join(_get_columns())


def _rtc_to_micro(amount_rtc) -> int:
    """Convert RTC input to integer micro-RTC without float arithmetic."""
    try:
        value = Decimal(str(amount_rtc))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("amount_rtc must be a decimal value") from exc

    if not value.is_finite() or value <= 0:
        raise ValueError("amount_rtc must be a positive finite decimal value")

    micro = value * MICRO_RTC_PER_RTC
    if micro != micro.to_integral_value():
        raise ValueError("amount_rtc supports up to 6 decimal places")

    return int(micro)


def _micro_to_rtc_text(amount_micro_rtc) -> str:
    """Format integer micro-RTC as exact user-facing RTC text."""
    value = Decimal(int(amount_micro_rtc)) / MICRO_RTC_PER_RTC
    text = format(value.quantize(Decimal("0.000001")), "f").rstrip("0").rstrip(".")
    return text or "0"


def _migrate_payout_ledger_schema(conn):
    """Add missing columns for nodes with older payout_ledger tables."""
    existing = {
        row[1] for row in conn.execute("PRAGMA table_info(payout_ledger)").fetchall()
    }
    for name, definition in PAYOUT_LEDGER_COLUMNS:
        if name in existing:
            continue
        if name == "id":
            raise RuntimeError("payout_ledger table is missing required primary key column: id")
        conn.execute(f"ALTER TABLE payout_ledger ADD COLUMN {name} {definition}")
        logger.info("Added payout_ledger.%s column", name)

    refreshed = {
        row[1] for row in conn.execute("PRAGMA table_info(payout_ledger)").fetchall()
    }
    if "amount_rtc" in refreshed and "amount_micro_rtc" in refreshed:
        rows = conn.execute("""
            SELECT id, amount_rtc
            FROM payout_ledger
            WHERE amount_micro_rtc = 0 AND COALESCE(amount_rtc, 0) != 0
        """).fetchall()
        for record_id, amount_rtc in rows:
            conn.execute(
                "UPDATE payout_ledger SET amount_micro_rtc = ? WHERE id = ?",
                (_rtc_to_micro(amount_rtc), record_id),
            )

# ── Schema ──────────────────────────────────────────────────────
def init_payout_ledger_tables():
    """Create the payout_ledger table if it does not exist."""
    with sqlite3.connect(DB_PATH) as c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS payout_ledger (
                id              TEXT PRIMARY KEY,
                bounty_id       TEXT NOT NULL,
                bounty_title    TEXT,
                contributor     TEXT NOT NULL,
                wallet_address  TEXT,
                amount_micro_rtc INTEGER NOT NULL DEFAULT 0,
                status          TEXT NOT NULL DEFAULT 'queued',
                pr_url          TEXT,
                tx_hash         TEXT,
                notes           TEXT,
                created_at      INTEGER NOT NULL,
                updated_at      INTEGER NOT NULL
            )
        """)
        _migrate_payout_ledger_schema(c)
        c.execute("""
            CREATE INDEX IF NOT EXISTS idx_ledger_status
            ON payout_ledger(status)
        """)
        c.execute("""
            CREATE INDEX IF NOT EXISTS idx_ledger_contributor
            ON payout_ledger(contributor)
        """)
        c.commit()
    logger.info("payout_ledger table ready")


# ── Database helpers ────────────────────────────────────────────
def _row_to_dict(row, columns):
    """Convert a sqlite3 row tuple to a dict."""
    record = dict(zip(columns, row))
    record["amount_rtc"] = _micro_to_rtc_text(record.get("amount_micro_rtc", 0))
    return record


def ledger_list(status=None, contributor=None, limit=100):
    """List payout records, optionally filtered."""
    with sqlite3.connect(DB_PATH) as conn:
        sql = f"SELECT {_select_columns_sql()} FROM payout_ledger WHERE 1=1"
        params = []
        if status:
            sql += " AND status = ?"
            params.append(status)
        if contributor:
            sql += " AND contributor = ?"
            params.append(contributor)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        rows = conn.execute(sql, params).fetchall()
    cols = _get_columns()
    return [_row_to_dict(r, cols) for r in rows]


def ledger_get(record_id):
    """Get a single payout record by ID."""
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            f"SELECT {_select_columns_sql()} FROM payout_ledger WHERE id = ?", (record_id,)
        ).fetchone()
    if row:
        return _row_to_dict(row, _get_columns())
    return None


def ledger_create(bounty_id, contributor, amount_rtc,
                  bounty_title="", wallet_address="", pr_url="", notes=""):
    """Create a new payout record (status = queued)."""
    record_id = str(uuid.uuid4())
    now = int(time.time())
    amount_micro_rtc = _rtc_to_micro(amount_rtc)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO payout_ledger"
            " (id, bounty_id, bounty_title, contributor, wallet_address,"
            "  amount_micro_rtc, status, pr_url, tx_hash, notes, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (record_id, bounty_id, bounty_title, contributor, wallet_address,
             amount_micro_rtc, "queued", pr_url, "", notes, now, now),
        )
        conn.commit()
    logger.info("Ledger record created: %s  bounty=%s  rtc=%s", record_id, bounty_id, _micro_to_rtc_text(amount_micro_rtc))
    return record_id


def ledger_update_status(record_id, new_status, tx_hash=None, notes=None):
    """Move a record to a new status (queued → pending → confirmed | voided).

    ``tx_hash``/``notes`` are preserve-on-None: pass ``None`` (the default) to
    keep the stored value, an explicit string to overwrite it. A status advance
    (e.g. pending → confirmed) that does not re-supply the on-chain tx_hash must
    NOT erase the hash recorded at the pending step.
    """
    valid = {"queued", "pending", "confirmed", "voided"}
    if new_status not in valid:
        raise ValueError(f"Invalid status: {new_status}. Must be one of {valid}")
    now = int(time.time())
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute(
            "UPDATE payout_ledger SET status=?,"
            " tx_hash=COALESCE(?, tx_hash), notes=COALESCE(?, notes),"
            " updated_at=? WHERE id=?",
            (new_status, tx_hash, notes, now, record_id),
        )
        updated = cursor.rowcount > 0
        conn.commit()
    if not updated:
        logger.info("Ledger %s status update skipped: record not found", record_id)
        return False
    logger.info("Ledger %s → %s", record_id, new_status)
    return True


def ledger_summary():
    """Aggregate stats by status."""
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*), COALESCE(SUM(amount_micro_rtc),0)"
            " FROM payout_ledger GROUP BY status"
        ).fetchall()
    return {
        r[0]: {
            "count": r[1],
            "total_micro_rtc": int(r[2]),
            "total_rtc": _micro_to_rtc_text(r[2]),
        }
        for r in rows
    }


def _ledger_update_status_terminal_guarded(record_id, new_status, tx_hash=None, notes=None):
    """Move a record to a new status without rewriting terminal ledger rows.

    ``tx_hash``/``notes`` are preserve-on-None (see ``ledger_update_status``):
    omitting them on a status advance keeps the audit values already recorded.
    """
    valid = {"queued", "pending", "confirmed", "voided"}
    if new_status not in valid:
        raise ValueError(f"Invalid status: {new_status}. Must be one of {valid}")
    now = int(time.time())
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute(
            "SELECT status, tx_hash FROM payout_ledger WHERE id=?",
            (record_id,),
        ).fetchone()
        if not current:
            conn.execute("ROLLBACK")
            logger.info("Ledger %s status update skipped: record not found", record_id)
            return False
        if current[0] in TERMINAL_STATUSES:
            if current[0] != new_status:
                conn.execute("ROLLBACK")
                raise LedgerStateError(
                    f"cannot change terminal payout status from {current[0]} to {new_status}"
                )
            # BEGIN IMMEDIATE protects the read and write from concurrent updates.
            existing_hash = current[1]
            if existing_hash not in (None, "") and tx_hash not in (None, "", existing_hash):
                conn.execute("ROLLBACK")
                raise LedgerStateError("cannot replace a terminal payout transaction reference")
            # Terminal metadata may be filled when missing, never overwritten.
            conn.execute(
                "UPDATE payout_ledger SET"
                " tx_hash=CASE WHEN tx_hash IS NULL OR tx_hash = ''"
                " THEN COALESCE(NULLIF(?, ''), tx_hash) ELSE tx_hash END,"
                " notes=CASE WHEN notes IS NULL OR notes = ''"
                " THEN COALESCE(NULLIF(?, ''), notes) ELSE notes END,"
                " updated_at=? WHERE id=?",
                (tx_hash, notes, now, record_id),
            )
            conn.commit()
            logger.info("Ledger %s already terminal %s; metadata preserved/updated", record_id, new_status)
            return True
        cursor = conn.execute(
            "UPDATE payout_ledger SET status=?,"
            " tx_hash=COALESCE(?, tx_hash), notes=COALESCE(?, notes),"
            " updated_at=? WHERE id=?",
            (new_status, tx_hash, notes, now, record_id),
        )
        updated = cursor.rowcount > 0
        conn.commit()
    if not updated:
        logger.info("Ledger %s status update skipped: record not found", record_id)
        return False
    logger.info("Ledger %s → %s", record_id, new_status)
    return True


ledger_update_status = _ledger_update_status_terminal_guarded


def _require_admin_key():
    """Return an error response unless X-Admin-Key matches RC_ADMIN_KEY."""
    expected_key = os.environ.get("RC_ADMIN_KEY", "")
    if not expected_key:
        return jsonify({"error": "RC_ADMIN_KEY not configured"}), 503

    provided_key = request.headers.get("X-Admin-Key", "")
    if not provided_key or not hmac.compare_digest(provided_key, expected_key):
        return jsonify({"error": "unauthorized"}), 401

    return None


def _json_object_body():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return None, (jsonify({"error": "JSON object required"}), 400)
    return data, None


# ── Flask route registration ───────────────────────────────────
def register_ledger_routes(app):
    """Register /ledger/* routes on the given Flask app."""

    @app.errorhandler(LedgerStateError)
    def _handle_ledger_state_error(error):
        return jsonify({"error": str(error)}), 409

    @app.route("/ledger")
    def ledger_page():
        auth_error = _require_admin_key()
        if auth_error:
            return auth_error
        init_payout_ledger_tables()
        status_filter = request.args.get("status")
        records = ledger_list(status=status_filter)
        summary = ledger_summary()
        return render_template_string(LEDGER_HTML, records=records, summary=summary, status_filter=status_filter)

    @app.route("/api/ledger", methods=["GET"])
    def api_ledger_list():
        auth_error = _require_admin_key()
        if auth_error:
            return auth_error
        init_payout_ledger_tables()
        status = request.args.get("status")
        contributor = request.args.get("contributor")
        records = ledger_list(status=status, contributor=contributor)
        return jsonify(records)

    @app.route("/api/ledger/<record_id>", methods=["GET"])
    def api_ledger_get(record_id):
        auth_error = _require_admin_key()
        if auth_error:
            return auth_error
        init_payout_ledger_tables()
        record = ledger_get(record_id)
        if not record:
            return jsonify({"error": "not found"}), 404
        return jsonify(record)

    @app.route("/api/ledger", methods=["POST"])
    def api_ledger_create():
        auth_error = _require_admin_key()
        if auth_error:
            return auth_error
        init_payout_ledger_tables()
        data, body_error = _json_object_body()
        if body_error:
            return body_error
        required = ["bounty_id", "contributor", "amount_rtc"]
        for field in required:
            if field not in data:
                return jsonify({"error": f"missing {field}"}), 400
        try:
            record_id = ledger_create(
                bounty_id=data["bounty_id"],
                contributor=data["contributor"],
                amount_rtc=data["amount_rtc"],
                bounty_title=data.get("bounty_title", ""),
                wallet_address=data.get("wallet_address", ""),
                pr_url=data.get("pr_url", ""),
                notes=data.get("notes", ""),
            )
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        return jsonify({"id": record_id, "status": "queued"}), 201

    @app.route("/api/ledger/<record_id>/status", methods=["PATCH"])
    def api_ledger_update(record_id):
        auth_error = _require_admin_key()
        if auth_error:
            return auth_error
        init_payout_ledger_tables()
        data, body_error = _json_object_body()
        if body_error:
            return body_error
        new_status = data.get("status")
        if not new_status:
            return jsonify({"error": "missing status"}), 400
        try:
            updated = ledger_update_status(
                record_id, new_status,
                # Omitted fields stay None so a status advance preserves the
                # tx_hash/notes already on record instead of blanking them.
                tx_hash=data.get("tx_hash"),
                notes=data.get("notes"),
            )
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        if not updated:
            return jsonify({"error": "not found"}), 404
        return jsonify({"id": record_id, "status": new_status})

    @app.route("/api/ledger/summary", methods=["GET"])
    def api_ledger_summary():
        auth_error = _require_admin_key()
        if auth_error:
            return auth_error
        init_payout_ledger_tables()
        return jsonify(ledger_summary())


# ── Inline HTML template (keeps flat structure) ─────────────────
LEDGER_HTML = """<!DOCTYPE html>
<html>
<head>
<title>RustChain Payout Ledger</title>
<style>
  body { font-family: monospace; background: #111; color: #eee; padding: 20px; }
  h1 { color: #f90; }
  table { border-collapse: collapse; width: 100%; margin-top: 16px; }
  th, td { border: 1px solid #333; padding: 6px 10px; text-align: left; font-size: 13px; }
  th { background: #222; color: #f90; }
  tr:hover { background: #1a1a1a; }
  .status-queued { color: #888; }
  .status-pending { color: #ff0; }
  .status-confirmed { color: #0f0; }
  .status-voided { color: #f00; text-decoration: line-through; }
  .summary { display: flex; gap: 20px; margin: 12px 0; }
  .summary-card { background: #1a1a1a; border: 1px solid #333; padding: 10px 16px; border-radius: 6px; }
  .summary-card h3 { margin: 0 0 4px 0; font-size: 13px; color: #888; text-transform: uppercase; }
  .summary-card .val { font-size: 22px; color: #f90; }
  a { color: #3ea6ff; }
  .filters { margin: 10px 0; }
  .filters a { margin-right: 12px; padding: 4px 10px; border: 1px solid #333; border-radius: 4px; text-decoration: none; }
  .filters a.active { border-color: #f90; color: #f90; }
</style>
</head>
<body>
<h1>Payout Ledger</h1>
<div class="summary">
  {% for st, info in summary.items() %}
  <div class="summary-card">
    <h3>{{ st }}</h3>
    <div class="val">{{ info.count }} &middot; {{ info.total_rtc }} RTC</div>
  </div>
  {% endfor %}
</div>
<div class="filters">
  <a href="/ledger" {% if not status_filter %}class="active"{% endif %}>All</a>
  <a href="/ledger?status=queued" {% if status_filter=='queued' %}class="active"{% endif %}>Queued</a>
  <a href="/ledger?status=pending" {% if status_filter=='pending' %}class="active"{% endif %}>Pending</a>
  <a href="/ledger?status=confirmed" {% if status_filter=='confirmed' %}class="active"{% endif %}>Confirmed</a>
  <a href="/ledger?status=voided" {% if status_filter=='voided' %}class="active"{% endif %}>Voided</a>
</div>
<table>
<tr><th>Bounty</th><th>Contributor</th><th>RTC</th><th>Status</th><th>PR</th><th>TX</th><th>Date</th></tr>
{% for r in records %}
<tr>
  <td>{{ r.bounty_id|e }} {{ r.bounty_title|e }}</td>
  <td>{{ r.contributor|e }}</td>
  <td>{{ r.amount_rtc }}</td>
  <td class="status-{{ r.status|e }}">{{ r.status|e }}</td>
  <td>{% if r.pr_url %}<a href="{{ r.pr_url|e }}" target="_blank">PR</a>{% endif %}</td>
  <td>{{ r.tx_hash[:12]|e if r.tx_hash else '' }}</td>
  <td>{{ r.created_at }}</td>
</tr>
{% endfor %}
</table>
</body>
</html>"""
