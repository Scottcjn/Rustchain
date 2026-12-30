# SPDX-License-Identifier: MIT
"""``python -m catalog_provider`` entry point (see daemon.main)."""

import sys

from .daemon import main

if __name__ == "__main__":
    sys.exit(main())
