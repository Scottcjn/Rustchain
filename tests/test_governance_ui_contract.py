from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
UI_INDEX = ROOT / "web" / "governance_ui" / "index.html"


class GovernanceUiContractTest(unittest.TestCase):
    def test_governance_ui_folder_uses_backend_api_contract(self):
        html = UI_INDEX.read_text(encoding="utf-8")

        self.assertIn("api('/api/governance/propose'", html)
        self.assertIn("api('/api/governance/vote'", html)
        self.assertIn("api('/api/governance/proposals'", html)
        self.assertIn("api('/api/governance/proposal/'", html)
        self.assertNotIn("api('/governance/'", html)

        self.assertIn("miner_id", html)
        self.assertIn("proposal_type", html)
        self.assertIn("timestamp:", html)
        self.assertIn("signature", html)

        self.assertIn('<option value="for">for</option>', html)
        self.assertIn('<option value="against">against</option>', html)
        self.assertIn('<option value="abstain">abstain</option>', html)
        self.assertNotIn('<option value="yes">yes</option>', html)
        self.assertNotIn('<option value="no">no</option>', html)

        # Bounty #50: the tally exposes the antiquity weight field.
        self.assertIn("p.votes_for", html)
        self.assertIn("p.votes_against", html)
        self.assertIn("p.votes_abstain", html)
        self.assertIn("v.weight", html)

        # Bounty #50: 10 RTC stake floor and 7-day lifecycle are documented.
        self.assertIn("10 RTC", html)
        self.assertIn("7 days", html)
        # G4 = 2.5x, G5 = 3.0x antiquity weights are documented on the page.
        self.assertIn("2.5x", html)
        self.assertIn("3.0x", html)

    def test_governance_page_uses_backend_api_contract(self):
        html = (ROOT / "web" / "governance.html").read_text(encoding="utf-8")

        self.assertIn("api('/api/governance/propose'", html)
        self.assertIn("api('/api/governance/vote'", html)
        self.assertIn("api('/api/governance/proposals'", html)
        self.assertNotIn("api('/governance/", html)

        self.assertIn("miner_id:", html)
        self.assertIn("proposal_type:", html)
        self.assertIn("timestamp,", html)
        self.assertIn("signature:", html)

        self.assertIn('<option value="for">for</option>', html)
        self.assertIn('<option value="against">against</option>', html)
        self.assertIn('<option value="abstain">abstain</option>', html)
        self.assertNotIn('<option value="yes">yes</option>', html)
        self.assertNotIn('<option value="no">no</option>', html)

        self.assertIn("p.proposed_by", html)
        self.assertIn("p.votes_for", html)
        self.assertIn("p.votes_against", html)
        self.assertIn("p.votes_abstain", html)


if __name__ == "__main__":
    unittest.main()
