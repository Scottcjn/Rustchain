# SPDX-License-Identifier: MIT
"""Regression: `epoch`/`node` group options must reach their subcommands.

On main, `rustchain epoch --node http://127.0.0.1:1 info` parsed the group
`--node` and then silently discarded it: `epoch info` (the form the README
documents) kept its own default (`https://rustchain.org`), so a group flag
that the CLI's own `--help` advertises did nothing with no error and no
warning. Same for `node --node X status` and the `--json` flag on both
groups.
"""

from click.testing import CliRunner

import rustchain_sdk.cli as cli


def _capture():
    captured = {}

    async def fake(node, as_json):
        captured["node"] = node
        captured["as_json"] = as_json

    return captured, fake


def test_epoch_info_group_node_option_is_forwarded(monkeypatch):
    captured, fake = _capture()
    monkeypatch.setattr(cli, "_epoch_info", fake)
    runner = CliRunner()
    result = runner.invoke(cli.main, ["epoch", "--node", "http://127.0.0.1:1", "info"])
    assert result.exit_code == 0, result.output
    assert captured["node"] == "http://127.0.0.1:1"


def test_epoch_info_command_node_option_wins(monkeypatch):
    captured, fake = _capture()
    monkeypatch.setattr(cli, "_epoch_info", fake)
    runner = CliRunner()
    result = runner.invoke(
        cli.main,
        ["epoch", "--node", "http://127.0.0.1:1", "info", "--node", "http://127.0.0.1:2"],
    )
    assert result.exit_code == 0, result.output
    assert captured["node"] == "http://127.0.0.1:2"


def test_epoch_info_group_json_flag_is_forwarded(monkeypatch):
    captured, fake = _capture()
    monkeypatch.setattr(cli, "_epoch_info", fake)
    runner = CliRunner()
    result = runner.invoke(cli.main, ["epoch", "--json", "info"])
    assert result.exit_code == 0, result.output
    assert captured["as_json"] is True


def test_epoch_bare_group_node_still_works(monkeypatch):
    captured, fake = _capture()
    monkeypatch.setattr(cli, "_epoch_info", fake)
    runner = CliRunner()
    result = runner.invoke(cli.main, ["epoch", "--node", "http://127.0.0.1:5"])
    assert result.exit_code == 0, result.output
    assert captured["node"] == "http://127.0.0.1:5"


def test_node_status_group_node_option_is_forwarded(monkeypatch):
    captured, fake = _capture()
    monkeypatch.setattr(cli, "_node_status", fake)
    runner = CliRunner()
    result = runner.invoke(cli.main, ["node", "--node", "http://127.0.0.1:4", "status"])
    assert result.exit_code == 0, result.output
    assert captured["node"] == "http://127.0.0.1:4"


def test_node_status_command_node_option_wins(monkeypatch):
    captured, fake = _capture()
    monkeypatch.setattr(cli, "_node_status", fake)
    runner = CliRunner()
    result = runner.invoke(
        cli.main,
        ["node", "--node", "http://127.0.0.1:3", "status", "--node", "http://127.0.0.1:4"],
    )
    assert result.exit_code == 0, result.output
    assert captured["node"] == "http://127.0.0.1:4"


def test_node_status_group_json_flag_is_forwarded(monkeypatch):
    captured, fake = _capture()
    monkeypatch.setattr(cli, "_node_status", fake)
    runner = CliRunner()
    result = runner.invoke(cli.main, ["node", "--json", "status"])
    assert result.exit_code == 0, result.output
    assert captured["as_json"] is True