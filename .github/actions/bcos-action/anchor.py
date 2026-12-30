#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""
BCOS v2 Action - submit the attestation to a RustChain node.

What the node accepts (node/bcos_routes.py):

  POST {node}/bcos/attest
      Stores the report. Authorised by EITHER an X-Admin-Key header OR an
      Ed25519 signature over the report's commitment string, sent with the
      signer's public key. The node recomputes the commitment from the report,
      so only a report from the real bcos_engine.py is accepted.

  POST {node}/api/v1/bcos/anchor
      Writes the stored certificate to the RustChain ledger. Admin key only.

So a repository outside the node operator's control can attest (with its own
Ed25519 key, input `signing-key`) but cannot anchor to the ledger. Ledger
anchoring is done by the node operator. `rtc-admin-key` exists for the
operator's own repositories only.

Without a signing key or an admin key this step does nothing and succeeds.
"""

import json
import logging
import os
import re
import sys
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

logger = logging.getLogger("bcos-action")

SEED_RE = re.compile(r"^[0-9a-fA-F]{64}$")
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def validate_node_url(node_url: str) -> str:
    """Keys and signed reports only go to https (or a local test node)."""
    url = (node_url or "").strip().rstrip("/")
    parsed = urlparse(url)
    if parsed.scheme == "https" and parsed.hostname:
        return url
    if parsed.scheme == "http" and parsed.hostname in LOCAL_HOSTS:
        return url
    raise ValueError("node-url must be https:// (http:// is allowed for localhost only)")


def load_report(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as handle:
        report = json.load(handle)
    if not isinstance(report, dict):
        raise ValueError("report file is not a JSON object")
    for key in ("cert_id", "commitment"):
        if not isinstance(report.get(key), str) or not report[key]:
            raise ValueError(f"report is missing {key}")
    return report


def is_engine_report(report: dict) -> bool:
    """Only bcos_engine.py reports carry a commitment the node can re-derive."""
    return bool(report.get("engine_version"))


def sign_commitment(commitment: str, seed_hex: str) -> tuple:
    """Return (signature_hex, signer_pubkey_hex) for an Ed25519 seed."""
    seed_hex = (seed_hex or "").strip()
    if not SEED_RE.match(seed_hex):
        raise ValueError("signing-key must be a 32-byte Ed25519 seed as 64 hex characters")
    from nacl.signing import SigningKey  # imported here: only needed when signing

    key = SigningKey(bytes.fromhex(seed_hex))
    signature = key.sign(commitment.encode()).signature.hex()
    return signature, key.verify_key.encode().hex()


def build_attest_payload(report: dict, seed_hex: str = "") -> dict:
    payload = {"report": report}
    if seed_hex:
        signature, pubkey = sign_commitment(report["commitment"], seed_hex)
        payload["signature"] = signature
        payload["signer_pubkey"] = pubkey
    return payload


def post_json(url: str, payload: dict, admin_key: str = "") -> tuple:
    """POST JSON. Returns (status, parsed body or {})."""
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if admin_key:
        headers["X-Admin-Key"] = admin_key
    req = Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    try:
        with urlopen(req, timeout=45) as response:  # noqa: S310 - url validated above
            status = response.status
            raw = response.read()
    except HTTPError as exc:
        status = exc.code
        raw = exc.read() if exc.fp else b""
    try:
        body = json.loads(raw.decode("utf-8")) if raw else {}
    except ValueError:
        body = {}
    return status, body if isinstance(body, dict) else {}


def run(env: dict, post=post_json) -> int:
    signing_key = env.get("BCOS_SIGNING_KEY", "").strip()
    admin_key = env.get("RTC_ADMIN_KEY", "").strip()
    report_path = env.get("REPORT_PATH", "").strip()

    if not signing_key and not admin_key:
        logger.info(
            "Attestation skipped: no signing-key configured. The scan report is "
            "still available as a workflow artifact."
        )
        return 0
    if not report_path or not os.path.isfile(report_path):
        logger.warning("Attestation skipped: no report file from the scan step.")
        return 0

    try:
        node_url = validate_node_url(env.get("INPUT_NODE_URL", "https://rustchain.org"))
        report = load_report(report_path)
        if not is_engine_report(report):
            logger.warning(
                "Attestation skipped: this report came from the built-in minimal "
                "scanner. The node only accepts reports from bcos_engine.py; set "
                "engine-ref or engine-path."
            )
            return 0
        payload = build_attest_payload(report, signing_key)
    except Exception as exc:  # noqa: BLE001 - never print key material
        logger.error("Attestation not sent: %s", exc)
        return 1

    cert_id = report["cert_id"]
    status, body = post(f"{node_url}/bcos/attest", payload, admin_key)
    if status == 200 and body.get("ok"):
        logger.info("Attested %s: %s", cert_id, body.get("verify_url", ""))
    elif status == 409:
        logger.info("Certificate %s is already attested.", cert_id)
    else:
        logger.error("Attestation rejected: HTTP %s %s", status, body.get("error", ""))
        return 1

    if not admin_key:
        logger.info(
            "Not anchored to the ledger: /api/v1/bcos/anchor is restricted to the "
            "node operator. The certificate is stored and verifiable."
        )
        return 0

    status, body = post(f"{node_url}/api/v1/bcos/anchor", {"cert_id": cert_id}, admin_key)
    if status == 200 and body.get("ok"):
        logger.info("Anchored %s: tx %s epoch %s", cert_id, body.get("tx_hash"), body.get("anchored_epoch"))
        return 0
    logger.error("Anchor rejected: HTTP %s %s", status, body.get("error", ""))
    return 1


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    return run(dict(os.environ))


if __name__ == "__main__":
    sys.exit(main())
