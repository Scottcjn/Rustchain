# SPDX-License-Identifier: MIT
"""Bounty #18 nonce-store import must degrade visibly, not silently.

The integrated node keeps running on the sqlite used_nonces path when the
attestation package is absent, but that degraded security setup must be visible
on stderr (a failed import must not look like a healthy one). Any unexpected
error while importing the nonce store is a real defect and must stop startup
rather than be swallowed by a broad ``except Exception``.
"""

import ast
import builtins
import io
import os
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

NODE_PATH = (
    Path(__file__).resolve().parents[1]
    / "node"
    / "rustchain_v2_integrated_v2.2.1_rip200.py"
)


def _nonce_import_block():
    """Compile only the module-level nonce-store try/except from the node."""
    tree = ast.parse(NODE_PATH.read_text(encoding="utf-8", errors="replace"))
    for node in tree.body:
        if not isinstance(node, ast.Try):
            continue
        names = {
            target.id
            for stmt in ast.walk(node)
            if isinstance(stmt, ast.Assign)
            for target in stmt.targets
            if isinstance(target, ast.Name)
        }
        if "_ATTEST_NONCE_STORE_OK" in names:
            return compile(ast.Module(body=[node], type_ignores=[]), str(NODE_PATH), "exec")
    raise AssertionError("nonce-store import block not found in integrated node")


class _BlockAttestationImport:
    def __init__(self, exc):
        self._exc = exc
        self._real_import = builtins.__import__

    def __call__(self, name, *args, **kwargs):
        if name == "attestation.nonce_store":
            raise self._exc
        return self._real_import(name, *args, **kwargs)


def _run_import_block(monkeypatch, exc):
    monkeypatch.setattr(builtins, "__import__", _BlockAttestationImport(exc))
    namespace = {"os": os, "sys": sys, "__file__": str(NODE_PATH)}
    stderr, stdout = io.StringIO(), io.StringIO()
    with redirect_stderr(stderr), redirect_stdout(stdout):
        # Execute only the AST-extracted import statement from a fixed repo
        # file; this is the unit under test, not user-controlled code.
        exec(_nonce_import_block(), namespace)  # nosec B102
    return namespace, stderr.getvalue(), stdout.getvalue()


def test_missing_nonce_module_sets_flag_false_and_warns_on_stderr(monkeypatch):
    namespace, stderr, _stdout = _run_import_block(
        monkeypatch, ImportError("No module named 'attestation.nonce_store'")
    )
    assert namespace["_ATTEST_NONCE_STORE_OK"] is False
    assert "[ATTEST/NONCE] WARNING" in stderr
    assert "falling back to sqlite used_nonces" in stderr


def test_unexpected_import_error_is_not_swallowed(monkeypatch):
    with pytest.raises(RuntimeError, match="boom"):
        _run_import_block(monkeypatch, RuntimeError("boom"))