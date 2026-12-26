import hashlib
import json
import sqlite3
import time

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from flask import Flask

import beacon_api


def _client(tmp_path, monkeypatch):
    db_path = tmp_path / "beacon.db"
    monkeypatch.setattr(beacon_api, "DB_PATH", str(db_path))
    beacon_api.init_beacon_tables(str(db_path))

    app = Flask(__name__)
    app.config["TESTING"] = True
    app.register_blueprint(beacon_api.beacon_api)
    return app.test_client()


def _db_status(agent_id):
    conn = sqlite3.connect(beacon_api.DB_PATH)
    try:
        row = conn.execute(
            "SELECT status FROM relay_agents WHERE agent_id = ?", (agent_id,)
        ).fetchone()
    finally:
        conn.close()
    return row[0] if row else None


def _set_status(agent_id, status):
    conn = sqlite3.connect(beacon_api.DB_PATH)
    try:
        conn.execute(
            "UPDATE relay_agents SET status = ? WHERE agent_id = ?",
            (status, agent_id),
        )
        conn.commit()
    finally:
        conn.close()


def test_beacon_join_rejects_non_ed25519_pubkey_length(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)

    response = client.post(
        "/beacon/join",
        json={
            "agent_id": "short-key-agent",
            "pubkey_hex": "00",
        },
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "Invalid pubkey_hex: must be 32 bytes"


def test_beacon_join_accepts_32_byte_ed25519_pubkey(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)

    response = client.post(
        "/beacon/join",
        json={
            "agent_id": "valid-key-agent",
            "pubkey_hex": "11" * 32,
        },
    )

    assert response.status_code == 200
    assert response.get_json()["ok"] is True


def _new_key():
    private_key = Ed25519PrivateKey.generate()
    pubkey_hex = private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    return private_key, pubkey_hex


def _signed_headers(private_key, agent_id, body_bytes):
    """Beacon contract-agent signature over method/path/body hash/ts/nonce/id."""
    timestamp = str(int(time.time()))
    nonce = hashlib.blake2b(f"{agent_id}:{time.time_ns()}".encode(), digest_size=16).hexdigest()
    message = "\n".join([
        "POST", "/beacon/join", hashlib.sha256(body_bytes).hexdigest(),
        timestamp, nonce, agent_id,
    ]).encode("utf-8")
    return {
        "X-Agent-Id": agent_id,
        "X-Agent-Timestamp": timestamp,
        "X-Agent-Nonce": nonce,
        "X-Agent-Signature": private_key.sign(message).hex(),
    }


def _join(client, agent_id, pubkey_hex="22" * 32, name=None, private_key=None):
    body = {"agent_id": agent_id, "pubkey_hex": pubkey_hex}
    if name is not None:
        body["name"] = name
    if private_key is None:
        return client.post("/beacon/join", json=body)
    body_bytes = json.dumps(body).encode("utf-8")
    return client.post(
        "/beacon/join",
        data=body_bytes,
        content_type="application/json",
        headers=_signed_headers(private_key, agent_id, body_bytes),
    )


def test_beacon_join_does_not_unban_banned_agent(tmp_path, monkeypatch):
    """A rejoin must not lift an administrative ban (issue #14589)."""
    client = _client(tmp_path, monkeypatch)

    key, pub = _new_key()
    assert _join(client, "banned-agent", pub).status_code == 200
    # Admin bars the agent out of band.
    _set_status("banned-agent", "banned")

    # Knowing the public key alone is not enough to touch the row (#8514).
    assert _join(client, "banned-agent", pub, name="renamed").status_code == 401

    # Even the real key holder cannot self-unban by rejoining.
    response = _join(client, "banned-agent", pub, name="renamed", private_key=key)

    assert response.status_code == 200
    assert response.get_json()["status"] == "banned"
    assert _db_status("banned-agent") == "banned"


def test_beacon_join_keeps_suspended_and_revoked_status(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)

    for agent_id, status in (("susp-agent", "suspended"), ("rev-agent", "revoked")):
        key, pub = _new_key()
        assert _join(client, agent_id, pub).status_code == 200
        _set_status(agent_id, status)

        response = _join(client, agent_id, pub, private_key=key)

        assert response.get_json()["status"] == status
        assert _db_status(agent_id) == status


def test_beacon_join_reactivates_inactive_agent(tmp_path, monkeypatch):
    """Non-protected statuses (e.g. inactive) still come back online on rejoin."""
    client = _client(tmp_path, monkeypatch)

    key, pub = _new_key()
    assert _join(client, "idle-agent", pub).status_code == 200
    _set_status("idle-agent", "inactive")

    response = _join(client, "idle-agent", pub, private_key=key)

    assert response.get_json()["status"] == "active"
    assert _db_status("idle-agent") == "active"


def _fund(agent_id, amount_i64):
    conn = sqlite3.connect(beacon_api.DB_PATH)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS balances (miner_id TEXT PRIMARY KEY, amount_i64 INTEGER NOT NULL DEFAULT 0)"
        )
        conn.execute(
            "INSERT OR REPLACE INTO balances (miner_id, amount_i64) VALUES (?, ?)",
            (agent_id, amount_i64),
        )
        conn.commit()
    finally:
        conn.close()


def test_beacon_join_refuses_first_registration_of_prefunded_noncanonical_id(tmp_path, monkeypatch):
    """#398 Step 3: RTC credited to an unregistered legacy bcn_ name must not be
    claimable by whoever registers that name first."""
    client = _client(tmp_path, monkeypatch)
    _fund("bcn_legacy_demo", 35_000_000)
    response = client.post(
        "/beacon/join",
        json={"agent_id": "bcn_legacy_demo", "pubkey_hex": "11" * 32},
    )
    assert response.status_code == 409
    assert response.get_json()["code"] == "PREFUNDED_ID_REQUIRES_MIGRATION"
    assert _db_status("bcn_legacy_demo") is None


def test_beacon_join_still_accepts_unfunded_noncanonical_id(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    _fund("bcn_other_name", 5_000_000)  # balances table exists, but not for this id
    response = client.post(
        "/beacon/join",
        json={"agent_id": "bcn_legacy_fresh", "pubkey_hex": "22" * 32},
    )
    assert response.status_code in (200, 201)
    assert _db_status("bcn_legacy_fresh") == "active"


def test_beacon_join_without_balances_table_is_unaffected(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    response = client.post(
        "/beacon/join",
        json={"agent_id": "bcn_legacy_nodb", "pubkey_hex": "33" * 32},
    )
    assert response.status_code in (200, 201)
