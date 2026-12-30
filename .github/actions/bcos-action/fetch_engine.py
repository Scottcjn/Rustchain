#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Fetch tools/bcos_engine.py from Scottcjn/Rustchain at a pinned commit.

The engine is executed by the action, so the ref must be a full 40-character
commit SHA (a branch or tag name could be moved to different code later).
An optional SHA-256 of the file can be supplied and is then enforced.

Environment:
  INPUT_ENGINE_REF     40-hex commit SHA (required)
  INPUT_ENGINE_SHA256  expected sha256 of bcos_engine.py (optional)
  BCOS_ENGINE_DEST     where to write the file (required)
"""

import hashlib
import os
import re
import sys
from pathlib import Path
from urllib.request import Request, urlopen

ENGINE_URL = "https://raw.githubusercontent.com/Scottcjn/Rustchain/{ref}/tools/bcos_engine.py"
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_ENGINE_BYTES = 2 * 1024 * 1024


def validate_ref(ref: str) -> str:
    ref = (ref or "").strip().lower()
    if not COMMIT_RE.match(ref):
        raise ValueError("engine-ref must be a full 40-character commit SHA")
    return ref


def validate_sha256(value: str) -> str:
    value = (value or "").strip().lower()
    if value and not SHA256_RE.match(value):
        raise ValueError("engine-sha256 must be 64 hex characters")
    return value


def check_digest(data: bytes, expected: str) -> str:
    actual = hashlib.sha256(data).hexdigest()
    if expected and actual != expected:
        raise ValueError(f"bcos_engine.py sha256 mismatch: expected {expected}, got {actual}")
    return actual


def download(ref: str) -> bytes:
    req = Request(ENGINE_URL.format(ref=ref), headers={"User-Agent": "bcos-action"})
    with urlopen(req, timeout=60) as response:  # noqa: S310 - fixed https host
        data = response.read(MAX_ENGINE_BYTES + 1)
    if len(data) > MAX_ENGINE_BYTES:
        raise ValueError("bcos_engine.py is larger than expected")
    return data


def main() -> int:
    try:
        ref = validate_ref(os.environ.get("INPUT_ENGINE_REF", ""))
        expected = validate_sha256(os.environ.get("INPUT_ENGINE_SHA256", ""))
        dest = os.environ.get("BCOS_ENGINE_DEST", "").strip()
        if not dest:
            raise ValueError("BCOS_ENGINE_DEST is not set")
        data = download(ref)
        digest = check_digest(data, expected)
        compile(data, "bcos_engine.py", "exec")
    except Exception as exc:  # noqa: BLE001 - report and fail the step
        print(f"::error::Could not fetch the BCOS engine: {exc}")
        return 1
    path = Path(dest)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    print(f"BCOS engine fetched at {ref} (sha256 {digest}) -> {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
