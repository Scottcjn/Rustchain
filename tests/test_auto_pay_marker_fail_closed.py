#!/usr/bin/env python3
"""Regression tests for audit bounty #16471: RTC-AutoPay-Confirmed marker
fail-open in scripts/auto-pay.py.

`find_existing_payment_marker()` used to (a) treat an UNKEYED trusted marker
as paid for every payment key, and (b) treat a `:FAILED` marker (transfer
rejected by the VPS) as paid forever. The second made main() print "Payment
already processed or in progress ... Skipping." and exit 0 while the RTC
transfer for the current key never happened.

Rules now: an exact-key confirmation suppresses; `:FAILED`/`:MANUAL` never
suppress; a marker for a different key never suppresses; an UNKEYED legacy
confirmation still stops the automatic payment (with a warning), because the
node has no record of the new key and would pay a second time.
"""
import importlib.util
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS = os.path.join(_HERE, "..", "scripts")

def _load_module():
    spec = importlib.util.spec_from_file_location("auto_pay_under_test",
                                                  os.path.join(_SCRIPTS, "auto-pay.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class MarkerFailClosedTests(unittest.TestCase):
    def setUp(self):
        self.m = _load_module()
        self.owner = "Scottcjn"
        self.key = "abc123def456"

    def _c(self, login, body):
        return {"user": {"login": login}, "body": body}

    def test_unkeyed_legacy_marker_stops_automatic_payment(self):
        # A legacy confirmation means this PR was already paid once. The node
        # never saw today's key, so paying again would be a double payout.
        comments = [self._c("github-actions[bot]", "<!-- RTC-AutoPay-Confirmed -->")]
        self.assertEqual(self.m.find_existing_payment_marker(comments, self.owner, self.key),
                         self.m.LEGACY_PAID_MARKER)

    def test_unkeyed_failed_marker_does_not_stop_payment(self):
        comments = [self._c("github-actions[bot]", "<!-- RTC-AutoPay-Confirmed:FAILED -->")]
        self.assertEqual(self.m.find_existing_payment_marker(comments, self.owner, self.key), "")

    def test_failed_marker_does_not_suppress_retry(self):
        comments = [self._c("github-actions[bot]",
                            "<!-- RTC-AutoPay-Confirmed:FAILED payment_key=abc123def456 -->")]
        self.assertEqual(self.m.find_existing_payment_marker(comments, self.owner, self.key), "")

    def test_manual_marker_not_treated_as_paid(self):
        comments = [self._c("Scottcjn",
                            "<!-- RTC-AutoPay-Confirmed:MANUAL payment_key=abc123def456 -->")]
        self.assertEqual(self.m.find_existing_payment_marker(comments, self.owner, self.key), "")

    def test_foreign_key_marker_does_not_suppress(self):
        comments = [self._c("github-actions[bot]",
                            "<!-- RTC-AutoPay-Confirmed payment_key=zzz999 -->")]
        self.assertEqual(self.m.find_existing_payment_marker(comments, self.owner, self.key), "")

    def test_exact_key_paid_marker_still_suppresses(self):
        comments = [self._c("github-actions[bot]",
                            "<!-- RTC-AutoPay-Confirmed payment_key=abc123def456 pending_id=xyz -->")]
        self.assertEqual(self.m.find_existing_payment_marker(comments, self.owner, self.key),
                         "RTC-AutoPay-Confirmed")

    def test_untrusted_author_marker_never_suppresses(self):
        comments = [self._c("random-stranger",
                            "<!-- RTC-AutoPay-Confirmed payment_key=abc123def456 -->")]
        self.assertEqual(self.m.find_existing_payment_marker(comments, self.owner, self.key), "")

    def test_fresh_started_marker_still_blocks_race(self):
        import datetime
        now = datetime.datetime.now(datetime.timezone.utc)
        ts = (now - datetime.timedelta(minutes=1)).isoformat()
        comments = [self._c("github-actions[bot]",
                            f"<!-- RTC-AutoPay-Started payment_key=abc123def456 --> created_at={ts}")]
        # monkeypatch created_at into the comment dict shape the module reads
        comments[0]["created_at"] = ts
        self.assertEqual(self.m.find_existing_payment_marker(comments, self.owner, self.key),
                         "RTC-AutoPay-Started")


if __name__ == "__main__":
    unittest.main()
