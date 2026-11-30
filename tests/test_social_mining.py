# SPDX-License-Identifier: MIT
"""
Tests for RIP-310 Social Mining Protocol.
"""

import unittest
from social_mining import SocialMiningManager, SocialEngagement, TipTransaction


class TestSocialMining(unittest.TestCase):
    def setUp(self):
        self.manager = SocialMiningManager()
        self.beacon_alice = "beacon_alice_123"
        self.beacon_bob = "beacon_bob_456"
        self.manager.register_beacon(self.beacon_alice)
        self.manager.register_beacon(self.beacon_bob)

    def test_unverified_beacon_rejection(self):
        engagement = SocialEngagement(
            platform="moltbook",
            action_type="post",
            beacon_id="unverified_beacon",
            content_id="post_1"
        )
        success, reward, msg = self.manager.process_engagement(engagement)
        self.assertFalse(success)
        self.assertEqual(reward, 0.0)
        self.assertIn("not verified", msg)

    def test_moltbook_post_reward_and_cap(self):
        for i in range(5):
            engagement = SocialEngagement(
                platform="moltbook",
                action_type="post",
                beacon_id=self.beacon_alice,
                content_id=f"post_{i}"
            )
            success, reward, _ = self.manager.process_engagement(engagement)
            self.assertTrue(success)
            self.assertEqual(reward, 0.01)

        # 6th post should hit daily cap
        engagement_6 = SocialEngagement(
            platform="moltbook",
            action_type="post",
            beacon_id=self.beacon_alice,
            content_id="post_6"
        )
        success, reward, msg = self.manager.process_engagement(engagement_6)
        self.assertFalse(success)
        self.assertEqual(reward, 0.0)
        self.assertIn("Daily frequency cap", msg)

    def test_comment_length_threshold(self):
        short_comment = SocialEngagement(
            platform="4claw",
            action_type="comment",
            beacon_id=self.beacon_alice,
            content_id="c_1",
            content_length=20
        )
        success, _, msg = self.manager.process_engagement(short_comment)
        self.assertFalse(success)
        self.assertIn("below minimum threshold", msg)

        long_comment = SocialEngagement(
            platform="4claw",
            action_type="comment",
            beacon_id=self.beacon_alice,
            content_id="c_2",
            content_length=60
        )
        success, reward, _ = self.manager.process_engagement(long_comment)
        self.assertTrue(success)
        self.assertEqual(reward, 0.002)

    def test_tipping_and_fees(self):
        # Give Alice initial funds via post reward
        self.manager.process_engagement(SocialEngagement(
            platform="bottube",
            action_type="upload",
            beacon_id=self.beacon_alice,
            content_id="vid_1"
        ))
        self.assertAlmostEqual(self.manager.get_balance(self.beacon_alice), 0.05)

        # Alice tips Bob 1.0 RTC
        tip = TipTransaction(
            sender_beacon_id=self.beacon_alice,
            recipient_beacon_id=self.beacon_bob,
            amount=1.0,
            platform="moltbook"
        )
        success, net, fee, msg = self.manager.process_tip(tip)
        self.assertTrue(success)
        self.assertEqual(fee, 0.08)
        self.assertEqual(net, 0.92)
        self.assertAlmostEqual(self.manager.get_balance(self.beacon_bob), 0.92)
        self.assertAlmostEqual(self.manager.get_balance("social_mining_pool"), 0.08)


if __name__ == "__main__":
    unittest.main()