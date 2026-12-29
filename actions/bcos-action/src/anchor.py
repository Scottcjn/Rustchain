#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Submit a BCOS report to RustChain and anchor it, when explicitly authorized.

RustChain exposes:
  POST {node}/bcos/attest          (admin key OR Ed25519-signed report)
  POST {node}/api/v1/bcos/anchor   (X-Admin-Key required)

There is no public unauthenticated anchor endpoint. This script therefore
fails closed: without RTC_ADMIN_KEY it exits successfully after explaining
that no attestation was submitted. It never prints a success message unless
the node returns a real cert_id and tx_hash.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path


def post_json(url: str, payload: dict, admin_key: str) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Admin-Key": admin_key,
            "User-Agent": "bcos-action",
        },
    )
    with urllib.request.urlopen(request, timeout=45) as response:
        return json.loads(response.read().decode("utf-8"))


def main() -> int:
    node_url = os.environ.get("INPUT_NODE_URL", "https://rustchain.org").strip().rstrip("/")
    admin_key = os.environ.get("RTC_ADMIN_KEY", "").strip()
    report_path = os.environ.get("REPORT_PATH", "").strip()

    if not admin_key:
        print(
            "Anchoring skipped: no RTC_ADMIN_KEY configured. "
            "RustChain has no public unauthenticated BCOS anchor endpoint. "
            "No attestation was submitted and no transaction was created."
        )
        return 0
    if not report_path or not Path(report_path).is_file():
        print("::error::REPORT_PATH is missing; cannot attest")
        return 2

    report = json.loads(Path(report_path).read_text(encoding="utf-8"))
    if not report.get("cert_id") or not report.get("commitment"):
        print("::error::engine report has no cert_id/commitment")
        return 2

    cert_id = str(report["cert_id"])
    try:
        try:
            attested = post_json(f"{node_url}/bcos/attest", {"report": report}, admin_key)
            cert_id = str(attested["cert_id"])
            print(f"Attestation accepted: cert_id={cert_id}")
            print(f"Verify URL: {attested.get('verify_url', 'not returned')}")
        except urllib.error.HTTPError as error:
            if error.code != 409:
                raise
            # The node makes cert_id immutable; a duplicate means the report is
            # already registered, so anchoring can still proceed.
            print(f"Attestation already registered: cert_id={cert_id}")

        anchored = post_json(
            f"{node_url}/api/v1/bcos/anchor",
            {"cert_id": cert_id},
            admin_key,
        )
        if anchored.get("ok") and anchored.get("tx_hash"):
            print(f"Anchored on RustChain: tx_hash={anchored['tx_hash']} "
                  f"epoch={anchored.get('anchored_epoch')} "
                  f"amount_rtc={anchored.get('amount_rtc')}")
            return 0
        print(f"::error::anchor response did not include a tx_hash: {anchored}")
        return 1
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")[:500]
        print(f"::error::RustChain request failed: HTTP {error.code}: {detail}")
        return 1
    except Exception as error:
        print(f"::error::RustChain request failed: {error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
