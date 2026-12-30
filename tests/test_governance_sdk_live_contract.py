# SPDX-License-Identifier: MIT
"""The Python SDK's governance client against the node's real handlers.

Requests built and signed by ``rustchain_sdk`` are sent to the Flask app in
``node/rustchain_v2_integrated_v2.2.1_rip200.py`` (temp database, no network).
Nothing on the node side is mocked: the address check, the Ed25519 signature
check, the nonce table, the balance rule and the miner rule all run. If the
SDK and the node disagree about a route, a field name or the signed bytes,
these tests fail.
"""

import asyncio
import importlib.util
import json
import sqlite3
import sys
import time
from pathlib import Path

import pytest

httpx = pytest.importorskip("httpx")
pytest.importorskip("flask")
pytest.importorskip("nacl")
pytest.importorskip("cryptography")

ROOT = Path(__file__).resolve().parents[1]
NODE_DIR = ROOT / "node"
MODULE_PATH = NODE_DIR / "rustchain_v2_integrated_v2.2.1_rip200.py"
MODULE_NAME = "rustchain_integrated_governance_sdk_contract_test"
SDK_DIR = str(ROOT / "sdk" / "python")
if SDK_DIR not in sys.path:
    sys.path.insert(0, SDK_DIR)

from rustchain_sdk import GovernanceManager, RustChainClient, RustChainWallet  # noqa: E402
from rustchain_sdk.exceptions import GovernanceError  # noqa: E402

BASE_URL = "http://node.test"
WORDS = "abandon ability able about above absent absorb abstract absurd abuse access accident".split()
OTHER_WORDS = "zoo zone zero youth young you yellow year wrong write wrap worth".split()


@pytest.fixture(scope="module")
def node(tmp_path_factory):
    db_path = str(tmp_path_factory.mktemp("gov") / "governance.db")
    mp = pytest.MonkeyPatch()
    mp.setenv("RC_ADMIN_KEY", "test-admin-key-" + "0" * 32)
    mp.setenv("RUSTCHAIN_DB_PATH", db_path)
    mp.syspath_prepend(str(NODE_DIR))
    sys.modules.pop("payout_preflight", None)
    spec = importlib.util.spec_from_file_location(MODULE_NAME, MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[MODULE_NAME] = module
    spec.loader.exec_module(module)
    module.DB_PATH = db_path
    module.app.config["DB_PATH"] = db_path
    module.app.config["TESTING"] = True
    with sqlite3.connect(db_path) as conn:
        module._ensure_governance_tables(conn.cursor())
        conn.execute(
            "CREATE TABLE IF NOT EXISTS balances (miner_id TEXT PRIMARY KEY, amount_i64 INTEGER NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS miner_attest_recent (miner TEXT PRIMARY KEY, ts_ok INTEGER NOT NULL, "
            "device_family TEXT, device_arch TEXT, entropy_score REAL DEFAULT 0.0, "
            "fingerprint_passed INTEGER DEFAULT 0)"
        )
    yield module
    sys.modules.pop(MODULE_NAME, None)
    mp.undo()


@pytest.fixture()
def fresh(node):
    """Empty governance tables and a funded, attested G4 wallet for each test."""
    wallet = RustChainWallet.from_seed_phrase(WORDS)
    with sqlite3.connect(node.DB_PATH) as conn:
        for table in ("governance_votes", "governance_proposals", "governance_nonces",
                      "balances", "miner_attest_recent"):
            conn.execute(f"DELETE FROM {table}")  # noqa: S608 - fixed names
        conn.execute("DELETE FROM sqlite_sequence WHERE name='governance_proposals'")
        conn.execute("INSERT INTO balances (miner_id, amount_i64) VALUES (?, ?)", (wallet.address, 20_000_000))
        conn.execute(
            "INSERT INTO miner_attest_recent (miner, ts_ok, device_family, device_arch, fingerprint_passed) "
            "VALUES (?, ?, 'PowerPC', 'G4', 1)",
            (wallet.address, int(time.time())),
        )
    return wallet


def bridged_client(node, seen=None):
    """A real RustChainClient whose HTTP requests go to the Flask test client."""
    flask_client = node.app.test_client()

    def forward(request):
        if seen is not None:
            seen.append((request.method, request.url.path))
        response = flask_client.open(
            request.url.raw_path.decode(),
            method=request.method,
            data=request.content,
            headers={"Content-Type": request.headers.get("content-type", "application/json")},
        )
        return httpx.Response(
            response.status_code,
            content=response.get_data(),
            headers={"Content-Type": response.headers.get("Content-Type", "application/json")},
        )

    client = RustChainClient(base_url=BASE_URL, verify=False)
    client._client = httpx.AsyncClient(base_url=BASE_URL, transport=httpx.MockTransport(forward))
    return client


def run(coro):
    return asyncio.run(coro)


def test_propose_list_vote_show_round_trip(node, fresh):
    seen = []

    async def scenario():
        async with bridged_client(node, seen) as client:
            manager = GovernanceManager(client, fresh)
            proposal = await manager.propose("Lower the fee", "Set the transfer fee to zero for one epoch.")
            page = await manager.list_proposals()
            vote = await manager.vote(proposal["id"], "yes")
            detail = await manager.get_proposal(proposal["id"])
            return proposal, page, vote, detail

    proposal, page, vote, detail = run(scenario())

    assert seen == [
        ("POST", "/governance/propose"),
        ("GET", "/governance/proposals"),
        ("POST", "/governance/vote"),
        ("GET", f"/governance/proposal/{proposal['id']}"),
    ]
    assert proposal["wallet"] == fresh.address and proposal["status"] == "active"
    assert page["total"] == 1 and page["proposals"][0]["title"] == "Lower the fee"
    assert page["proposals"][0]["proposer_wallet"] == fresh.address
    # 20 RTC held by a fingerprint-verified G4: the node applies 2.5x.
    assert vote["vote"] == "yes" and vote["voter_wallet"] == fresh.address
    assert vote["base_balance_rtc"] == 20.0
    assert vote["antiquity_multiplier"] == 2.5 and vote["vote_weight"] == 50.0
    assert detail["proposal"]["description"] == "Set the transfer fee to zero for one epoch."
    assert detail["proposal"]["yes_weight"] == 50.0 and detail["proposal"]["no_weight"] == 0.0
    assert detail["votes_total"] == 1 and detail["votes"][0]["voter_wallet"] == fresh.address


def test_text_with_outer_whitespace_and_non_ascii_still_verifies(node, fresh):
    async def scenario():
        async with bridged_client(node) as client:
            return await GovernanceManager(client, fresh).propose("  Café görüşme  ", "\n Zażółć gęślą jaźń \t")

    proposal = run(scenario())
    assert proposal["title"] == "Café görüşme"
    assert proposal["description"] == "Zażółć gęślą jaźń"


def test_integer_nonce_is_signed_the_way_the_node_reads_it(node, fresh):
    async def scenario():
        async with bridged_client(node) as client:
            return await GovernanceManager(client, fresh).propose("Nonce", "Integer nonce", nonce=12345)

    assert run(scenario())["id"] >= 1


def test_node_rejections_surface_with_the_node_error_code(node, fresh):
    async def scenario():
        out = {}
        async with bridged_client(node) as client:
            manager = GovernanceManager(client, fresh)
            proposal = await manager.propose("First", "First proposal", nonce="n-1")
            for name, call in (
                ("replay", lambda: manager.propose("First", "First proposal", nonce="n-1")),
                ("missing", lambda: manager.vote(999, "yes")),
            ):
                with pytest.raises(GovernanceError) as err:
                    await call()
                out[name] = err.value
            await manager.vote(proposal["id"], "no")
            with pytest.raises(GovernanceError) as err:
                await manager.vote(proposal["id"], "yes")
            out["twice"] = err.value

            stranger = GovernanceManager(client, RustChainWallet.from_seed_phrase(OTHER_WORDS))
            with pytest.raises(GovernanceError) as err:
                await stranger.propose("Poor", "No balance")
            out["poor"] = err.value
            with pytest.raises(GovernanceError) as err:
                await stranger.vote(proposal["id"], "yes")
            out["not_miner"] = err.value
            out["detail"] = await manager.get_proposal(proposal["id"])
        return out

    out = run(scenario())
    codes = {k: v.details["response"].get("error") for k, v in out.items() if k != "detail"}
    statuses = {k: v.details["status_code"] for k, v in out.items() if k != "detail"}
    assert codes == {
        "replay": "nonce_already_used",
        "missing": "proposal_not_found",
        "twice": "already_voted",
        "poor": "insufficient_balance_to_propose",
        "not_miner": "inactive_miner",
    }
    assert statuses == {"replay": 409, "missing": 404, "twice": 409, "poor": 403, "not_miner": 403}
    assert "already_voted" in str(out["twice"]) and "inactive_miner" in str(out["not_miner"])
    # Only the one accepted vote counted.
    assert out["detail"]["votes_total"] == 1
    assert out["detail"]["proposal"]["no_weight"] == 50.0 and out["detail"]["proposal"]["yes_weight"] == 0.0


def test_a_request_changed_after_signing_is_refused(node, fresh):
    async def scenario():
        async with bridged_client(node) as client:
            manager = GovernanceManager(client, fresh)
            proposal = await manager.propose("Target", "Vote target")
            body = manager.sign_vote(proposal["id"], "no")
            body["vote"] = "yes"
            with pytest.raises(Exception) as err:
                await client.governance_vote(**body)
            detail = await manager.get_proposal(proposal["id"])
            return err.value, detail

    error, detail = run(scenario())
    assert error.status_code == 401 and error.response_body["error"] == "invalid_signature"
    assert detail["votes_total"] == 0


def test_cli_drives_the_same_routes(node, fresh, monkeypatch):
    pytest.importorskip("click")
    from click.testing import CliRunner
    import rustchain_sdk.cli as cli

    monkeypatch.setattr(cli, "RustChainClient", lambda base_url=None, **_kw: bridged_client(node))
    runner = CliRunner()
    seed = " ".join(WORDS)

    created = runner.invoke(cli.main, ["governance", "propose", "CLI title", "CLI description", "--seed", seed, "--json"])
    assert created.exit_code == 0, created.output
    proposal_id = json.loads(created.output)["id"]

    listed = runner.invoke(cli.main, ["governance", "list"])
    assert listed.exit_code == 0 and f"#{proposal_id}" in listed.output and "CLI title" in listed.output

    signed = runner.invoke(cli.main, ["governance", "vote", str(proposal_id), "no", "--seed", seed, "--sign-only"])
    assert signed.exit_code == 0, signed.output
    assert set(json.loads(signed.output)) == {"proposal_id", "wallet", "vote", "nonce", "signature", "public_key"}
    assert node.app.test_client().get(f"/governance/proposal/{proposal_id}").get_json()["votes_total"] == 0

    voted = runner.invoke(cli.main, ["governance", "vote", str(proposal_id), "yes"], env={"RUSTCHAIN_SEED_PHRASE": seed})
    assert voted.exit_code == 0, voted.output
    assert "50.0" in voted.output

    again = runner.invoke(cli.main, ["governance", "vote", str(proposal_id), "yes", "--seed", seed])
    assert again.exit_code == 1 and "already_voted" in again.output

    shown = runner.invoke(cli.main, ["governance", "show", str(proposal_id), "--json"])
    assert shown.exit_code == 0
    assert json.loads(shown.output)["proposal"]["yes_weight"] == 50.0
    assert seed not in created.output + listed.output + voted.output + again.output + shown.output
