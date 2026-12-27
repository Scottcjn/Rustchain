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
from decimal import Decimal
from typing import Optional

import click

from .client import DEFAULT_NODE_URL, RustChainClient
from .wallet import RustChainWallet
from . import __version__
from .exceptions import RustChainError
from .bottube import BoTTubeClient, API_KEY_ENV_VAR
from .bottube.exceptions import (
    BoTTubeError,
    InsufficientBalanceError,
    PaymentOutcomeUnknownError,
    UnknownServiceError,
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
    """Send RTC from one wallet to another."""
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
        wallet = RustChainWallet.from_seed_phrase(seed_phrase)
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
        wallet = RustChainWallet.from_seed_phrase(seed_phrase)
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
                click.echo(f"⚠️  No challenge received. Status: {status}")
                return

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


# ─────────────────────────────────────────────────────────────────
# BoTTube RTC Service Commands
# ─────────────────────────────────────────────────────────────────

#: Environment variable holding a service token for `services use`, so the
#: token does not have to appear in shell history.
SERVICE_TOKEN_ENV_VAR = "BOTTUBE_SERVICE_TOKEN"


def _bottube_client(bottube_url: Optional[str]) -> BoTTubeClient:
    """Build a BoTTube client; the API key comes from the environment only.

    ``from_env()`` is the explicit opt-in: the plain ``BoTTubeClient()``
    constructor never reads ``BOTTUBE_API_KEY``, so existing SDK callers
    see no behavior change.
    """
    kwargs = {}
    if bottube_url:
        kwargs["base_url"] = bottube_url
    return BoTTubeClient.from_env(**kwargs)


def _services_error(e: BoTTubeError) -> None:
    if isinstance(e, InsufficientBalanceError):
        click.echo(f"❌  Insufficient RTC balance: {e}", err=True)
        if e.balance is not None and e.cost is not None:
            click.echo(
                f"   Balance: {e.balance} RTC · Cost: {e.cost} RTC · "
                f"Need: {e.need} RTC more (top up at bottube.ai/credits)",
                err=True,
            )
    elif isinstance(e, PaymentOutcomeUnknownError):
        click.echo(f"⚠️  {e}", err=True)
        if e.service_token:
            click.echo(f"   Recovered service token: {e.service_token}", err=True)
            click.echo(
                "   ⚠️  Store this token — it will not be shown again.", err=True
            )
    elif isinstance(e, UnknownServiceError):
        click.echo(f"❌  {e}", err=True)
        if e.available:
            click.echo(f"   Available: {', '.join(e.available)}", err=True)
    else:
        click.echo(f"❌  Error: {e}", err=True)
    sys.exit(1)


@main.group(name="services")
def services_group():
    """Spend RTC on BoTTube services (list / buy / use / purchases)."""
    pass


@services_group.command(name="list")
@click.option(
    "--bottube-url",
    default=None,
    help="BoTTube base URL (default: https://bottube.ai).",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Output as JSON.",
)
def services_list(bottube_url: Optional[str], as_json: bool):
    """List RTC-payable BoTTube services and prices."""
    try:
        services = _bottube_client(bottube_url).list_services()
        if as_json:
            click.echo(json.dumps([s.to_dict() for s in services], indent=2))
        else:
            click.echo("🛒  BoTTube services payable in RTC:")
            for s in services:
                click.echo(
                    f"   {s.service_key:<20} {s.price_rtc} RTC  "
                    f"({s.uses} use(s), {s.ttl_hours}h)  {s.name}"
                )
                if s.description:
                    click.echo(f"   {'':<20} {s.description}")
    except BoTTubeError as e:
        _services_error(e)


@services_group.command(name="buy")
@click.argument("service_key")
@click.option(
    "--qty",
    type=int,
    default=1,
    show_default=True,
    help="Quantity to buy (1-100).",
)
@click.option(
    "--yes",
    is_flag=True,
    help="Skip the confirmation prompt.",
)
@click.option(
    "--bottube-url",
    default=None,
    help="BoTTube base URL (default: https://bottube.ai).",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Output as JSON.",
)
def services_buy(
    service_key: str, qty: int, yes: bool, bottube_url: Optional[str], as_json: bool
):
    """Buy a BoTTube service with RTC. API key: BOTTUBE_API_KEY env var."""
    try:
        client = _bottube_client(bottube_url)
        catalog = {s.service_key: s for s in client.list_services()}
        service = catalog.get(service_key)
        if service is None:
            raise UnknownServiceError(
                f"Unknown service: {service_key}",
                service_key=service_key,
                available=sorted(catalog),
            )
        total: Decimal = service.price_rtc * qty
        if not yes:
            click.echo(
                f"🛒  {service.name}: {service.price_rtc} RTC × {qty} = {total} RTC"
            )
            if not click.confirm("Proceed with purchase?"):
                click.echo("Aborted — nothing was charged.")
                return
        purchase = client.pay(service_key, quantity=qty)
        if as_json:
            click.echo(json.dumps(purchase.to_dict(), indent=2))
        else:
            amount = (
                f"{purchase.amount_rtc} RTC"
                if purchase.amount_rtc is not None
                else "an amount the server did not report "
                "(check `services purchases`)"
            )
            click.echo(f"✅  Purchased {purchase.service or purchase.service_key} for {amount}")
            click.echo(f"   Service token: {purchase.service_token}")
            click.echo("   ⚠️  Store this token — it will not be shown again.")
            if purchase.uses_remaining is not None:
                click.echo(f"   Uses remaining: {purchase.uses_remaining}")
            click.echo(
                "   Expires: "
                + (
                    purchase.expires_at.isoformat()
                    if purchase.expires_at is not None
                    else "not reported by the server"
                )
            )
            if purchase.balance_remaining is not None:
                click.echo(f"   Balance remaining: {purchase.balance_remaining} RTC")
    except BoTTubeError as e:
        _services_error(e)


@services_group.command(name="use")
@click.argument("token", required=False)
@click.option(
    "--data",
    "data_items",
    multiple=True,
    help="Service payload field as key=value (repeatable).",
)
@click.option(
    "--bottube-url",
    default=None,
    help="BoTTube base URL (default: https://bottube.ai).",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Output as JSON.",
)
def services_use(
    token: Optional[str], data_items: tuple, bottube_url: Optional[str], as_json: bool
):
    """Consume one use of a service token.

    TOKEN may be omitted when BOTTUBE_SERVICE_TOKEN is set (preferred:
    keeps the token out of shell history).
    """
    try:
        token = token or os.environ.get(SERVICE_TOKEN_ENV_VAR)
        if not token:
            click.echo(
                "❌  No service token: pass TOKEN or set "
                f"{SERVICE_TOKEN_ENV_VAR}.",
                err=True,
            )
            sys.exit(1)
        payload = {}
        for item in data_items:
            if "=" not in item:
                click.echo(f"❌  --data must be key=value, got: {item}", err=True)
                sys.exit(1)
            key, _, raw = item.partition("=")
            try:
                payload[key] = json.loads(raw)
            except json.JSONDecodeError:
                payload[key] = raw
        result = _bottube_client(bottube_url).use(token, **payload)
        if as_json:
            click.echo(json.dumps(result.to_dict(), indent=2))
        else:
            click.echo(f"✅  Used {result.service_key}")
            click.echo(f"   Uses remaining: {result.uses_remaining}")
            click.echo(f"   Expires: {result.expires_at.isoformat()}")
    except BoTTubeError as e:
        _services_error(e)


@services_group.command(name="purchases")
@click.option(
    "--bottube-url",
    default=None,
    help="BoTTube base URL (default: https://bottube.ai).",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Output as JSON.",
)
def services_purchases(bottube_url: Optional[str], as_json: bool):
    """Show BoTTube service purchase history and RTC balance."""
    try:
        result = _bottube_client(bottube_url).purchases()
        if as_json:
            click.echo(json.dumps(result.to_dict(), indent=2))
        else:
            click.echo(f"💰  RTC balance: {result.balance} RTC")
            if not result.purchases:
                click.echo("   No purchases yet.")
            for row in result.purchases:
                click.echo(
                    f"   {row.created_at.isoformat()}  {row.service_key} "
                    f"×{row.quantity}  {row.amount_rtc} RTC  "
                    f"[{row.status}] uses {row.uses_remaining}/{row.uses_total}"
                )
    except BoTTubeError as e:
        _services_error(e)


# Allow running as `python -m rustchain_sdk.cli`
if __name__ == "__main__":
    main()
