#!/usr/bin/env python3
"""Export the vintage CPU architecture tables from cpu_vintage_architectures.py
into a JSON fixture consumed by web/museum/index.html (Hardware Museum, Phase 1).

Data is read directly from the repo module -- no hardware facts are invented.
Run from the repository root:
    python tools/export_vintage_architectures_json.py            # rewrite the fixture
    python tools/export_vintage_architectures_json.py -o out.json  # write elsewhere
"""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import cpu_vintage_architectures as m  # noqa: E402

TABLES = [
    ("VINTAGE_INTEL_X86", "Vintage Intel x86"),
    ("ODDBALL_X86_VENDORS", "Oddball x86 vendors"),
    ("VINTAGE_AMD_X86", "Vintage AMD x86"),
    ("MOTOROLA_68K", "Motorola 68K"),
    ("POWERPC_AMIGA", "PowerPC Amiga"),
    ("RISC_WORKSTATIONS", "RISC workstations"),
]


def vendor_of(arch_key: str) -> str:
    return arch_key.split("_")[0]


REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DEFAULT_OUTPUT = os.path.join(REPO_ROOT, "web", "museum", "vintage_architectures.json")


def build_payload() -> dict:
    rows = []
    for table_name, family in TABLES:
        table = getattr(m, table_name)
        for arch_key, info in table.items():
            years = info["years"]
            rows.append(
                {
                    "arch": arch_key,
                    "vendor": vendor_of(arch_key),
                    "family": family,
                    "year": years[0],
                    "year_end": years[1],
                    "multiplier": float(info["base_multiplier"]),
                    "description": info["description"],
                }
            )

    rows.sort(key=lambda r: (-r["multiplier"], r["year"], r["arch"]))

    return {
        "source": "cpu_vintage_architectures.py (tables: VINTAGE_INTEL_X86, ODDBALL_X86_VENDORS, "
        "VINTAGE_AMD_X86, MOTOROLA_68K, POWERPC_AMIGA, RISC_WORKSTATIONS)",
        "count": len(rows),
        "architectures": rows,
    }


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "-o",
        "--output",
        default=DEFAULT_OUTPUT,
        help="Where to write the JSON (default: web/museum/vintage_architectures.json)",
    )
    args = parser.parse_args(argv)

    payload = build_payload()
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(f"wrote {payload['count']} rows to {args.output}")


if __name__ == "__main__":
    main()
