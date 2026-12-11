#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Every /p2p/gossip sender must authenticate, without the raw secret.

The receiving endpoint requires P2P transport auth. If a sender is added
without it, `broadcast()` fan-out 401s and inter-node gossip stops. CI cannot
catch that, since it needs two live nodes, so the invariant is pinned here.

Senders must build headers with `_gossip_post_headers()` (HMAC request
signature, X-P2P-Sig) and must not put P2P_SECRET into a header literal:
the raw secret on the wire is what the signing replaced. The legacy
X-P2P-Key is only added inside p2p_auth_headers() behind
RC_P2P_SEND_LEGACY_KEY.

Context: Scottcjn/Rustchain#8190 proposed enforcement on the receiver while
`_send_to_peer()` still sent no header.
"""
import ast
import os
import unittest

GOSSIP = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "node", "rustchain_p2p_gossip.py",
)


def _mentions_gossip_path(node):
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and "/p2p/gossip" in str(sub.value):
            return True
    return False


def _gossip_senders(tree):
    """requests.post(...) calls inside functions that build a /p2p/gossip URL.

    The URL may be passed inline (f"{peer}/p2p/gossip") or via a local
    variable, since the signer needs the same URL as the request.
    """
    found = []
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not _mentions_gossip_path(fn):
            continue
        for node in ast.walk(fn):
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "post"):
                found.append(node)
    return found


class TestGossipSendersAuthenticate(unittest.TestCase):

    def setUp(self):
        with open(GOSSIP, "r") as fh:
            self.src = fh.read()
        self.tree = ast.parse(self.src)

    def test_every_gossip_post_signs_without_raw_secret(self):
        senders = _gossip_senders(self.tree)
        self.assertGreater(len(senders), 0, "found no /p2p/gossip senders to check")

        missing = []
        for call in senders:
            kw = {k.arg for k in call.keywords if k.arg}
            if "headers" not in kw:
                missing.append(call.lineno)
                continue
            headers = next(k.value for k in call.keywords if k.arg == "headers")
            text = ast.dump(headers)
            if "_gossip_post_headers" not in text or "P2P_SECRET" in text:
                missing.append(call.lineno)

        self.assertEqual(
            missing, [],
            "these /p2p/gossip senders do not sign with _gossip_post_headers() "
            f"or put the raw P2P_SECRET in a header: lines {missing}",
        )

if __name__ == "__main__":
    unittest.main(verbosity=2)
