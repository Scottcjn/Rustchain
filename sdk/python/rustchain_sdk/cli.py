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
import os
import sys
import json
from typing import Optional

import click

from .client import DEFAULT_NODE_URL, RustChainClient
from .wallet import RustChainWallet
from .governance import (
    ANTIQUITY_WEIGHTS,
    GovernanceManager,
    LIFECYCLE_DAYS,
    MIN_STAKE_MICRO_RTC,
    PROPOSAL_TYPES,
    VALID_VOTES,
    VOTE_TO_SERVER,
)
from .amounts import micro_rtc_to_str, to_micro_rtc
from .exceptions import ValidationError, WalletError
from . import __version__
from .exceptions import RustChainError, TransferResultUnknownError
from .vanity import (
    address_from_public_key,
    bind_agent,
    format_vanity_label,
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
    else:
        ctx.obj = {"node": node, "as_json": as_json}


@node_group.command(name="status")
@click.option(
    "--node",
    default=None,
    help="RustChain node URL. Defaults to the group --node or https://rustchain.org.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Output as JSON.",
)
@click.pass_context
def node_status_cmd(ctx, node: str, as_json: bool):
    """Check node health status."""
    resolved_node = node or (ctx.obj or {}).get("node") or DEFAULT_NODE_URL
    resolved_json = as_json or bool((ctx.obj or {}).get("as_json"))
    asyncio.run(_node_status(resolved_node, resolved_json))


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
    else:
        ctx.obj = {"node": node, "as_json": as_json}


@epoch_group.command(name="info")
@click.option(
    "--node",
    default=None,
    help="RustChain node URL. Defaults to the group --node or https://rustchain.org.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Output as JSON.",
)
@click.pass_context
def epoch_info_cmd(ctx, node: str, as_json: bool):
    """Get current epoch information."""
    resolved_node = node or (ctx.obj or {}).get("node") or DEFAULT_NODE_URL
    resolved_json = as_json or bool((ctx.obj or {}).get("as_json"))
    asyncio.run(_epoch_info(resolved_node, resolved_json))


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




def _vanity_error(message: str, as_json: bool) -> None:
    """Clean, non-traceback error for the vanity CLI group (exit 1)."""
    if as_json:
        click.echo(json.dumps({"error": message}), err=True)
    else:
        click.echo(f"❌  Error: {message}", err=True)
    sys.exit(1)


def _vanity_public_key(seed_phrase: Optional[str], public_key: Optional[str]) -> str:
    """Resolve the wallet public key for a vanity command.

    Exactly one of ``--seed`` (the wallet's seed phrase, same convention as
    ``wallet send``) or ``--public-key`` must be given. The key always belongs
    to a wallet the caller already holds; nothing here invents one.
    """
    if (seed_phrase is None) == (public_key is None):
        raise ValueError("give exactly one of --seed or --public-key")
    if public_key is not None:
        # address_from_public_key validates the hex and length.
        address_from_public_key(public_key)
        return public_key.strip().lower()
    return RustChainWallet.from_seed_phrase(seed_phrase.split()).public_key_hex


_VANITY_SEED_HELP = (
    "Seed phrase of the wallet to label (space-separated words). "
    "Used only to derive the public key; never printed."
)
_VANITY_PUBKEY_HELP = "Public key of the wallet to label (64 hex characters)."
_VANITY_FP_HELP = (
    "Hardware fingerprint hex (default: computed on this machine). "
    "Self-reported and not verified by the node."
)


@main.group(name="vanity")
def vanity_group():
    """Vanity agent labels and agent-hardware binding records.

    A vanity label (RTC-<name>-<hash>) is a display name, NOT a wallet
    address. Never send RTC to it.
    """
    pass


@vanity_group.command(name="label")
@click.option("--name", "agent_name", required=True, help="Agent name (alphanumeric, 3-20 chars).")
@click.option("--seed", "seed_phrase", default=None, help=_VANITY_SEED_HELP)
@click.option("--public-key", "public_key", default=None, help=_VANITY_PUBKEY_HELP)
@click.option("--fingerprint", default=None, help=_VANITY_FP_HELP)
@click.option("--prefix", default=None, help="Optional prefix to check against the vanity hash.")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON.")
def vanity_label(
    agent_name: str,
    seed_phrase: Optional[str],
    public_key: Optional[str],
    fingerprint: Optional[str],
    prefix: Optional[str],
    as_json: bool,
):
    """Compute the vanity label for an agent name and an existing wallet."""
    try:
        validate_agent_name(agent_name)
        pubkey = _vanity_public_key(seed_phrase, public_key)
        fp = fingerprint or hardware_fingerprint()
        label = format_vanity_label(agent_name, fp, pubkey)
        wallet_address = address_from_public_key(pubkey)
    except Exception as e:
        _vanity_error(str(e), as_json)
        return

    prefix_match = False
    if prefix:
        prefix_match = label.rsplit("-", 1)[-1].startswith(prefix.lower())

    if as_json:
        click.echo(
            json.dumps(
                {
                    "command": "vanity_label",
                    "agent_name": agent_name,
                    "fingerprint": fp,
                    "vanity_label": label,
                    "wallet_address": wallet_address,
                    "public_key": pubkey,
                    "prefix": prefix,
                    "prefix_match": prefix_match,
                },
                indent=2,
            )
        )
    else:
        click.echo(f"Vanity label:   {label}  (display name, not an address)")
        click.echo(f"Wallet address: {wallet_address}")
        click.echo(f"Fingerprint:    {fp}")
        if prefix:
            click.echo(f"Prefix '{prefix}': {'match' if prefix_match else 'no match'}")


@vanity_group.command(name="bind")
@click.option("--name", "agent_name", required=True, help="Agent name (alphanumeric, 3-20 chars).")
@click.option("--seed", "seed_phrase", default=None, help=_VANITY_SEED_HELP)
@click.option("--public-key", "public_key", default=None, help=_VANITY_PUBKEY_HELP)
@click.option("--fingerprint", default=None, help=_VANITY_FP_HELP)
@click.option("--json", "as_json", is_flag=True, help="Output as JSON.")
def vanity_bind(
    agent_name: str,
    seed_phrase: Optional[str],
    public_key: Optional[str],
    fingerprint: Optional[str],
    as_json: bool,
):
    """Print the agent-hardware binding record for an existing wallet.

    The record holds public values only (name, fingerprint, public key, hash).
    """
    try:
        validate_agent_name(agent_name)
        pubkey = _vanity_public_key(seed_phrase, public_key)
        fp = fingerprint or hardware_fingerprint()
        record = bind_agent(agent_name, fp, public_key=pubkey)
    except Exception as e:
        _vanity_error(str(e), as_json)
        return

    if as_json:
        click.echo(json.dumps({"command": "vanity_bind", **record}, indent=2))
    else:
        click.echo(f"Agent:        {record['agent_name']}")
        click.echo(f"Fingerprint:  {record['fingerprint']}")
        click.echo(f"Public key:   {record['public_key']}")
        click.echo(f"Binding hash: {record['binding_hash']}")


def _write_secret_file(path: str, payload: dict) -> None:
    """Write ``payload`` as JSON to a NEW file readable only by the owner.

    ``O_EXCL`` refuses to overwrite an existing file (or follow a symlink to
    one), and the 0o600 mode is applied at creation so the secret is never
    briefly world-readable.
    """
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)
        handle.write("\n")


@vanity_group.command(name="mine")
@click.option("--name", "agent_name", required=True, help="Agent name (alphanumeric, 3-20 chars).")
@click.option(
    "--prefix",
    "prefix",
    required=True,
    help="Desired prefix (matched against the vanity hash, case-insensitive).",
)
@click.option("--limit", "limit", type=int, default=20000, help="Maximum wallets to try.")
@click.option(
    "--out",
    "out_path",
    default=None,
    help=(
        "Required. New file to receive the mined wallet (seed phrase, UNENCRYPTED, "
        "mode 0600). Refuses to overwrite. The seed phrase is never printed."
    ),
)
@click.option("--json", "as_json", is_flag=True, help="Output as JSON.")
def vanity_mine(agent_name: str, prefix: str, limit: int, out_path: Optional[str], as_json: bool):
    """Mine a NEW wallet whose vanity hash starts with the given prefix.

    The mined wallet's seed phrase is written to --out and nowhere else.
    Without --out the command refuses to run, because a wallet address whose
    key was thrown away would lose anything sent to it.
    """
    try:
        validate_agent_name(agent_name)
    except ValueError as e:
        _vanity_error(str(e), as_json)
        return

    if not out_path:
        _vanity_error(
            "--out PATH is required: the mined wallet's seed phrase must be saved, "
            "or its address would be unspendable",
            as_json,
        )
        return
    if os.path.lexists(out_path):
        _vanity_error(f"refusing to overwrite existing file: {out_path}", as_json)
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
                        "attempts": max(0, int(limit)),
                    },
                    indent=2,
                )
            )
        else:
            click.echo(f"No vanity label matching prefix '{prefix}' found in {limit} tries.")
            click.echo(f"Fingerprint: {fp}")
        return

    public = {k: v for k, v in result.items() if k != "seed_phrase"}
    try:
        _write_secret_file(
            out_path,
            {
                "version": 1,
                "address": result["wallet_address"],
                "seed_phrase": result["seed_phrase"],
                "vanity_label": result["vanity_label"],
                "agent_name": agent_name,
                "fingerprint": fp,
                "public_key": result["public_key"],
            },
        )
    except OSError as e:
        _vanity_error(f"could not write {out_path}: {e.strerror or e}", as_json)
        return

    if as_json:
        click.echo(
            json.dumps(
                {
                    "command": "vanity_mine",
                    "prefix": prefix,
                    "found": True,
                    "vanity_label": public["vanity_label"],
                    "wallet_address": public["wallet_address"],
                    "public_key": public["public_key"],
                    "hash": public["hash"],
                    "agent_name": agent_name,
                    "fingerprint": fp,
                    "attempts": public["attempts"],
                    "wallet_file": out_path,
                },
                indent=2,
            )
        )
    else:
        click.echo(f"Vanity label:   {public['vanity_label']}  (display name, not an address)")
        click.echo(f"Wallet address: {public['wallet_address']}")
        click.echo(f"Fingerprint:    {fp}")
        click.echo(f"Wallet file:    {out_path}  (unencrypted seed phrase; keep it secret)")


# Allow running as `python -m rustchain_sdk.cli`
if __name__ == "__main__":
    main()


# ─────────────────────────────────────────────────────────────────
# Governance Commands (bounty #50)
# ─────────────────────────────────────────────────────────────────


@main.group(name="governance")
def governance_group():
    """On-chain governance: propose, list, vote, show (bounty #50)."""
    pass


@governance_group.command(name="propose")
@click.argument("title")
@click.argument("body")
@click.argument("category")
@click.option(
    "--stake",
    "stake_rtc",
    type=str,
    required=True,
    help="Proposal stake in RTC. Must be at least 10 RTC (10_000_000 micro-RTC).",
)
@click.option("--param-key", "param_key", default=None, help="Parameter key (for parameter_change).")
@click.option("--param-value", "param_value", default=None, help="Parameter value (optional).")
@click.option(
    "--seed",
    "seed_phrase",
    required=True,
    help="Seed phrase of the proposer wallet (space-separated words).",
)
@click.option("--address", "address", default=None, help="Proposer address (defaults to the seed-derived wallet).")
@click.option("--node", default=DEFAULT_NODE_URL, help="RustChain node URL.")
@click.option("--admin-key", "admin_key", default=None, help="Optional X-Admin-Key header value.")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON.")
def governance_propose(
    title, body, category, stake_rtc, param_key, param_value, seed_phrase, address, node, admin_key, as_json
):
    """Create a governance proposal (stake >= 10 RTC enforced client-side)."""
    asyncio.run(_governance_propose(title, body, category, stake_rtc, param_key, param_value,
                                    seed_phrase, address, node, admin_key, as_json))


async def _governance_propose(title, body, category, stake_rtc, param_key, param_value,
                              seed_phrase, address, node, admin_key, as_json):
    try:
        micro_stake = to_micro_rtc(stake_rtc, "stake")
        if micro_stake < MIN_STAKE_MICRO_RTC:
            raise ValidationError(
                f"proposal stake must be at least 10 RTC "
                f"({MIN_STAKE_MICRO_RTC:_} micro-RTC), got {micro_stake:_} micro-RTC"
            )
        words = seed_phrase.split()
        if len(words) not in (12, 24):
            raise ValueError("Seed phrase must be 12 or 24 words")
        try:
            wallet = RustChainWallet.from_seed_phrase(words)
        except ValueError as e:
            click.echo(f"❌  Error: Seed phrase: {e}", err=True)
            sys.exit(1)
        if address and wallet.address != address:
            click.echo(
                f"❌  Error: Address mismatch: seed phrase produces {wallet.address}, "
                f"but expected {address}",
                err=True,
            )
            sys.exit(1)

        async with RustChainClient(base_url=node) as client:
            manager = GovernanceManager(client, wallet)
            result = await manager.propose(
                stake_rtc, title, body, category,
                parameter_key=param_key, parameter_value=param_value, admin_key=admin_key,
            )
            if as_json:
                click.echo(json.dumps(result, indent=2))
            else:
                pid = result.get("proposal_id", "unknown")
                click.echo(f"✅  Proposal #{pid} submitted: {title}")
                click.echo(f"   Stake:    {micro_rtc_to_str(micro_stake)} RTC (>= 10 RTC enforced)")
                click.echo(f"   Status:   {result.get('status', 'active')}")
                click.echo(f"   Expires:  {result.get('expires_at', 'unknown')}")
    except RustChainError as e:
        if as_json:
            click.echo(json.dumps({"status": "error", "error": str(e)}), err=True)
        else:
            click.echo(f"❌  Error: {e}", err=True)
        sys.exit(1)


@governance_group.command(name="list")
@click.option("--status", "status", default=None, help="Filter: active, passed, failed, expired, vetoed.")
@click.option("--node", default=DEFAULT_NODE_URL, help="RustChain node URL.")
@click.option("--admin-key", "admin_key", default=None, help="Optional X-Admin-Key header value.")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON.")
def governance_list(status, node, admin_key, as_json):
    """List governance proposals."""
    asyncio.run(_governance_list(status, node, admin_key, as_json))


async def _governance_list(status, node, admin_key, as_json):
    try:
        async with RustChainClient(base_url=node) as client:
            manager = GovernanceManager(client, _no_wallet())
            result = await manager.list_proposals(status=status, admin_key=admin_key)
            proposals = result.get("proposals", []) if isinstance(result, dict) else []
            if as_json:
                click.echo(json.dumps(result, indent=2))
            else:
                click.echo(f"Proposals ({result.get('count', len(proposals))}):")
                for p in proposals:
                    pid = p.get("id", "?")
                    click.echo(f"   #{pid}  {p.get('title', '')}  [{p.get('status', 'unknown')}]")
                    click.echo(f"       {p.get('description', '')[:120]}")
                    click.echo(f"       by {p.get('proposed_by', p.get('proposer_wallet', '?'))} "
                               f"• votes_for={p.get('votes_for', 0)} votes_against={p.get('votes_against', 0)} "
                               f"votes_abstain={p.get('votes_abstain', 0)}")
    except RustChainError as e:
        if as_json:
            click.echo(json.dumps({"status": "error", "error": str(e)}), err=True)
        else:
            click.echo(f"❌  Error: {e}", err=True)
        sys.exit(1)


@governance_group.command(name="vote")
@click.argument("proposal_id", type=int)
@click.argument("support")
@click.option("--seed", "seed_phrase", required=True, help="Seed phrase of the voting wallet.")
@click.option("--address", "address", default=None, help="Voter address (defaults to the seed-derived wallet).")
@click.option("--node", default=DEFAULT_NODE_URL, help="RustChain node URL.")
@click.option("--admin-key", "admin_key", default=None, help="Optional X-Admin-Key header value.")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON.")
def governance_vote(proposal_id, support, seed_phrase, address, node, admin_key, as_json):
    """Cast a signed vote (yes/no/abstain) on a proposal."""
    asyncio.run(_governance_vote(proposal_id, support, seed_phrase, address, node, admin_key, as_json))


async def _governance_vote(proposal_id, support, seed_phrase, address, node, admin_key, as_json):
    try:
        vote_value = support.strip().lower() if isinstance(support, str) else ""
        if vote_value not in VALID_VOTES:
            choices = ", ".join(sorted(VALID_VOTES))
            raise ValidationError(f"vote must be one of: {choices}")
        words = seed_phrase.split()
        if len(words) not in (12, 24):
            raise ValueError("Seed phrase must be 12 or 24 words")
        try:
            wallet = RustChainWallet.from_seed_phrase(words)
        except ValueError as e:
            click.echo(f"❌  Error: Seed phrase: {e}", err=True)
            sys.exit(1)
        if address and wallet.address != address:
            click.echo(
                f"❌  Error: Address mismatch: seed phrase produces {wallet.address}, "
                f"but expected {address}",
                err=True,
            )
            sys.exit(1)

        async with RustChainClient(base_url=node) as client:
            manager = GovernanceManager(client, wallet)
            result = await manager.vote(proposal_id, vote_value, admin_key=admin_key)
            if as_json:
                click.echo(json.dumps(result, indent=2))
            else:
                click.echo(f"✅  Vote cast on proposal #{proposal_id}: {VOTE_TO_SERVER.get(vote_value, vote_value)}")
                click.echo(f"   Weight: {result.get('weight', 'unknown')} (antiquity-weighted, 1 RTC = 1 vote)")
    except RustChainError as e:
        if as_json:
            click.echo(json.dumps({"status": "error", "error": str(e)}), err=True)
        else:
            click.echo(f"❌  Error: {e}", err=True)
        sys.exit(1)


@governance_group.command(name="show")
@click.argument("proposal_id", type=int)
@click.option("--node", default=DEFAULT_NODE_URL, help="RustChain node URL.")
@click.option("--admin-key", "admin_key", default=None, help="Optional X-Admin-Key header value.")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON.")
def governance_show(proposal_id, node, admin_key, as_json):
    """Show proposal details and the antiquity-weighted vote tally."""
    asyncio.run(_governance_show(proposal_id, node, admin_key, as_json))


async def _governance_show(proposal_id, node, admin_key, as_json):
    try:
        async with RustChainClient(base_url=node) as client:
            # ``show`` only reads public proposal data; no wallet signing needed.
            manager = GovernanceManager(client, _no_wallet())
            result = await manager.get_proposal(proposal_id, admin_key=admin_key)
            if as_json:
                click.echo(json.dumps(result, indent=2))
            else:
                votes = result.get("votes", [])
                click.echo(f"Proposal #{result.get('id', proposal_id)}: {result.get('title', '')}")
                click.echo(f"   Status: {result.get('status', 'unknown')}  "
                           f"by {result.get('proposed_by', result.get('proposer_wallet', '?'))}")
                click.echo(f"   Tally: votes_for={result.get('votes_for', 0)} "
                           f"votes_against={result.get('votes_against', 0)} "
                           f"votes_abstain={result.get('votes_abstain', 0)} "
                           f"(1 RTC = 1 vote, antiquity-weighted)")
                for v in votes:
                    click.echo(f"   vote: {v.get('vote')}  weight={v.get('weight')}  "
                               f"miner={v.get('miner_id', v.get('voter', '?'))}")
    except RustChainError as e:
        if as_json:
            click.echo(json.dumps({"status": "error", "error": str(e)}), err=True)
        else:
            click.echo(f"❌  Error: {e}", err=True)
        sys.exit(1)


def _no_wallet():
    """Placeholder wallet for read-only governance commands (list/show).

    Read-only commands never sign, but GovernanceManager requires an object
    with an ``address`` attribute and a ``sign`` callable; this stand-in keeps
    the constructor contract satisfied without a seed phrase.
    """

    class NoWallet:
        address = "no-wallet"

        @staticmethod
        def sign(message):
            raise WalletError("no wallet: read-only governance commands do not sign")

    return NoWallet()
