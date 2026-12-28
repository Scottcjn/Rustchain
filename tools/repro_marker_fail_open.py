#!/usr/bin/env python3
"""Repro for audit bounty #16471: RTC-AutoPay-Confirmed marker fail-open.

`find_existing_payment_marker()` in scripts/auto-pay.py treats ANY trusted
comment carrying the marker string as "already paid" when the comment has no
`payment_key=` text at all, and also treats a previous run's FAILED marker
(`RTC-AutoPay-Confirmed:FAILED payment_key=...`) as already-paid. Either way
`main()` prints "Payment already processed or in progress ... Skipping." and
exits 0 while the transfer for THIS payment key never happened.
"""
import importlib.util
import sys

spec = importlib.util.spec_from_file_location("auto_pay", r"scripts\auto-pay.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

OWNER = "Scottcjn"
KEY = "abc123def456"


def c(login, body):
    return {"user": {"login": login}, "body": body}


def main():
    failures = []

    # Case 1: stale UNKEYED trusted marker from an old-format run suppresses
    # a payment that has no marker at all.
    unkeyed = [c("github-actions[bot]", "<!-- RTC-AutoPay-Confirmed -->")]
    got = m.find_existing_payment_marker(unkeyed, OWNER, KEY)
    print(f"case1 unkeyed marker -> {got!r} (want: '')")
    if got:
        failures.append("case1: unkeyed marker suppressed a live payment")

    # Case 2: previous run wrote RTC-AutoPay-Confirmed:FAILED -> the failed
    # transfer is treated as paid forever; no retry, green exit.
    failed = [c("github-actions[bot]",
                "<!-- RTC-AutoPay-Confirmed:FAILED payment_key=abc123def456 -->")]
    got = m.find_existing_payment_marker(failed, OWNER, KEY)
    print(f"case2 FAILED marker -> {got!r} (want: '')")
    if got:
        failures.append("case2: FAILED marker suppressed retry of unpaid transfer")

    # Case 3: exact-key paid marker MUST still suppress (idempotency).
    paid = [c("github-actions[bot]",
              "<!-- RTC-AutoPay-Confirmed payment_key=abc123def456 pending_id=xyz -->")]
    got = m.find_existing_payment_marker(paid, OWNER, KEY)
    print(f"case3 exact-key paid marker -> {got!r} (want: 'RTC-AutoPay-Confirmed')")
    if got != "RTC-AutoPay-Confirmed":
        failures.append("case3: exact-key idempotency marker no longer suppresses")

    # Case 4: marker bound to a DIFFERENT payment key must not suppress.
    other = [c("github-actions[bot]",
               "<!-- RTC-AutoPay-Confirmed payment_key=zzz999 -->")]
    got = m.find_existing_payment_marker(other, OWNER, KEY)
    print(f"case4 other-key marker -> {got!r} (want: '')")
    if got:
        failures.append("case4: foreign-key marker suppressed this payment")

    if failures:
        print("\nREPRO FAILED (bug reproduced as expected on unpatched main):")
        for f in failures:
            print("  -", f)
        sys.exit(2)
    print("\nREPRO PASSED: no fail-open suppression")
    sys.exit(0)


if __name__ == "__main__":
    main()