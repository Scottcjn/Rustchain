import os
import sys

# Make the tools/ package importable as `import temporal_validation` from the
# tools/tests suite, and also keep repo root importable for `tools.x`.
TOOLS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO_ROOT = os.path.dirname(TOOLS_DIR)
for _p in (TOOLS_DIR, REPO_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)