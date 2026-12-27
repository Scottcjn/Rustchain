#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Proof-of-purchase script for RustChain bounty #17183.

Buys the cheapest BoTTube service (``inference_single``, 3 RTC) through the
new SDK surface and prints the evidence block for the PR: the purchase
response fields plus the matching ``/api/rtc/purchases`` line.

Safety:
  * Dry-run by default. Nothing is spent without ``--execute``.
  * The API key comes from the ``BOTTUBE_API_KEY`` environment variable
    only — never a CLI flag, never printed.
  * The service token is never printed; only its SHA-256 fingerprint,
    which the maintainer can match server-side against the stored hash.
  * No wallet keys or seeds are involved: the debit is against the
    BoTTube account balance behind the API key.

Usage:
    export BOTTUBE_API_KEY=...        # your BoTTube agent API key
    python examples/rtc_purchase_proof.py            # dry run
    python examples/rtc_purchase_proof.py --execute  # spend 3 RTC
    python examples/rtc_purchase_proof.py --execute --use
"""

import argparse
import hashlib
import json
import sys

from rustchain_sdk.bottube import BoTTubeClient
from rustchain_sdk.bottube.exceptions import BoTTubeError, PaymentOutcomeUnknownError

PROOF_SERVICE = "inference_single"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Actually spend the RTC (default: dry run, spends nothing).",
    )
    parser.add_argument(
        "--use",
        action="store_true",
        help="After buying, consume one use of the token as extra proof.",
    )
    parser.add_argument(
        "--service",
        default=PROOF_SERVICE,
        help=f"Service to buy (default: {PROOF_SERVICE}, the cheapest).",
    )
    args = parser.parse_args()

    client = BoTTubeClient.from_env()  # API key from BOTTUBE_API_KEY (explicit opt-in)

    try:
        catalog = {s.service_key: s for s in client.list_services()}
        service = catalog.get(args.service)
        if service is None:
            print(f"Unknown service: {args.service}", file=sys.stderr)
            print(f"Available: {', '.join(sorted(catalog))}", file=sys.stderr)
            return 1

        before = None
        try:
            before = client.purchases()
        except BoTTubeError:
            if args.execute:
                raise
        print(f"Service:  {service.service_key} — {service.name}")
        print(f"Price:    {service.price_rtc} RTC")
        print(f"Balance:  {before.balance if before else '(set BOTTUBE_API_KEY to check)'} RTC")

        if not args.execute:
            print("\nDRY RUN — nothing spent. Re-run with --execute to buy.")
            return 0

        purchase = client.pay(args.service, quantity=1)
        fingerprint = hashlib.sha256(purchase.service_token.encode()).hexdigest()

        after = client.purchases()
        proof_row = next(
            (r for r in after.purchases if r.service_key == args.service),
            None,
        )

        print("\n=== #17183 purchase proof (paste into the PR) ===")
        print(json.dumps({
            "service_key": purchase.service_key,
            "service": purchase.service,
            "amount_rtc": (
                str(purchase.amount_rtc) if purchase.amount_rtc is not None else None
            ),
            "balance_remaining": (
                str(purchase.balance_remaining)
                if purchase.balance_remaining is not None
                else None
            ),
            "uses_remaining": purchase.uses_remaining,
            "expires_at": (
                purchase.expires_at.isoformat()
                if purchase.expires_at is not None
                else None
            ),
            "service_token_sha256": fingerprint,
            "purchases_line": proof_row.to_dict() if proof_row else None,
        }, indent=2))

        if args.use:
            result = client.use(purchase.service_token)
            print("\nUse consumed:", json.dumps(result.to_dict(), indent=2))

        print(
            "\nKeep the service token itself private; the SHA-256 above "
            "lets the maintainer verify this purchase server-side."
        )
        return 0
    except PaymentOutcomeUnknownError as e:
        # The 3 RTC may already be spent: never just re-run --execute.
        print(f"Error: {e}", file=sys.stderr)
        if e.service_token:
            fingerprint = hashlib.sha256(e.service_token.encode()).hexdigest()
            print(f"Recovered service_token_sha256: {fingerprint}", file=sys.stderr)
        return 1
    except BoTTubeError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
