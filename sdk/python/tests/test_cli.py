# SPDX-License-Identifier: Apache-2.0
"""
Test suite for rustchain_sdk.cli using click.testing.CliRunner.
Fulfills Bounty #17181 on Scottcjn/rustchain-bounties for Scottcjn/Rustchain.
"""

import json
import unittest
from unittest.mock import AsyncMock, patch
from click.testing import CliRunner

from rustchain_sdk.cli import main


class TestRustChainCLI(unittest.TestCase):
    def setUp(self):
        self.runner = CliRunner()

    # ---------------------------------------------------------------------------
    # HELP INVOCATIONS
    # ---------------------------------------------------------------------------

    def test_cli_help(self):
        result = self.runner.invoke(main, ["--help"])
        self.assertEqual(result.exit_code, 0)
        self.assertIn("Usage:", result.output)
        self.assertIn("wallet", result.output)
        self.assertIn("node", result.output)
        self.assertIn("epoch", result.output)
        self.assertIn("miners", result.output)
        self.assertIn("attest", result.output)

    def test_wallet_group_help(self):
        result = self.runner.invoke(main, ["wallet", "--help"])
        self.assertEqual(result.exit_code, 0)
        self.assertIn("create", result.output)
        self.assertIn("balance", result.output)
        self.assertIn("send", result.output)

    def test_node_group_help(self):
        result = self.runner.invoke(main, ["node", "--help"])
        self.assertEqual(result.exit_code, 0)
        self.assertIn("status", result.output)

    def test_epoch_group_help(self):
        result = self.runner.invoke(main, ["epoch", "--help"])
        self.assertEqual(result.exit_code, 0)
        self.assertIn("info", result.output)

    def test_miners_group_help(self):
        result = self.runner.invoke(main, ["miners", "--help"])
        self.assertEqual(result.exit_code, 0)
        self.assertIn("list", result.output)

    def test_attest_help(self):
        result = self.runner.invoke(main, ["attest", "--help"])
        self.assertEqual(result.exit_code, 0)
        self.assertIn("--seed", result.output)
        self.assertIn("--json", result.output)

    # ---------------------------------------------------------------------------
    # WALLET CREATE
    # ---------------------------------------------------------------------------

    def test_wallet_create_success(self):
        result = self.runner.invoke(main, ["wallet", "create"])
        self.assertEqual(result.exit_code, 0)
        self.assertIn("Wallet created successfully", result.output)
        self.assertIn("RTC_CREATED_ADDR_456", result.output)

    def test_wallet_create_json(self):
        result = self.runner.invoke(main, ["wallet", "create", "--json"])
        self.assertEqual(result.exit_code, 0)
        data = json.loads(result.output)
        self.assertIsInstance(data, dict)
        self.assertIn("address", data)
        self.assertIn("seed_phrase", data)
        self.assertEqual(data["words"], 12)

    def test_wallet_create_invalid_words(self):
        result = self.runner.invoke(main, ["wallet", "create", "--words", "15"])
        self.assertNotEqual(result.exit_code, 0)

    # ---------------------------------------------------------------------------
    # WALLET BALANCE
    # ---------------------------------------------------------------------------

    @patch("rustchain_sdk.cli.asyncio.run")
    def test_wallet_balance_success(self, mock_async_run):
        result = self.runner.invoke(main, ["wallet", "balance", "RTC1234567890abcdef"])
        self.assertEqual(result.exit_code, 0)
        mock_async_run.assert_called_once()

    def test_wallet_balance_missing_arg(self):
        result = self.runner.invoke(main, ["wallet", "balance"])
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("Missing argument", result.output)

    # ---------------------------------------------------------------------------
    # WALLET SEND
    # ---------------------------------------------------------------------------

    @patch("rustchain_sdk.cli.asyncio.run")
    def test_wallet_send_success(self, mock_async_run):
        result = self.runner.invoke(
            main,
            [
                "wallet",
                "send",
                "RTC_FROM_123",
                "RTC_TO_456",
                "10.5",
                "--seed",
                "word1 word2 word3 word4 word5 word6 word7 word8 word9 word10 word11 word12",
            ],
        )
        self.assertEqual(result.exit_code, 0)
        mock_async_run.assert_called_once()

    def test_wallet_send_missing_args(self):
        result = self.runner.invoke(main, ["wallet", "send"])
        self.assertNotEqual(result.exit_code, 0)

    # ---------------------------------------------------------------------------
    # NODE STATUS
    # ---------------------------------------------------------------------------

    @patch("rustchain_sdk.cli.asyncio.run")
    def test_node_status_success(self, mock_async_run):
        result = self.runner.invoke(main, ["node", "status"])
        self.assertEqual(result.exit_code, 0)
        mock_async_run.assert_called_once()

    # ---------------------------------------------------------------------------
    # EPOCH INFO
    # ---------------------------------------------------------------------------

    @patch("rustchain_sdk.cli.asyncio.run")
    def test_epoch_info_success(self, mock_async_run):
        result = self.runner.invoke(main, ["epoch", "info"])
        self.assertEqual(result.exit_code, 0)
        mock_async_run.assert_called_once()

    # ---------------------------------------------------------------------------
    # MINERS LIST
    # ---------------------------------------------------------------------------

    @patch("rustchain_sdk.cli.asyncio.run")
    def test_miners_list_success(self, mock_async_run):
        result = self.runner.invoke(main, ["miners", "list"])
        self.assertEqual(result.exit_code, 0)
        mock_async_run.assert_called_once()

    # ---------------------------------------------------------------------------
    # ATTEST COMMAND
    # ---------------------------------------------------------------------------

    @patch("rustchain_sdk.cli.asyncio.run")
    def test_attest_success(self, mock_async_run):
        result = self.runner.invoke(
            main,
            [
                "attest",
                "RTC_WALLET_123",
                "--seed",
                "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu",
            ],
        )
        self.assertEqual(result.exit_code, 0)
        mock_async_run.assert_called_once()

    def test_attest_missing_arg(self):
        result = self.runner.invoke(main, ["attest"])
        self.assertNotEqual(result.exit_code, 0)


if __name__ == "__main__":
    unittest.main()
