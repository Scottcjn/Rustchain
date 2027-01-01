"""Social mining policy. Amounts are integer micro-RTC throughout."""
import hashlib
import re
from decimal import Decimal

if __package__:
    from .rip_309_measurement_rotation import derive_reward_measurement_nonce
else:
    from rip_309_measurement_rotation import derive_reward_measurement_nonce

POOL = "social_mining_pool"
PLATFORMS = ("moltbook", "4claw", "bottube")
METRICS = ("posting_quality", "comment_depth", "upvote_quality")
TIP_PREFIX = "rip310:tip:"
MIN_TIP = 10_000
RULES = {
    # action: (required platform, reward, daily limit)
    "post": ("moltbook", 10_000, 5),
    "thread": ("4claw", 10_000, 5),
    "upload": ("bottube", 50_000, 3),
    "comment": (None, 2_000, 20),
    "upvote": (None, 1_000, None),
}


def init_tables(c):
    c.execute("""CREATE TABLE IF NOT EXISTS social_tips (
        pending_id INTEGER PRIMARY KEY, sender TEXT NOT NULL, memo TEXT NOT NULL,
        fee_i64 INTEGER NOT NULL, UNIQUE(sender, memo))""")
    c.execute("""CREATE TABLE IF NOT EXISTS social_epochs (
        epoch INTEGER PRIMARY KEY, metric TEXT NOT NULL, funding_i64 INTEGER NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS social_rewards (
        platform TEXT NOT NULL, event_id TEXT NOT NULL, action TEXT NOT NULL,
        beacon_id TEXT NOT NULL, day INTEGER NOT NULL, pending_id INTEGER NOT NULL,
        PRIMARY KEY(platform, action, event_id))""")
    c.execute("""CREATE INDEX IF NOT EXISTS social_daily
                 ON social_rewards(beacon_id, day, action)""")


def _event_key(platform, event_id):
    if platform not in PLATFORMS or not isinstance(event_id, str) or not re.fullmatch(
        r"[A-Za-z0-9_.-]{1,48}", event_id
    ):
        raise ValueError("invalid platform or event ID")
    return f"{platform}:{event_id}"


def prepare_tip(platform, event_id, author, text, resolve_handle, *, content_author=None):
    """Build unsigned transfer fields from a verified platform event.

    resolve_handle must use Grazer's verified platform-to-Beacon bindings.
    The sender's wallet must still sign the entire transfer, including memo.
    """
    if text == "🦞" and content_author:
        recipient, amount = content_author, "0.1"
    else:
        match = re.fullmatch(r"/tip\s+@([\w.-]{1,64})\s+([0-9]{1,12}(?:\.[0-9]{1,6})?)\s+RTC",
                             text.strip(), re.ASCII)
        if not match:
            raise ValueError("invalid tip command")
        recipient, amount = match.groups()
    memo = TIP_PREFIX + _event_key(platform, event_id)
    sender = resolve_handle(platform, author)
    receiver = resolve_handle(platform, recipient)
    tip_fee(sender, receiver, int(Decimal(amount) * 1_000_000), memo)
    return dict(from_address=sender, to_address=receiver, amount_rtc=amount, memo=memo)


def tip_fee(sender, receiver, amount, memo):
    if not all(isinstance(x, str) and x.startswith("bcn_") and len(x) >= 8
               for x in (sender, receiver)) or sender == receiver:
        raise ValueError("two distinct Beacon IDs required")
    if amount < MIN_TIP:
        raise ValueError("minimum tip is 0.01 RTC")
    platform, _, event_id = memo[len(TIP_PREFIX):].partition(":")
    _event_key(platform, event_id)
    return amount * 8 // 100


def reserve_epoch(c, epoch, budget, prev_block_hash):
    """Pin the rotating metric and carve funding out of the capped budget."""
    nonce = derive_reward_measurement_nonce(prev_block_hash)
    if not nonce:
        return 0
    metric = METRICS[int.from_bytes(nonce[:4], "big") % len(METRICS)]
    share = budget // 10
    c.execute("INSERT INTO social_epochs VALUES (?, ?, ?)", (epoch, metric, share))
    return share


class DuplicateEvent(ValueError):
    """A Grazer observation already has a pending or settled payment."""


def queue_reward(c, event, epoch, available, now, delay):
    """Queue one trusted Grazer observation under the caller's write lock."""
    platform, event_id = event.get("platform"), event.get("event_id")
    key = _event_key(platform, event_id)
    action, beacon = event.get("action"), event["beacon_id"]
    if not isinstance(action, str) or action not in RULES:
        raise ValueError("unknown action")
    required, amount, limit = RULES[action]
    if required and platform != required:
        raise ValueError("wrong platform for action")
    if c.execute("SELECT 1 FROM social_rewards WHERE platform=? AND action=? AND event_id=?",
                 (platform, action, event_id)).fetchone():
        raise DuplicateEvent("duplicate social event")
    if action == "comment":
        text = event.get("text")
        if not isinstance(text, str) or len(text.strip()) <= 50:
            raise ValueError("comment must exceed 50 characters")
    row = c.execute("SELECT metric FROM social_epochs WHERE epoch=?", (epoch,)).fetchone()
    if not row:
        raise ValueError("social epoch not settled")
    scores = event.get("scores")
    score = scores.get(row[0]) if isinstance(scores, dict) else None
    if type(score) is not int or not 1 <= score <= 100:
        raise ValueError("missing or inactive engagement metric")
    if score >= 90:
        amount += amount // 2
    day = event["timestamp"] // 86400
    if limit and c.execute(
        "SELECT COUNT(*) FROM social_rewards WHERE beacon_id=? AND day=? AND action=?",
        (beacon, day, action),
    ).fetchone()[0] >= limit:
        raise ValueError("daily limit reached")
    if amount > available:
        raise ValueError("insufficient social mining pool")
    reason = f"social_reward:{action}:{key}"
    tx_hash = hashlib.sha256(reason.encode()).hexdigest()[:32]
    c.execute("""INSERT INTO pending_ledger
        (ts, epoch, from_miner, to_miner, amount_i64, reason, created_at, confirms_at, tx_hash)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (now, epoch, POOL, beacon, amount, reason, now, now + delay, tx_hash))
    pid = c.lastrowid
    c.execute("INSERT INTO social_rewards VALUES (?, ?, ?, ?, ?, ?)",
              (platform, event_id, action, beacon, day, pid))
    return pid, amount
