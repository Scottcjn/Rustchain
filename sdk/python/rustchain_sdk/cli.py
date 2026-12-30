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
from .governance import GovernanceManager, describe_error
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


# ─────────────────────────────────────────────────────────────────
# Governance Commands
# ─────────────────────────────────────────────────────────────────

_GOV_SEED_HELP = (
    "Seed phrase of the signing wallet (space-separated words). "
    "Can also be set in RUSTCHAIN_SEED_PHRASE to keep it out of shell history."
)
_GOV_SIGN_ONLY_HELP = (
    "Print the signed request as JSON and do not send it. "
    "The JSON can be pasted into the node's /governance/ui page."
)


def _governance_error(exc, as_json: bool) -> None:
    """Report a governance failure with the node's error code and exit 1."""
    message = describe_error(exc)
    if as_json:
        details = getattr(exc, "details", None) or {}
        click.echo(json.dumps({"ok": False, "error": message, **details}), err=True)
    else:
        click.echo(f"❌  Error: {message}", err=True)
    sys.exit(1)


def _governance_wallet(seed_phrase: str) -> RustChainWallet:
    return RustChainWallet.from_seed_phrase(seed_phrase.split())


@main.group(name="governance")
def governance_group():
    """Governance proposals and votes (node routes under /governance/).

    Proposing needs a wallet balance above the node's minimum. Voting needs
    a wallet with a recent miner attestation and a balance. The node decides
    both, and sets the weight of each vote.
    """
    pass


@governance_group.command(name="propose")
@click.argument("title")
@click.argument("description")
@click.option("--seed", "seed_phrase", required=True, envvar="RUSTCHAIN_SEED_PHRASE", help=_GOV_SEED_HELP)
@click.option("--sign-only", is_flag=True, help=_GOV_SIGN_ONLY_HELP)
@click.option("--node", default=DEFAULT_NODE_URL, help="RustChain node URL.")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON.")
def governance_propose(title, description, seed_phrase, sign_only, node, as_json):
    """Create a governance proposal signed by the wallet."""
    asyncio.run(_governance_propose(title, description, seed_phrase, sign_only, node, as_json))


async def _governance_propose(title, description, seed_phrase, sign_only, node, as_json):
    try:
        wallet = _governance_wallet(seed_phrase)
        async with RustChainClient(base_url=node) as client:
            manager = GovernanceManager(client, wallet)
            if sign_only:
                click.echo(json.dumps(manager.sign_proposal(title, description), indent=2))
                return
            proposal = await manager.propose(title, description)
        if as_json:
            click.echo(json.dumps(proposal, indent=2))
        else:
            click.echo(f"✅  Proposal #{proposal.get('id', '?')} created: {proposal.get('title', title)}")
            click.echo(f"   Wallet:   {proposal.get('wallet', wallet.address)}")
            click.echo(f"   Status:   {proposal.get('status', 'unknown')}")
            click.echo(f"   Ends at:  {proposal.get('ends_at', 'unknown')} (unix time)")
    except (RustChainError, ValueError) as e:
        _governance_error(e, as_json)


@governance_group.command(name="list")
@click.option("--limit", type=click.IntRange(min=1), default=None, help="Proposals per page (node default 50, max 200).")
@click.option("--offset", type=click.IntRange(min=0), default=None, help="Number of proposals to skip.")
@click.option("--node", default=DEFAULT_NODE_URL, help="RustChain node URL.")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON.")
def governance_list(limit, offset, node, as_json):
    """List governance proposals, newest first."""
    asyncio.run(_governance_list(limit, offset, node, as_json))


async def _governance_list(limit, offset, node, as_json):
    try:
        async with RustChainClient(base_url=node) as client:
            page = await GovernanceManager(client).list_proposals(limit=limit, offset=offset)
        if as_json:
            click.echo(json.dumps(page, indent=2))
            return
        proposals = page.get("proposals")
        if not isinstance(proposals, list):
            raise ValueError("node response has no 'proposals' list")
        click.echo(f"Proposals: showing {len(proposals)} of {page.get('total', len(proposals))}")
        for p in proposals:
            click.echo(f"   #{p.get('id', '?')}  [{p.get('status', 'unknown')}]  {p.get('title', '')}")
            click.echo(f"       by {p.get('proposer_wallet', '?')}  "
                       f"yes={p.get('yes_weight', 0)} no={p.get('no_weight', 0)}")
    except (RustChainError, ValueError) as e:
        _governance_error(e, as_json)


@governance_group.command(name="show")
@click.argument("proposal_id", type=click.IntRange(min=1))
@click.option("--node", default=DEFAULT_NODE_URL, help="RustChain node URL.")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON.")
def governance_show(proposal_id, node, as_json):
    """Show one proposal with its tally and votes."""
    asyncio.run(_governance_show(proposal_id, node, as_json))


async def _governance_show(proposal_id, node, as_json):
    try:
        async with RustChainClient(base_url=node) as client:
            result = await GovernanceManager(client).get_proposal(proposal_id)
        if as_json:
            click.echo(json.dumps(result, indent=2))
            return
        p = result.get("proposal")
        votes = result.get("votes")
        if not isinstance(p, dict) or not isinstance(votes, list):
            raise ValueError("node response has no 'proposal' object or 'votes' list")
        click.echo(f"Proposal #{p.get('id', proposal_id)}: {p.get('title', '')}")
        click.echo(f"   Status:   {p.get('status', 'unknown')} (result: {p.get('result', 'pending')})")
        click.echo(f"   By:       {p.get('proposer_wallet', '?')}")
        click.echo(f"   Ends at:  {p.get('ends_at', 'unknown')} (unix time)")
        click.echo(f"   Tally:    yes={p.get('yes_weight', 0)} no={p.get('no_weight', 0)}")
        click.echo(f"   {p.get('description', '')}")
        click.echo(f"   Votes: showing {len(votes)} of {result.get('votes_total', len(votes))}")
        for v in votes:
            click.echo(f"      {v.get('vote')}  weight={v.get('weight')}  {v.get('voter_wallet', '?')}")
    except (RustChainError, ValueError) as e:
        _governance_error(e, as_json)


@governance_group.command(name="vote")
@click.argument("proposal_id", type=click.IntRange(min=1))
@click.argument("choice", type=click.Choice(["yes", "no"], case_sensitive=False))
@click.option("--seed", "seed_phrase", required=True, envvar="RUSTCHAIN_SEED_PHRASE", help=_GOV_SEED_HELP)
@click.option("--sign-only", is_flag=True, help=_GOV_SIGN_ONLY_HELP)
@click.option("--node", default=DEFAULT_NODE_URL, help="RustChain node URL.")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON.")
def governance_vote(proposal_id, choice, seed_phrase, sign_only, node, as_json):
    """Vote yes or no on a proposal, signed by the wallet."""
    asyncio.run(_governance_vote(proposal_id, choice, seed_phrase, sign_only, node, as_json))


async def _governance_vote(proposal_id, choice, seed_phrase, sign_only, node, as_json):
    try:
        wallet = _governance_wallet(seed_phrase)
        async with RustChainClient(base_url=node) as client:
            manager = GovernanceManager(client, wallet)
            if sign_only:
                click.echo(json.dumps(manager.sign_vote(proposal_id, choice), indent=2))
                return
            result = await manager.vote(proposal_id, choice)
        if as_json:
            click.echo(json.dumps(result, indent=2))
        else:
            click.echo(f"✅  Voted {result.get('vote', choice)} on proposal #{proposal_id}")
            click.echo(f"   Weight applied by the node: {result.get('vote_weight', 'unknown')}")
            click.echo(f"   Tally:    yes={result.get('yes_weight', 0)} no={result.get('no_weight', 0)}")
    except (RustChainError, ValueError) as e:
        _governance_error(e, as_json)


# Allow running as `python -m rustchain_sdk.cli`
if __name__ == "__main__":
    main()
