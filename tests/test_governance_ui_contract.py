from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
NODE = ROOT / "node" / "rustchain_v2_integrated_v2.2.1_rip200.py"


class GovernanceUiContractTest(unittest.TestCase):
    """web/governance.html is served by the node at /governance/ui, so it must
    call the routes that node serves and send the fields those handlers read."""

    def setUp(self):
        self.html = (ROOT / "web" / "governance.html").read_text(encoding="utf-8")
        self.node = NODE.read_text(encoding="utf-8")

    def test_page_calls_routes_the_node_registers(self):
        for route in ("/governance/propose", "/governance/vote", "/governance/proposals"):
            self.assertIn(f"@app.route('{route}'", self.node)
            self.assertIn(f"api('{route}'", self.html)
        # /api/governance/* comes from a blueprint the node does not register.
        self.assertNotIn("/api/governance/", self.html)
        self.assertNotIn("register_blueprint(create_governance_blueprint", self.node)

    def test_page_sends_the_fields_the_handlers_read(self):
        self.assertIn(
            "const PROPOSE_FIELDS = ['wallet', 'title', 'description', 'nonce', 'signature', 'public_key'];",
            self.html,
        )
        self.assertIn(
            "const VOTE_FIELDS = ['proposal_id', 'wallet', 'vote', 'nonce', 'signature', 'public_key'];",
            self.html,
        )
        for field in ("wallet", "title", "description", "nonce", "proposal_id", "vote"):
            self.assertIn(f"data.get('{field}'", self.node)
        for stale in ("miner_id", "proposal_type", "timestamp", "abstain"):
            self.assertNotIn(stale, self.html)

    def test_page_reads_the_list_fields_the_node_returns(self):
        for field in ("proposer_wallet", "description_preview", "yes_weight", "no_weight"):
            self.assertIn(f'"{field}"', self.node)
            self.assertIn(f"p.{field}", self.html)

    def test_page_asks_for_no_secret(self):
        lowered = self.html.lower()
        for word in ("admin", "x-admin-key", "private key hex", 'type="password"'):
            self.assertNotIn(word, lowered)
        # The seed phrase is mentioned only to say the page never asks for it.
        self.assertNotIn('id="seed', lowered)


if __name__ == "__main__":
    unittest.main()
