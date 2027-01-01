# SPDX-License-Identifier: MIT
"""RustChain Contributor Ladder (issue #343).

Tiers, one-time tier-up bonuses, bounty claim caps, and governance rights,
with SQLite-backed progress tracking so bonuses are paid exactly once.

Tier model (from the Contributor Ladder specification):

    1 Explorer  — first merged PR or detailed bug report      →   5 RTC
    2 Miner     — 3+ merged PRs over 30+ days                 →  25 RTC
    3 Foreman   — 10+ merged PRs, 90+ days, 3+ reviews        → 100 RTC
    4 Architect — 6+ months sustained, major contribution     → 250 RTC
    5 Guardian  — reported a critical security vulnerability  → 500 RTC

Governance: Foreman+ can vote on RIPs, Architect+ can author RIPs and
receive the epoch multiplier. Bounty caps: Explorer 10 RTC, Miner 50 RTC,
Foreman 150 RTC, Architect/Guardian unlimited; Unranked newcomers 5 RTC (one
small first bounty so they can get started).

Usage: call `ContributorLadder.sync(username, stats)` with fresh stats whenever
a contributor's PRs/reviews change. It records one-time bonuses as "owed", only
for tiers the contributor actually qualifies for. After the RTC transfer is
made, call `mark_bonus_paid(username, tier, transfer_ref)` with the transfer
reference; `owed_bonuses()` lists what still needs paying. Usernames are
case-insensitive. Gate bounty claims with `can_claim_bounty()`.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone

# ---------------------------------------------------------------------------
# Tier definitions
# ---------------------------------------------------------------------------

UNRANKED = 0
EXPLORER = 1
MINER = 2
FOREMAN = 3
ARCHITECT = 4
GUARDIAN = 5

SIX_MONTHS_DAYS = 180
UNRANKED_BOUNTY_CAP_RTC = 5  # lets a newcomer take one small first bounty


@dataclass(frozen=True)
class Tier:
    level: int
    name: str
    bonus_rtc: int
    bounty_cap_rtc: int | None  # None = unlimited


TIERS = {
    EXPLORER: Tier(EXPLORER, "Explorer", 5, 10),
    MINER: Tier(MINER, "Miner", 25, 50),
    FOREMAN: Tier(FOREMAN, "Foreman", 100, 150),
    ARCHITECT: Tier(ARCHITECT, "Architect", 250, None),
    GUARDIAN: Tier(GUARDIAN, "Guardian", 500, None),
}


def tier_name(level: int) -> str:
    return TIERS[level].name if level in TIERS else "Unranked"


def bounty_cap_rtc(level: int) -> int | None:
    """Max claimable bounty value for a tier. None = unlimited.

    Unranked newcomers get UNRANKED_BOUNTY_CAP_RTC (a small first bounty).
    """
    if level in TIERS:
        return TIERS[level].bounty_cap_rtc
    return UNRANKED_BOUNTY_CAP_RTC


def can_vote(level: int) -> bool:
    """Foreman+ can vote on RustChain Improvement Proposals."""
    return level >= FOREMAN


def can_author_rip(level: int) -> bool:
    """Architect+ can author RIPs."""
    return level >= ARCHITECT


def epoch_multiplier_eligible(level: int) -> bool:
    """Architect+ receive the epoch multiplier."""
    return level >= ARCHITECT


# ---------------------------------------------------------------------------
# Contributor stats and tier evaluation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ContributorStats:
    merged_prs: int = 0
    detailed_bug_reports: int = 0
    reviewed_prs: int = 0
    active_days: int = 0
    major_contribution: bool = False
    critical_vulnerability: bool = False

    def __post_init__(self):
        for name in ("merged_prs", "detailed_bug_reports", "reviewed_prs", "active_days"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")


def qualifies_for_tier(level: int, stats: ContributorStats) -> bool:
    if level == EXPLORER:
        return stats.merged_prs >= 1 or stats.detailed_bug_reports >= 1
    if level == MINER:
        return stats.merged_prs >= 3 and stats.active_days >= 30
    if level == FOREMAN:
        return (
            stats.merged_prs >= 10
            and stats.active_days >= 90
            and stats.reviewed_prs >= 3
        )
    if level == ARCHITECT:
        return stats.active_days >= SIX_MONTHS_DAYS and stats.major_contribution
    if level == GUARDIAN:
        return stats.critical_vulnerability
    raise ValueError(f"unknown tier level: {level}")


def evaluate_tier(stats: ContributorStats) -> int:
    """Highest tier whose requirements the stats satisfy (0 = unranked).

    Tiers are evaluated independently: a critical vulnerability report
    fast-tracks straight to Guardian regardless of PR count.
    """
    for level in sorted(TIERS, reverse=True):
        if qualifies_for_tier(level, stats):
            return level
    return UNRANKED


# ---------------------------------------------------------------------------
# Progress ledger
# ---------------------------------------------------------------------------


@dataclass
class SyncResult:
    username: str
    previous_tier: int
    tier: int
    bonus_rtc: int
    newly_owed_tiers: list = field(default_factory=list)

    @property
    def tier_name(self) -> str:
        return tier_name(self.tier)

    @property
    def leveled_up(self) -> bool:
        return self.tier > self.previous_tier


class ContributorLadder:
    """SQLite-backed ladder progress with exactly-once tier-up bonuses."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        with self._connect() as conn:
            conn.execute('''
                CREATE TABLE IF NOT EXISTS ladder_bonuses (
                    github_username TEXT NOT NULL,
                    tier INTEGER NOT NULL,
                    amount_rtc INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'owed',
                    transfer_ref TEXT,
                    created_at TEXT NOT NULL,
                    paid_at TEXT,
                    PRIMARY KEY (github_username, tier)
                )
            ''')
            conn.execute('''
                CREATE TABLE IF NOT EXISTS ladder_progress (
                    github_username TEXT PRIMARY KEY,
                    tier INTEGER NOT NULL DEFAULT 0,
                    paid_tiers TEXT NOT NULL DEFAULT '[]',
                    merged_prs INTEGER NOT NULL DEFAULT 0,
                    active_days INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                )
            ''')

    @staticmethod
    def _norm(username: str) -> str:
        return username.strip().lstrip("@").lower()

    def _connect(self):
        return sqlite3.connect(self.db_path)

    def sync(self, username: str, stats: ContributorStats) -> SyncResult:
        """Re-evaluate a contributor's tier from fresh stats.

        Tiers never demote (merged PRs and tenure are cumulative). The
        one-time bonus is recorded as "owed" only for tiers the contributor
        actually qualifies for (a Guardian fast-track does not earn the lower
        tiers), each exactly once; re-syncing never records twice. Payment is
        recorded separately via `mark_bonus_paid`.

        The read of the current tier/paid tiers and the write of the new
        state happen inside a `BEGIN IMMEDIATE` transaction, so concurrent
        syncs for the same contributor are serialized and a tier-up bonus
        can never be paid twice.
        """
        username = self._norm(username)
        if not username:
            raise ValueError("username must not be empty")

        evaluated = evaluate_tier(stats)

        conn = sqlite3.connect(self.db_path, timeout=30, isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT tier, paid_tiers FROM ladder_progress WHERE github_username = ?",
                (username,),
            ).fetchone()
            previous_tier = row[0] if row else UNRANKED
            paid_tiers = set(json.loads(row[1])) if row else set()

            tier = max(previous_tier, evaluated)
            now = datetime.now(timezone.utc).isoformat()
            newly_owed = [
                level
                for level in TIERS
                if level not in paid_tiers and qualifies_for_tier(level, stats)
            ]
            bonus = sum(TIERS[level].bonus_rtc for level in newly_owed)
            paid_tiers.update(newly_owed)
            for level in newly_owed:
                conn.execute(
                    "INSERT INTO ladder_bonuses"
                    " (github_username, tier, amount_rtc, status, created_at)"
                    " VALUES (?, ?, ?, 'owed', ?)",
                    (username, level, TIERS[level].bonus_rtc, now),
                )

            conn.execute(
                '''
                INSERT INTO ladder_progress
                    (github_username, tier, paid_tiers, merged_prs, active_days, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(github_username) DO UPDATE SET
                    tier = excluded.tier,
                    paid_tiers = excluded.paid_tiers,
                    merged_prs = excluded.merged_prs,
                    active_days = excluded.active_days,
                    updated_at = excluded.updated_at
                ''',
                (
                    username,
                    tier,
                    json.dumps(sorted(paid_tiers)),
                    stats.merged_prs,
                    stats.active_days,
                    now,
                ),
            )
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

        return SyncResult(username, previous_tier, tier, bonus, newly_owed)

    def owed_bonuses(self) -> list:
        """Bonuses recorded but not yet paid, oldest first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT github_username, tier, amount_rtc FROM ladder_bonuses"
                " WHERE status = 'owed' ORDER BY created_at, github_username, tier"
            ).fetchall()
        return [{"github_username": r[0], "tier": r[1], "amount_rtc": r[2]} for r in rows]

    def mark_bonus_paid(self, username: str, tier: int, transfer_ref: str) -> None:
        """Mark an owed bonus paid; a transfer reference is required."""
        if not isinstance(transfer_ref, str) or not transfer_ref.strip():
            raise ValueError("transfer_ref is required to mark a bonus paid")
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE ladder_bonuses SET status = 'paid', transfer_ref = ?, paid_at = ?"
                " WHERE github_username = ? AND tier = ? AND status = 'owed'",
                (
                    transfer_ref.strip(),
                    datetime.now(timezone.utc).isoformat(),
                    self._norm(username),
                    tier,
                ),
            )
            if cur.rowcount == 0:
                raise ValueError("no owed bonus for that contributor and tier")

    def get_tier(self, username: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT tier FROM ladder_progress WHERE github_username = ?",
                (self._norm(username),),
            ).fetchone()
        return row[0] if row else UNRANKED

    def can_claim_bounty(self, username: str, amount_rtc: float) -> bool:
        """Whether the contributor's tier allows claiming a bounty of this value."""
        if amount_rtc <= 0:
            raise ValueError("amount_rtc must be positive")
        cap = bounty_cap_rtc(self.get_tier(username))
        return cap is None or amount_rtc <= cap

    def leaderboard(self) -> list:
        """Contributors ranked by tier, then merged PRs, then username."""
        with self._connect() as conn:
            rows = conn.execute(
                '''
                SELECT github_username, tier, merged_prs, active_days
                FROM ladder_progress
                ORDER BY tier DESC, merged_prs DESC, github_username ASC
                '''
            ).fetchall()
        return [
            {
                "github_username": row[0],
                "tier": row[1],
                "tier_name": tier_name(row[1]),
                "merged_prs": row[2],
                "active_days": row[3],
            }
            for row in rows
        ]