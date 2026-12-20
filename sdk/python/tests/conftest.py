# SPDX-License-Identifier: MIT
"""Make ``rustchain_sdk`` importable when running ``pytest sdk/python/tests``
from the repository root without installing the package first."""

import sys
from pathlib import Path

_SDK_PYTHON_DIR = str(Path(__file__).resolve().parents[1])
if _SDK_PYTHON_DIR not in sys.path:
    sys.path.insert(0, _SDK_PYTHON_DIR)
