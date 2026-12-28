"""
RustChain CLI
Command-line interface for the RustChain Python SDK.

Usage:
    rustchain wallet create
    rustchain wallet balance <address>
    rustchain wallet send <from> <to> <amount>
    rustchain node status
    rustchain epoch info
    rustchain miners list
    rustchain attest <wallet_address>
"""

import asyncio
import hashlib
import sys
import json
from typing import Optional

import click

from .client import DEFAULT_NODE_URL, RustChainClient
from .wallet import RustChainWallet
from . import __version__
from .exceptions import RustChainError, TransferResultUnknownError
from . import vanity
from .vanity import (
    bind_agent,
    format_vanity_address,
    hardware_fingerprint,
    mine_vanity_prefix,
    validate_agent_name,
)


@click.group()
@click.version_option(version=__version__, prog_name="rustchain")
def main():
    """
    RustChain CLI — Interact with the RustChain blockchain.

    Install:  pip install rustchain

    Quick Start:
        rustchain wallet create
        rustchain wallet balance RTC1a...
        rustchain node status
    """
    pass


# ─────────────────────────────────────────────────────────────────
# Wallet Commands
# ─────────────────────────────────────────────────────────────────

@main.group(name="wallet")
def wallet_group():
    """Wallet management commands."""
    pass


@wallet_group.command(name="create")
@click.option(
    "--words",
    type=int,
    default=12,
    help="Number of seed words: 12 or 24.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Output as JSON.",
)
def wallet_create(words: int, as_json: bool):
    """Create a new RustChain wallet with BIP39 seed phrase."""
    try:
        if words not in (12, 24):
            raise ValueError("Number of seed words must be 12 or 24")
        strength = 128 if words == 12 else 256
        wallet = RustChainWallet.create(strength=strength)
        if as_json:
            click.echo(json.dumps(wallet.export(), indent=2))
        else:
            click.echo(f"✅  Wallet created successfully!")
            click.echo(f"   Address:      {wallet.address}")
            click.echo(f"   Public Key:   {wallet.public_key_hex}")
            click.echo(f"   Seed Phrase ({len(wallet.seed_phrase)} words):")
            for i in range(0, len(wallet.seed_phrase), 4):
                click.echo("   " + " ".join(wallet.seed_phrase[i : i + 4]))
            click.echo()
            click.echo("⚠️  SAVE YOUR SEED PHRASE! It cannot be recovered.")
    except Exception as e:
        click.echo(f"❌  Error creating wallet: {e}", err=True)
        sys.exit(1)


@wallet_group.command(name="balance")
@click.argument("address")
@click.option(
    "--node",
    default=DEFAULT_NODE_URL,
    help="RustChain node URL.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Output as JSON.",
)
def wallet_balance(address: str, node: str, as_json: bool):
    """Check the balance of a wallet address."""
    asyncio.run(_wallet_balance(address, node, as_json))


async def _wallet_balance(address: str, node: str, as_json: bool):
    try:
        async with RustChainClient(base_url=node) as client:
            result = await client.get_balance(address)
            if as_json:
                click.echo(json.dumps(result, indent=2))
            else:
                # Canonical field is amount_rtc; legacy alias is balance; amount_i64 fallback
                balance = result.get("amount_rtc")
                if balance is None:
                    balance = result.get("balance")
                if balance is None and "amount_i64" in result:
                    balance = result["amount_i64"] / 1_000_000

                nonce = result.get("nonce")
                click.echo(f"Address:  {address}")
                if balance is not None:
                    click.echo(f"Balance:  {balance} RTC")
                else:
                    click.echo("Balance:  unavailable")

                if nonce is not None:
                    click.echo(f"Nonce:    {nonce}")
                else:
                    click.echo("Nonce:    unavailable")
    except RustChainError as e:
        click.echo(f"❌  Error: {e}", err=True)
        sys.exit(1)


@wallet_group.command(name="send")
@click.argument("from_address")
@click.argument("to_address")
@click.argument("amount", type=str)
@click.option(
    "--fee",
    type=str,
    default="0",
    help="Transaction fee (RTC; up to 6 decimals).",
)
@click.option(
    "--seed",
    "seed_phrase",
    required=True,
    help="Seed phrase of sender wallet (space-separated words).",
)
@click.option(
    "--node",
    default=DEFAULT_NODE_URL,
    help="RustChain node URL.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Output as JSON.",
)
def wallet_send(
    from_address: str,
    to_address: str,
    amount: str,
    fee: str,
    seed_phrase: str,
    node: str,
    as_json: bool,
):
    """Send RTC from one wallet to another.

    Exit codes: 0 = submitted, 1 = failed/rejected (safe to fix and
    retry), 3 = result unknown -- the transfer may have been accepted,
    so check the sender balance before retrying; never auto-retry on 3.
    """
    words = seed_phrase.split()
    asyncio.run(_wallet_send(from_address, to_address, amount, fee, words, node, as_json))


async def _wallet_send(
    from_address: str,
    to_address: str,
    amount: str,
    fee: str,
    seed_phrase: list,
    node: str,
    as_json: bool,
):
    try:
        try:
            wallet = RustChainWallet.from_seed_phrase(seed_phrase)
        except ValueError as e:
            click.echo(f"❌  Error: Seed phrase: {e}", err=True)
            sys.exit(1)
        if wallet.address != from_address:
            click.echo(
                f"❌  Address mismatch: seed phrase produces {wallet.address}, "
                f"but expected {from_address}",
                err=True,
            )
            sys.exit(1)

        async with RustChainClient(base_url=node) as client:
            result = await client.wallet_transfer_with_wallet(
                wallet, to_address, amount, fee
            )
            if as_json:
                click.echo(json.dumps(result, indent=2))
            else:
                tx_hash = result.get("tx_hash", "unknown")
                status = result.get("status", "unknown")
                click.echo(f"✅  Transfer submitted!")
                click.echo(f"   From:     {from_address}")
                click.echo(f"   To:       {to_address}")
                click.echo(f"   Amount:   {amount} RTC")
                click.echo(f"   Fee:      {fee} RTC")
                click.echo(f"   Status:   {status}")
                click.echo(f"   TX Hash:  {tx_hash}")
    except TransferResultUnknownError as e:
        # Not a plain failure: the transfer may have been accepted.
        # Never let this read as "safe to retry".
        if as_json:
            click.echo(
                json.dumps(
                    {
                        "status": "unknown",
                        "error": str(e),
                        "action": "check_balance_before_retry",
                    }
                ),
                err=True,
            )
        else:
            click.echo(f"⚠️  {e}", err=True)
        sys.exit(3)  # unknown: not a plain failure, see --help
    except RustChainError as e:
        click.echo(f"❌  Error: {e}", err=True)
        sys.exit(1)


# ─────────────────────────────────────────────────────────────────
# Node Commands
# ─────────────────────────────────────────────────────────────────

@main.group(name="node", invoke_without_command=True)
@click.option(
    "--node",
    default=DEFAULT_NODE_URL,
    help="RustChain node URL.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Output as JSON.",
)
@click.pass_context
def node_group(ctx, node: str, as_json: bool):
    """Check node health status."""
    if ctx.invoked_subcommand is None:
        asyncio.run(_node_status(node, as_json))


@node_group.command(name="status")
@click.option(
    "--node",
    default=DEFAULT_NODE_URL,
    help="RustChain node URL.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Output as JSON.",
)
def node_status_cmd(node: str, as_json: bool):
    """Check node health status."""
    asyncio.run(_node_status(node, as_json))


async def _node_status(node: str, as_json: bool):
    try:
        async with RustChainClient(base_url=node) as client:
            result = await client.health()
            if as_json:
                click.echo(json.dumps(result, indent=2))
            else:
                status = result.get("status", "unknown")
                version = result.get("version", "unknown")
                click.echo(f"✅  Node is healthy" if status == "ok" else f"⚠️  Node status: {status}")
                for key, val in result.items():
                    click.echo(f"   {key}:  {val}")
    except RustChainError as e:
        click.echo(f"❌  Error: {e}", err=True)
        sys.exit(1)


# ─────────────────────────────────────────────────────────────────
# Epoch Commands
# ─────────────────────────────────────────────────────────────────

@main.group(name="epoch", invoke_without_command=True)
@click.option(
    "--node",
    default=DEFAULT_NODE_URL,
    help="RustChain node URL.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Output as JSON.",
)
@click.pass_context
def epoch_group(ctx, node: str, as_json: bool):
    """Get current epoch information."""
    if ctx.invoked_subcommand is None:
        asyncio.run(_epoch_info(node, as_json))


@epoch_group.command(name="info")
@click.option(
    "--node",
    default=DEFAULT_NODE_URL,
    help="RustChain node URL.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Output as JSON.",
)
def epoch_info_cmd(node: str, as_json: bool):
    """Get current epoch information."""
    asyncio.run(_epoch_info(node, as_json))


async def _epoch_info(node: str, as_json: bool):
    try:
        async with RustChainClient(base_url=node) as client:
            result = await client.get_epoch()
            if as_json:
                click.echo(json.dumps(result, indent=2))
            else:
                click.echo(f"Epoch Info:")
                for key, val in result.items():
                    click.echo(f"   {key}:  {val}")
    except RustChainError as e:
        click.echo(f"❌  Error: {e}", err=True)
        sys.exit(1)


# ─────────────────────────────────────────────────────────────────
# Miner Commands
# ─────────────────────────────────────────────────────────────────

@main.group(name="miners")
def miners_group():
    """Miner management commands."""
    pass


@miners_group.command(name="list")
@click.option(
    "--node",
    default=DEFAULT_NODE_URL,
    help="RustChain node URL.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Output as JSON.",
)
def miners_list(node: str, as_json: bool):
    """List active miners."""
    asyncio.run(_miners_list(node, as_json))


async def _miners_list(node: str, as_json: bool):
    try:
        async with RustChainClient(base_url=node) as client:
            miners = await client.get_miners()
            if as_json:
                click.echo(json.dumps(miners, indent=2))
            else:
                click.echo(f"Active Miners ({len(miners)}):")
                for miner in miners:
                    click.echo(f"   {json.dumps(miner)}")
    except RustChainError as e:
        click.echo(f"❌  Error: {e}", err=True)
        sys.exit(1)


# ─────────────────────────────────────────────────────────────────
# Attestation Commands
# ─────────────────────────────────────────────────────────────────

@main.command(name="attest")
@click.argument("wallet_address")
@click.option(
    "--seed",
    "seed_phrase",
    required=True,
    help="Seed phrase of the miner wallet.",
)
@click.option(
    "--node",
    default=DEFAULT_NODE_URL,
    help="RustChain node URL.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Output as JSON.",
)
def attest(wallet_address: str, seed_phrase: str, node: str, as_json: bool):
    """
    Request and submit an attestation for a miner wallet.

    Uses the wallet's seed phrase to sign the attestation challenge.
    """
    words = seed_phrase.split()
    asyncio.run(_attest(wallet_address, words, node, as_json))


async def _attest(wallet_address: str, seed_phrase: list, node: str, as_json: bool):
    try:
        try:
            wallet = RustChainWallet.from_seed_phrase(seed_phrase)
        except ValueError as e:
            click.echo(f"❌  Error: Seed phrase: {e}", err=True)
            sys.exit(1)
        if wallet.address != wallet_address:
            click.echo(
                f"❌  Address mismatch: seed phrase produces {wallet.address}, "
                f"but expected {wallet_address}",
                err=True,
            )
            sys.exit(1)

        async with RustChainClient(base_url=node) as client:
            # Step 1: Get attestation status
            status = await client.get_attestation_status(wallet.public_key_hex)

            # Do not exit early if as_json is set; proceed through challenge, sign and submit

            # Step 2: Request challenge
            if not as_json:
                click.echo("📋  Requesting attestation challenge...")
            challenge_result = await client.attest_challenge(wallet.public_key_hex)
            challenge = challenge_result.get("challenge", "")

            if not challenge:
                click.echo(
                    f"❌  Error: No challenge received from node. Status: {status}",
                    err=True,
                )
                sys.exit(1)

            # Step 3: Sign the challenge
            signature = wallet.sign(challenge.encode()).hex()

            # Step 4: Submit attestation
            if not as_json:
                click.echo("📤  Submitting attestation...")
            submit_result = await client.attest_submit(
                wallet.public_key_hex,
                challenge,
                signature,
            )

            if as_json:
                click.echo(json.dumps(submit_result, indent=2))
            else:
                click.echo(f"✅  Attestation submitted!")
                click.echo(f"   Result: {json.dumps(submit_result)}")

    except RustChainError as e:
        click.echo(f"❌  Error: {e}", err=True)
        sys.exit(1)


# Allow running as `python -m rustchain_sdk.cli`
if __name__ == "__main__":
    main()


def _vanity_error(message: str, as_json: bool) -> None:
    """Clean, non-traceback error for the vanity CLI group (exit 1)."""
    if as_json:
        click.echo(json.dumps({"error": message}), err=True)
    else:
        click.echo(f"❌  Error: {message}", err=True)
    sys.exit(1)


@main.group(name="vanity")
def vanity_group():
    """Vanity agent wallets and agent-hardware binding."""
    pass


@vanity_group.command(name="address")
@click.option(
    "--name",
    "agent_name",
    required=True,
    help="Agent name (alphanumeric, 3-20 chars).",
)
@click.option(
    "--fingerprint",
    default=None,
    help="Hardware fingerprint hex (default: computed from this machine).",
)
@click.option(
    "--prefix",
    default=None,
    help="Optional prefix to check against the vanity hash.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Output as JSON.",
)
def vanity_address(agent_name: str, fingerprint: Optional[str], prefix: Optional[str], as_json: bool):
    """Compute the vanity address for an agent name (+ wallet address)."""
    try:
        validate_agent_name(agent_name)
    except ValueError as e:
        _vanity_error(str(e), as_json)
        return

    fp = fingerprint or hardware_fingerprint()
    try:
        wallet = RustChainWallet.create(strength=128)
        vanity_addr = format_vanity_address(agent_name, fp, wallet.public_key_hex)
    except Exception as e:
        _vanity_error(str(e), as_json)
        return

    prefix_match = False
    if prefix:
        hash_tail = vanity_addr.rsplit("-", 1)[-1]
        prefix_match = hash_tail.startswith(prefix.lower()) or vanity_addr.startswith(prefix)

    if as_json:
        click.echo(
            json.dumps(
                {
                    "command": "vanity_address",
                    "agent_name": agent_name,
                    "fingerprint": fp,
                    "vanity_address": vanity_addr,
                    "wallet_address": wallet.address,
                    "public_key": wallet.public_key_hex,
                    "prefix": prefix,
                    "prefix_match": prefix_match,
                },
                indent=2,
            )
        )
    else:
        click.echo(f"Vanity address: {vanity_addr}")
        click.echo(f"Wallet address: {wallet.address}")
        click.echo(f"Fingerprint:  {fp}")
        if prefix:
            click.echo(f"Prefix '{prefix}': {'match' if prefix_match else 'no match'}")


@vanity_group.command(name="bind")
@click.option(
    "--name",
    "agent_name",
    required=True,
    help="Agent name (alphanumeric, 3-20 chars).",
)
@click.option(
    "--fingerprint",
    default=None,
    help="Hardware fingerprint hex (default: computed from this machine).",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Output as JSON.",
)
def vanity_bind(agent_name: str, fingerprint: Optional[str], as_json: bool):
    """Print the agent-hardware binding record for an agent name."""
    try:
        validate_agent_name(agent_name)
    except ValueError as e:
        _vanity_error(str(e), as_json)
        return

    fp = fingerprint or hardware_fingerprint()
    # Deterministic keypair seed derived from (agent_name, fingerprint) so
    # the same identity on the same machine always yields the same record.
    seed = hashlib.sha256(f"{agent_name}|{fp}".encode("utf-8")).digest()
    record = bind_agent(agent_name, fp, seed)

    if as_json:
        click.echo(
            json.dumps({"command": "vanity_bind", **record}, indent=2)
        )
    else:
        click.echo(f"Agent:        {record['agent_name']}")
        click.echo(f"Fingerprint:  {record['fingerprint']}")
        click.echo(f"Public key:   {record['public_key']}")
        click.echo(f"Binding hash: {record['binding_hash']}")


@vanity_group.command(name="mine")
@click.option(
    "--name",
    "agent_name",
    required=True,
    help="Agent name (alphanumeric, 3-20 chars).",
)
@click.option(
    "--prefix",
    "prefix",
    required=True,
    help="Desired prefix (matched against the vanity hash, case-insensitive).",
)
@click.option(
    "--limit",
    "limit",
    type=int,
    default=20000,
    help="Maximum keypairs to try.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Output as JSON.",
)
def vanity_mine(agent_name: str, prefix: str, limit: int, as_json: bool):
    """Mine for a vanity address whose hash starts with the given prefix."""
    try:
        validate_agent_name(agent_name)
    except ValueError as e:
        _vanity_error(str(e), as_json)
        return

    fp = hardware_fingerprint()
    try:
        result = mine_vanity_prefix(agent_name, fp, prefix, limit)
    except ValueError as e:
        _vanity_error(str(e), as_json)
        return

    if result is None:
        if as_json:
            click.echo(
                json.dumps(
                    {
                        "command": "vanity_mine",
                        "agent_name": agent_name,
                        "fingerprint": fp,
                        "prefix": prefix,
                        "found": False,
                        "attempts": int(limit),
                    },
                    indent=2,
                )
            )
        else:
            click.echo(f"No vanity address matching prefix '{prefix}' found in {limit} tries.")
            click.echo(f"Fingerprint: {fp}")
        return

    if as_json:
        click.echo(
            json.dumps(
                {
                    "command": "vanity_mine",
                    "agent_name": agent_name,
                    "fingerprint": fp,
                    "prefix": prefix,
                    "found": True,
                    "vanity_address": result["vanity_address"],
                    "wallet_address": result["wallet_address"],
                    "public_key": result["public_key"],
                    "hash": result["hash"],
                    "attempts": result["attempts"],
                },
                indent=2,
            )
        )
    else:
        click.echo(f"Vanity address: {result['vanity_address']}")
        click.echo(f"Wallet address: {result['wallet_address']}")
        click.echo(f"Fingerprint:  {fp}")
