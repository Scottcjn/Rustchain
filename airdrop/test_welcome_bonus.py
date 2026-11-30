#!/usr/bin/env python3
"""
Tests for the RustChain Welcome Bonus Program (Issue #29).
"""

from __future__ import annotations

import unittest
from welcome_bonus_claim import calculate_bonus, process_claims, BONUS_RULES

class TestWelcomeBonus(unittest.TestCase):
    def test_calculate_bonus(self):
        self.assertEqual(calculate_bonus(["first_attestation"]), 10)
        self.assertEqual(calculate_bonus(["first_attestation", "real_hardware"]), 15)
        self.assertEqual(calculate_bonus(["first_pr", "first_bounty"]), 35)

    def test_process_claims(self):
        claims = process_claims()
        self.assertTrue(len(claims) >= 4)
        self.assertEqual(claims[0]["user"], "lequangsang01")
        self.assertEqual(claims[0]["amount"], 10)

if __name__ == "__main__":
    unittest.main()