#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Run the real Rustchain BCOS v2 engine and expose GitHub Action outputs."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

VALID_TIERS = {"L0", "L1", "L2"}


def load_engine(engine_path: str):
    path = Path(engine_path)
    if not path.is_file():
        raise RuntimeError(f"BCOS engine not found at {path}")
    spec = importlib.util.spec_from_file_location("bcos_engine", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load BCOS engine from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if not hasattr(module, "BCOSEngine"):
        raise RuntimeError("bcos_engine.py does not expose BCOSEngine")
    return module


def write_outputs(outputs: dict[str, str]) -> None:
    output_file = os.environ.get("GITHUB_OUTPUT")
    if not output_file:
        for key, value in outputs.items():
            print(f"{key}={value}")
        return

    with open(output_file, "a", encoding="utf-8") as handle:
        for key, value in outputs.items():
            if "\n" in value or "\r" in value:
                raise ValueError(f"output {key} must be a single line")
            handle.write(f"{key}={value}\n")


def main() -> int:
    tier = os.environ.get("INPUT_TIER", "L1").strip().upper()
    if tier not in VALID_TIERS:
        print(f"::error::tier must be one of L0, L1, L2; got {tier!r}")
        return 2

    reviewer = os.environ.get("INPUT_REVIEWER", "").strip()
    repo_path = os.environ.get("INPUT_PATH", ".").strip() or "."
    engine_path = os.environ.get("BCOS_ENGINE_PATH", "")
    if not engine_path:
        print("::error::BCOS_ENGINE_PATH is not set")
        return 2

    engine = load_engine(engine_path)
    report = engine.BCOSEngine(
        repo_path=repo_path,
        tier=tier,
        reviewer=reviewer,
        commit_sha=os.environ.get("GITHUB_SHA", ""),
    ).run_all()

    required = ("trust_score", "cert_id", "tier_met", "commitment")
    missing = [key for key in required if key not in report]
    if missing:
        print(f"::error::engine report is missing fields: {', '.join(missing)}")
        return 2

    report_path = Path(os.environ.get("RUNNER_TEMP", ".")) / "bcos-report.json"
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    outputs = {
        "trust_score": str(report["trust_score"]),
        "cert_id": str(report["cert_id"]),
        "tier_met": "true" if report["tier_met"] else "false",
        "commitment": str(report["commitment"]),
        "report_path": str(report_path),
    }
    write_outputs(outputs)

    print(f"BCOS tier={tier} score={report['trust_score']}/100 "
          f"tier_met={outputs['tier_met']} cert_id={report['cert_id']}")
    print(f"Engine: {engine_path}")
    print(f"Report: {report_path}")
    for key, value in report.get("score_breakdown", {}).items():
        print(f"  {key}: {value}")

    return 0 if report["tier_met"] else 1


if __name__ == "__main__":
    sys.exit(main())
