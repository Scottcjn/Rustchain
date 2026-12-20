"""RIP-310 social mining policy and settlement regressions."""
import importlib.util
import secrets
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest
from nacl.signing import SigningKey

import social_mining as social


@pytest.fixture(scope="module")
def node(tmp_path_factory):
    with pytest.MonkeyPatch.context() as env:
        # Each node import otherwise registers the same global collectors.
        env.setitem(sys.modules, "prometheus_client", None)
        env.setenv("RUSTCHAIN_DB_PATH", str(tmp_path_factory.mktemp("social") / "node.db"))
        env.setenv("RUSTCHAIN_DISABLE_P2P_AUTO_START", "1")
        env.setenv("RC_ADMIN_KEY", secrets.token_hex(32))
        env.setenv("RC_SOCIAL_MINING", "1")
        path = Path(__file__).parents[1] / "rustchain_v2_integrated_v2.2.1_rip200.py"
        spec = importlib.util.spec_from_file_location("social_test_node", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.app.testing = True
        module.send_sophiacheck_alert = lambda *args, **kwargs: None
        yield module


@pytest.fixture
def db(node, tmp_path, monkeypatch):
    monkeypatch.setattr(node, "DB_PATH", str(tmp_path / "social.db"))
    node.init_db()
    with closing(sqlite3.connect(node.DB_PATH, isolation_level=None)) as conn:
        conn.execute("DROP TABLE balances")
        conn.execute("CREATE TABLE balances (miner_id TEXT PRIMARY KEY, amount_i64 INTEGER NOT NULL)")
        yield conn


def test_signed_tip_is_one_atomic_pending_transfer(node, db, monkeypatch):
    key = SigningKey.generate()
    users = {"alice": "bcn_alice", "bob": "bcn_bobby"}
    monkeypatch.setattr(node, "resolve_bcn_wallet", lambda user: {
        "found": user in users.values(), "pubkey_hex": key.verify_key.encode().hex(),
    })
    db.execute("INSERT INTO balances VALUES ('bcn_alice', 5000000)")
    client = node.app.test_client()
    tip = social.prepare_tip("moltbook", "1", "alice", "/tip @bob 5 RTC",
                             lambda platform, user: users[user])

    def send(nonce):
        message, _ = node._wallet_transfer_signed_messages(
            "bcn_alice", "bcn_bobby", 5.0, 0.0, tip["memo"], str(nonce), node.CHAIN_ID)
        return client.post("/wallet/transfer/signed", json=dict(
            tip, nonce=nonce, signature=key.sign(message).signature.hex(), chain_id=node.CHAIN_ID))

    response = send(1)
    assert response.status_code == 200, response.get_json()
    assert db.execute("SELECT amount_i64 FROM pending_ledger").fetchall() == [(5_000_000,)]
    assert db.execute("SELECT amount_i64 FROM balances").fetchall() == [(5_000_000,)]
    db.execute("UPDATE pending_ledger SET confirms_at=0")
    headers = {"X-Admin-Key": node.ADMIN_KEY}
    # A failed fee credit must roll back the recipient and sender too.
    db.execute("""CREATE TRIGGER reject_fee BEFORE INSERT ON balances
                  WHEN NEW.miner_id='social_mining_pool'
                  BEGIN SELECT RAISE(ABORT, 'fee failed'); END""")
    client.post("/pending/confirm", headers=headers)
    assert dict(db.execute("SELECT * FROM balances")) == {"bcn_alice": 5_000_000}
    assert db.execute("SELECT status FROM pending_ledger").fetchone() == ("pending",)
    assert db.execute("SELECT COUNT(*) FROM ledger").fetchone() == (0,)
    db.execute("DROP TRIGGER reject_fee")
    client.post("/pending/confirm", headers=headers)
    balances = dict(db.execute("SELECT * FROM balances"))
    assert balances == {"bcn_alice": 0, "bcn_bobby": 4_600_000, social.POOL: 400_000}
    assert db.execute("SELECT SUM(delta_i64) FROM ledger").fetchone() == (0,)
    tx_hash = response.get_json()["tx_hash"]
    assert client.get(f"/wallet/tx/{tx_hash}").get_json()["status"] == "confirmed"
    db.execute("UPDATE balances SET amount_i64=5000000 WHERE miner_id='bcn_alice'")
    assert send(2).status_code == 409
    assert db.execute("SELECT COUNT(*) FROM pending_ledger").fetchone() == (1,)


def test_tip_boundaries():
    def resolve(platform, name):
        return "bcn_" + name

    tip = social.prepare_tip("4claw", "x", "alice", "🦞", resolve, content_author="bobby")
    assert tip["amount_rtc"] == "0.1"
    assert social.tip_fee("bcn_alice", "bcn_bobby", 10_000, tip["memo"]) == 800
    for command in ("/tip @bobby 0.009999 RTC", "/tip @alice 1 RTC", "/tip @bobby 1.0000001 RTC"):
        with pytest.raises(ValueError):
            social.prepare_tip("bottube", "y", "alice", command, resolve)
    with pytest.raises(ValueError):
        social.prepare_tip("4claw", "z", "alice", "/tip @bobby 1 RTC", lambda *_: None)


def test_epoch_and_grazer_reward(node, db, monkeypatch):
    db.execute("INSERT INTO balances VALUES ('miner', 0)")
    db.execute("INSERT INTO epoch_enroll(epoch, miner_pk, weight) VALUES (1, 'miner', ?)",
               (node.epoch_weight_to_units(1),))
    node.finalize_epoch(1, 1, b"a" * 32)
    budget = node.EPOCH_SLOTS * node.UNIT
    assert dict(db.execute("SELECT * FROM balances")) == {
        "miner": budget * 9 // 10, social.POOL: budget // 10}
    metric, = db.execute("SELECT metric FROM social_epochs").fetchone()
    client = node.app.test_client()
    event = dict(platform="bottube", event_id="video", action="upload", beacon_id="bcn_alice",
                 attested=True, timestamp=node.GENESIS_TIMESTAMP + node.EPOCH_SLOTS * node.BLOCK_TIME,
                 scores={metric: 95})
    assert client.post("/social/reward", json=event).status_code == 401
    headers = {"X-Admin-Key": node.ADMIN_KEY}
    monkeypatch.setattr(node, "resolve_bcn_wallet", lambda _: {"found": True})
    response = client.post("/social/reward", json=event, headers=headers)
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["amount_i64"] == 75_000
    assert client.post("/social/reward", json=event, headers=headers).status_code == 409
    db.execute("UPDATE pending_ledger SET confirms_at=0")
    client.post("/pending/confirm", headers=headers)
    balances = dict(db.execute("SELECT * FROM balances"))
    assert balances["bcn_alice"] == 75_000
    assert sum(balances.values()) == budget


def test_reward_rejections_leave_no_pending_debits(db):
    c = db.cursor()
    assert social.reserve_epoch(c, 1, 100_000, b"") == 0
    assert not c.execute("SELECT * FROM social_epochs").fetchone()
    assert social.reserve_epoch(c, 1, 100_009, b"b" * 32) == 10_000
    event = dict(platform="4claw", action="comment", event_id="one", beacon_id="bcn_alice",
                 timestamp=1, text="x" * 51, scores=dict.fromkeys(social.METRICS, 10))
    for change in ({"text": "x" * 50 + " "}, {"scores": {}}, {"action": "upload"},
                   {"platform": "unsupported"}):
        with pytest.raises(ValueError):
            social.queue_reward(c, dict(event, **change), 1, 2_000, 1, 0)
    with pytest.raises(ValueError, match="insufficient"):
        social.queue_reward(c, event, 1, 1_999, 1, 0)
    assert not c.execute("SELECT * FROM pending_ledger").fetchone()


@pytest.mark.parametrize("action,platform,amount,limit", [
    ("post", "moltbook", 10_000, 5), ("thread", "4claw", 10_000, 5),
    ("upload", "bottube", 50_000, 3), ("comment", "4claw", 2_000, 20),
    ("upvote", "moltbook", 1_000, None),
])
def test_daily_caps(db, action, platform, amount, limit):
    c = db.cursor()
    c.execute("INSERT INTO social_epochs VALUES (1, 'comment_depth', 0)")
    event = dict(platform=platform, action=action, beacon_id="bcn_alice", timestamp=1,
                 scores={"comment_depth": 50}, text="x" * 51, event_id="first")
    for i in range(limit or 21):
        event["event_id"] = str(i)
        assert social.queue_reward(c, event, 1, amount, 1, 0)[1] == amount
    event["event_id"] = "more"
    if limit:
        if action == "comment":
            event["platform"] = "moltbook"
        with pytest.raises(ValueError, match="daily limit"):
            social.queue_reward(c, event, 1, amount, 1, 0)
    event["timestamp"] = 86400
    assert social.queue_reward(c, event, 1, amount, 86400, 0)[1] == amount
