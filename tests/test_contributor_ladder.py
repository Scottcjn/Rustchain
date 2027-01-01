# SPDX-License-Identifier: MIT
"""Tests for the RustChain Contributor Ladder (issue #343)."""

from concurrent.futures import ThreadPoolExecutor

import pytest

from contributor_ladder import (
    ARCHITECT,
    EXPLORER,
    FOREMAN,
    GUARDIAN,
    MINER,
    TIERS,
    UNRANKED,
    ContributorLadder,
    ContributorStats,
    bounty_cap_rtc,
    can_author_rip,
    can_vote,
    epoch_multiplier_eligible,
    evaluate_tier,
    qualifies_for_tier,
    tier_name,
)


@pytest.fixture
def ladder(tmp_path):
    return ContributorLadder(str(tmp_path / "ladder.db"))


# ---------------------------------------------------------------------------
# Tier evaluation
# ---------------------------------------------------------------------------


class TestEvaluateTier:
    def test_no_contributions_is_unranked(self):
        assert evaluate_tier(ContributorStats()) == UNRANKED

    def test_first_merged_pr_is_explorer(self):
        assert evaluate_tier(ContributorStats(merged_prs=1)) == EXPLORER

    def test_detailed_bug_report_alone_is_explorer(self):
        assert evaluate_tier(ContributorStats(detailed_bug_reports=1)) == EXPLORER

    def test_miner_requires_both_prs_and_tenure(self):
        assert evaluate_tier(ContributorStats(merged_prs=3, active_days=29)) == EXPLORER
        assert evaluate_tier(ContributorStats(merged_prs=2, active_days=30)) == EXPLORER
        assert evaluate_tier(ContributorStats(merged_prs=3, active_days=30)) == MINER

    def test_foreman_requires_prs_tenure_and_reviews(self):
        base = {"merged_prs": 10, "active_days": 90, "reviewed_prs": 3}
        assert evaluate_tier(ContributorStats(**base)) == FOREMAN
        assert evaluate_tier(ContributorStats(**{**base, "reviewed_prs": 2})) == MINER
        assert evaluate_tier(ContributorStats(**{**base, "active_days": 89})) == MINER
        assert evaluate_tier(ContributorStats(**{**base, "merged_prs": 9})) == MINER

    def test_architect_requires_six_months_and_major_contribution(self):
        assert evaluate_tier(
            ContributorStats(active_days=180, major_contribution=True)
        ) == ARCHITECT
        assert evaluate_tier(
            ContributorStats(active_days=179, major_contribution=True)
        ) == UNRANKED
        assert evaluate_tier(
            ContributorStats(active_days=365, major_contribution=False)
        ) == UNRANKED

    def test_guardian_fast_track_from_critical_vulnerability(self):
        assert evaluate_tier(ContributorStats(critical_vulnerability=True)) == GUARDIAN

    def test_leaderboard_example_tiers(self):
        # From the issue's leaderboard: 26 PRs since Feb 2026 (~10 months).
        assert evaluate_tier(
            ContributorStats(merged_prs=26, active_days=300, reviewed_prs=5)
        ) == FOREMAN
        # 20 PRs but no reviews yet → still Miner.
        assert evaluate_tier(
            ContributorStats(merged_prs=20, active_days=300, reviewed_prs=0)
        ) == MINER

    def test_qualifies_rejects_unknown_level(self):
        with pytest.raises(ValueError):
            qualifies_for_tier(99, ContributorStats())

    def test_negative_stats_rejected(self):
        with pytest.raises(ValueError):
            ContributorStats(merged_prs=-1)
        with pytest.raises(ValueError):
            ContributorStats(active_days=-5)

    def test_bool_is_not_a_valid_count(self):
        with pytest.raises(ValueError):
            ContributorStats(merged_prs=True)


# ---------------------------------------------------------------------------
# Rewards and governance
# ---------------------------------------------------------------------------


class TestTierRewards:
    def test_bonus_amounts_match_spec(self):
        assert [TIERS[level].bonus_rtc for level in range(1, 6)] == [5, 25, 100, 250, 500]

    def test_names_match_spec(self):
        assert [tier_name(level) for level in range(1, 6)] == [
            "Explorer", "Miner", "Foreman", "Architect", "Guardian"
        ]
        assert tier_name(UNRANKED) == "Unranked"

    def test_bounty_caps(self):
        assert bounty_cap_rtc(EXPLORER) == 10
        assert bounty_cap_rtc(MINER) == 50
        assert bounty_cap_rtc(FOREMAN) == 150
        assert bounty_cap_rtc(ARCHITECT) is None
        assert bounty_cap_rtc(GUARDIAN) is None
        assert bounty_cap_rtc(UNRANKED) == 5

    def test_voting_rights_foreman_and_up(self):
        assert not can_vote(MINER)
        assert can_vote(FOREMAN)
        assert can_vote(ARCHITECT)
        assert can_vote(GUARDIAN)

    def test_rip_authorship_architect_and_up(self):
        assert not can_author_rip(FOREMAN)
        assert can_author_rip(ARCHITECT)
        assert can_author_rip(GUARDIAN)

    def test_epoch_multiplier_architect_and_up(self):
        assert not epoch_multiplier_eligible(FOREMAN)
        assert epoch_multiplier_eligible(ARCHITECT)
        assert epoch_multiplier_eligible(GUARDIAN)


# ---------------------------------------------------------------------------
# Progress ledger: one-time bonuses
# ---------------------------------------------------------------------------


class TestLadderSync:
    def test_first_tier_up_pays_welcome_bonus(self, ladder):
        result = ladder.sync("alice", ContributorStats(merged_prs=1))
        assert result.previous_tier == UNRANKED
        assert result.tier == EXPLORER
        assert result.tier_name == "Explorer"
        assert result.leveled_up
        assert result.bonus_rtc == 5
        assert result.newly_owed_tiers == [EXPLORER]

    def test_resync_at_same_tier_pays_nothing(self, ladder):
        stats = ContributorStats(merged_prs=1)
        ladder.sync("alice", stats)
        result = ladder.sync("alice", stats)
        assert not result.leveled_up
        assert result.bonus_rtc == 0
        assert result.newly_owed_tiers == []

    def test_step_by_step_progression_pays_each_bonus_once(self, ladder):
        ladder.sync("alice", ContributorStats(merged_prs=1))
        result = ladder.sync("alice", ContributorStats(merged_prs=3, active_days=30))
        assert result.bonus_rtc == 25
        assert result.newly_owed_tiers == [MINER]
        result = ladder.sync(
            "alice", ContributorStats(merged_prs=10, active_days=90, reviewed_prs=3)
        )
        assert result.bonus_rtc == 100
        assert result.newly_owed_tiers == [FOREMAN]

    def test_tier_skip_pays_all_crossed_bonuses_once(self, ladder):
        result = ladder.sync(
            "alice", ContributorStats(merged_prs=10, active_days=90, reviewed_prs=3)
        )
        assert result.tier == FOREMAN
        assert result.bonus_rtc == 5 + 25 + 100
        assert result.newly_owed_tiers == [EXPLORER, MINER, FOREMAN]
        # Re-syncing at the same tier pays nothing.
        again = ladder.sync(
            "alice", ContributorStats(merged_prs=12, active_days=95, reviewed_prs=4)
        )
        assert again.bonus_rtc == 0

    def test_guardian_fast_track_owes_only_guardian_bonus(self, ladder):
        result = ladder.sync("bob", ContributorStats(critical_vulnerability=True))
        assert result.tier == GUARDIAN
        assert result.bonus_rtc == 500
        assert result.newly_owed_tiers == [GUARDIAN]

    def test_tier_never_demotes(self, ladder):
        ladder.sync("alice", ContributorStats(merged_prs=3, active_days=30))
        # Fresh stats window shows fewer PRs — cumulative rank is kept.
        result = ladder.sync("alice", ContributorStats(merged_prs=1))
        assert result.tier == MINER
        assert result.bonus_rtc == 0

    def test_unranked_sync_records_no_bonus(self, ladder):
        result = ladder.sync("alice", ContributorStats())
        assert result.tier == UNRANKED
        assert result.bonus_rtc == 0
        assert ladder.get_tier("alice") == UNRANKED

    def test_username_normalized(self, ladder):
        ladder.sync("@alice", ContributorStats(merged_prs=1))
        result = ladder.sync(" alice ", ContributorStats(merged_prs=1))
        assert result.username == "alice"
        assert result.bonus_rtc == 0
        assert ladder.get_tier("@alice") == EXPLORER

    def test_empty_username_rejected(self, ladder):
        with pytest.raises(ValueError):
            ladder.sync("  @ ", ContributorStats())

    def test_unknown_user_is_unranked(self, ladder):
        assert ladder.get_tier("ghost") == UNRANKED

    def test_progress_persists_across_instances(self, tmp_path):
        db = str(tmp_path / "ladder.db")
        ContributorLadder(db).sync("alice", ContributorStats(merged_prs=1))
        reopened = ContributorLadder(db)
        assert reopened.get_tier("alice") == EXPLORER
        assert reopened.sync("alice", ContributorStats(merged_prs=1)).bonus_rtc == 0

    def test_concurrent_syncs_pay_each_tier_once(self, ladder):
        """Concurrent syncs of one contributor serialize: each tier is paid once.

        Without `BEGIN IMMEDIATE` around the read+write, two syncs can both
        observe the pre-tier-up state and both pay the one-time bonus.
        """
        stats = ContributorStats(merged_prs=3, active_days=30)
        expected_bonus = TIERS[EXPLORER].bonus_rtc + TIERS[MINER].bonus_rtc

        with ThreadPoolExecutor(max_workers=25) as pool:
            futures = [pool.submit(ladder.sync, "alice", stats) for _ in range(25)]
            results = [future.result() for future in futures]
        paid = [result for result in results if result.newly_owed_tiers]
        assert len(paid) == 1, paid
        assert paid[0].bonus_rtc == expected_bonus
        assert paid[0].newly_owed_tiers == [EXPLORER, MINER]
        assert sum(result.bonus_rtc for result in results) == expected_bonus
        assert ladder.get_tier("alice") == MINER


# ---------------------------------------------------------------------------
# Bounty claim caps
# ---------------------------------------------------------------------------


class TestBountyClaims:
    def test_unranked_can_claim_small_first_bounty(self, ladder):
        assert ladder.can_claim_bounty("ghost", 5)
        assert not ladder.can_claim_bounty("ghost", 5.01)

    def test_explorer_cap(self, ladder):
        ladder.sync("alice", ContributorStats(merged_prs=1))
        assert ladder.can_claim_bounty("alice", 10)
        assert not ladder.can_claim_bounty("alice", 10.01)

    def test_miner_cap(self, ladder):
        ladder.sync("alice", ContributorStats(merged_prs=3, active_days=30))
        assert ladder.can_claim_bounty("alice", 50)
        assert not ladder.can_claim_bounty("alice", 51)

    def test_foreman_cap(self, ladder):
        ladder.sync(
            "alice", ContributorStats(merged_prs=10, active_days=90, reviewed_prs=3)
        )
        assert ladder.can_claim_bounty("alice", 150)
        assert not ladder.can_claim_bounty("alice", 151)

    def test_architect_unlimited(self, ladder):
        ladder.sync(
            "alice", ContributorStats(active_days=180, major_contribution=True)
        )
        assert ladder.can_claim_bounty("alice", 10_000)

    def test_non_positive_amount_rejected(self, ladder):
        with pytest.raises(ValueError):
            ladder.can_claim_bounty("alice", 0)
        with pytest.raises(ValueError):
            ladder.can_claim_bounty("alice", -5)


# ---------------------------------------------------------------------------
# Leaderboard
# ---------------------------------------------------------------------------


class TestLeaderboard:
    def test_empty_leaderboard(self, ladder):
        assert ladder.leaderboard() == []

    def test_sorted_by_tier_then_prs_then_name(self, ladder):
        ladder.sync("zeta", ContributorStats(merged_prs=3, active_days=30))
        ladder.sync("alpha", ContributorStats(merged_prs=5, active_days=30))
        ladder.sync("boss", ContributorStats(merged_prs=10, active_days=90, reviewed_prs=3))
        ladder.sync("newbie", ContributorStats(merged_prs=1))
        board = ladder.leaderboard()
        assert [entry["github_username"] for entry in board] == [
            "boss", "alpha", "zeta", "newbie"
        ]
        assert board[0]["tier_name"] == "Foreman"
        assert board[0]["merged_prs"] == 10
        assert board[0]["active_days"] == 90

    def test_tie_on_tier_and_prs_sorts_by_username(self, ladder):
        ladder.sync("bob", ContributorStats(merged_prs=1))
        ladder.sync("alice", ContributorStats(merged_prs=1))
        board = ladder.leaderboard()
        assert [entry["github_username"] for entry in board] == ["alice", "bob"]


# ---------------------------------------------------------------------------
# Review fixes: case-insensitive names, owed/paid ledger
# ---------------------------------------------------------------------------


class TestReviewFixes:
    def test_usernames_case_insensitive_no_double_bonus(self, ladder):
        stats = ContributorStats(merged_prs=1)
        assert ladder.sync("Alice", stats).bonus_rtc == 5
        assert ladder.sync("alice", stats).bonus_rtc == 0
        assert ladder.get_tier("ALICE") == EXPLORER
        assert len(ladder.leaderboard()) == 1
        assert ladder.leaderboard()[0]["github_username"] == "alice"

    def test_fast_track_does_not_owe_lower_tiers(self, ladder):
        result = ladder.sync("bob", ContributorStats(critical_vulnerability=True))
        assert result.newly_owed_tiers == [GUARDIAN]
        assert [b["tier"] for b in ladder.owed_bonuses()] == [GUARDIAN]

    def test_lower_tier_paid_once_earned_later(self, ladder):
        ladder.sync("bob", ContributorStats(critical_vulnerability=True))
        result = ladder.sync("bob", ContributorStats(critical_vulnerability=True, merged_prs=1))
        assert result.newly_owed_tiers == [EXPLORER]
        assert ladder.sync("bob", ContributorStats(merged_prs=1)).bonus_rtc == 0

    def test_bonuses_start_owed_and_need_transfer_ref(self, ladder):
        ladder.sync("Alice", ContributorStats(merged_prs=1))
        assert ladder.owed_bonuses() == [
            {"github_username": "alice", "tier": EXPLORER, "amount_rtc": 5}
        ]
        for bad in ("", "   ", None):
            with pytest.raises(ValueError):
                ladder.mark_bonus_paid("alice", EXPLORER, bad)
        assert len(ladder.owed_bonuses()) == 1

    def test_mark_paid_with_reference(self, ladder):
        ladder.sync("alice", ContributorStats(merged_prs=1))
        ladder.mark_bonus_paid("ALICE", EXPLORER, "tx-123")
        assert ladder.owed_bonuses() == []
        with pytest.raises(ValueError):
            ladder.mark_bonus_paid("alice", EXPLORER, "tx-456")
        with pytest.raises(ValueError):
            ladder.mark_bonus_paid("alice", MINER, "tx-789")
