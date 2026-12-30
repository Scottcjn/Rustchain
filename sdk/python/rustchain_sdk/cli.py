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
from . import __version__
from .exceptions import RustChainError, TransferResultUnknownError
from .bottube.client import BoTTubeClient
from .bottube.exceptions import (
    BoTTubeError,
    RtcServiceError,
    InsufficientBalanceError,
    UnknownServiceError,
    QuantityCapError,
    TokenExpiredError,
)
from .amounts import micro_rtc_to_str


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


def _bottube_base(node: Optional[str]) -> str:
    """BoTTube base URL: explicit --node, else RUSTCHAIN_BOTTUBE_URL, else default."""
    if node:
        return node.rstrip("/")
    return os.environ.get("RUSTCHAIN_BOTTUBE_URL") or BoTTubeClient.DEFAULT_BASE_URL


def _bottube_client(node: Optional[str], api_key: Optional[str] = None) -> BoTTubeClient:
    """Build a BoTTubeClient; the API key is read from env (BOTTUBE_API_KEY) only.

    Never from a CLI flag (nothing that lands in shell history), and never
    echoed or logged anywhere in the services commands.
    """
    if api_key is None:
        api_key = os.environ.get("BOTTUBE_API_KEY")
    return BoTTubeClient(base_url=_bottube_base(node), api_key=api_key)


def _clean_exit(message: str, exit_code: int = 1) -> None:
    """Print a clean error message to stderr and exit without a traceback."""
    click.echo(message, err=True)
    sys.exit(exit_code)


# ─────────────────────────────────────────────────────────────────
# Services Commands (BoTTube RTC spend)
# ─────────────────────────────────────────────────────────────────


@main.group(name="services")
def services_group():
    """Spend RTC on BoTTube services: list / buy / use / purchases."""
    pass


@services_group.command(name="list")
@click.option(
    "--node",
    default=None,
    help="BoTTube base URL (env RUSTCHAIN_BOTTUBE_URL, default https://bottube.ai).",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Output as JSON.",
)
def services_list(node: Optional[str], as_json: bool):
    """List BoTTube services purchasable with RTC (GET /api/rtc/services)."""
    try:
        client = _bottube_client(node)
        services = client.list_services()
        if as_json:
            click.echo(json.dumps([svc.to_dict() for svc in services], indent=2))
        else:
            if not services:
                click.echo("No services available.")
                return
            for svc in services:
                price = micro_rtc_to_str(svc.price_micro_rtc)
                click.echo(f"{svc.service_key:<20} {svc.name:<28} {price} RTC")
    except RtcServiceError as e:
        _clean_exit(f"Error: {e}")
    except (BoTTubeError, RustChainError) as e:
        _clean_exit(f"Error: {e}")


@services_group.command(name="buy")
@click.argument("service_key")
@click.option("--qty", "quantity", type=int, default=1, help="Number of units to buy.")
@click.option("--yes", "yes", is_flag=True, help="Skip the confirmation prompt.")
@click.option(
    "--node",
    default=None,
    help="BoTTube base URL (env RUSTCHAIN_BOTTUBE_URL, default https://bottube.ai).",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Output as JSON.",
)
def services_buy(service_key: str, quantity: int, yes: bool, node: Optional[str], as_json: bool):
    """Buy a BoTTube service (POST /api/rtc/pay) after confirming the price."""
    try:
        client = _bottube_client(node)
        if quantity < 1:
            raise QuantityCapError(f"quantity must be a positive integer, got {quantity}")
        services = client.list_services()
        match = next((s for s in services if s.service_key == service_key), None)
        if match is None:
            raise UnknownServiceError(f"unknown service '{service_key}'")
        price_micro = match.price_micro_rtc
        total_micro = price_micro * quantity
        price_text = micro_rtc_to_str(price_micro)
        total_text = micro_rtc_to_str(total_micro)
        click.echo(f"{price_text} x {quantity} = {total_text} RTC")
        if not yes:
            click.confirm(
                f"Buy {service_key} x {quantity} for {total_text} RTC?",
                abort=True,
            )
        # pay() re-reads the listing and refuses if the price shown above
        # has changed, so the amount confirmed is the amount charged.
        receipt = client.pay(service_key, quantity=quantity, expected_price_micro=price_micro)
        if as_json:
            click.echo(json.dumps(receipt.to_dict(), indent=2))
        else:
            charged = (
                micro_rtc_to_str(receipt.amount_micro_rtc)
                if receipt.amount_micro_rtc is not None
                else total_text
            )
            click.echo(f"✅  Purchased {service_key} x {quantity} for {charged} RTC")
            if receipt.service_token:
                click.echo(f"   service_token: {receipt.service_token}")
                click.echo("   Store this token: the server shows it only once.")
    except InsufficientBalanceError:
        _clean_exit("insufficient balance")
    except RtcServiceError as e:
        _clean_exit(f"Error: {e}")
    except (BoTTubeError, RustChainError) as e:
        _clean_exit(f"Error: {e}")


@services_group.command(name="use")
@click.argument("service_token")
@click.argument("payload", nargs=-1, type=str)
@click.option(
    "--node",
    default=None,
    help="BoTTube base URL (env RUSTCHAIN_BOTTUBE_URL, default https://bottube.ai).",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Output as JSON.",
)
def services_use(service_token: str, payload: tuple, node: Optional[str], as_json: bool):
    """Consume a purchased service (POST /api/rtc/use) with pass-through key=value args."""
    try:
        client = _bottube_client(node)
        kwargs: dict = {}
        for item in payload:
            if isinstance(item, str) and "=" in item:
                key, value = item.split("=", 1)
                kwargs[key] = value
            else:
                kwargs[str(item)] = True
        result = client.use(service_token, **kwargs).to_dict()
        if as_json:
            click.echo(json.dumps(result, indent=2))
        else:
            click.echo("✅  Service call result:")
            click.echo(json.dumps(result, indent=2))
    except TokenExpiredError as e:
        _clean_exit(f"Error: {e}")
    except RtcServiceError as e:
        _clean_exit(f"Error: {e}")
    except (BoTTubeError, RustChainError) as e:
        _clean_exit(f"Error: {e}")


@services_group.command(name="purchases")
@click.option(
    "--node",
    default=None,
    help="BoTTube base URL (env RUSTCHAIN_BOTTUBE_URL, default https://bottube.ai).",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Output as JSON.",
)
def services_purchases(node: Optional[str], as_json: bool):
    """List this wallet's BoTTube RTC purchases (GET /api/rtc/purchases)."""
    try:
        client = _bottube_client(node)
        purchases = [p.to_dict() for p in client.purchases()]
        if as_json:
            click.echo(json.dumps(purchases, indent=2))
        else:
            if not purchases:
                click.echo("No purchases found.")
                return
            click.echo(f"Purchases ({len(purchases)}):")
            for p in purchases:
                click.echo(f"  {json.dumps(p)}")
    except RtcServiceError as e:
        _clean_exit(f"Error: {e}")
    except (BoTTubeError, RustChainError) as e:
        _clean_exit(f"Error: {e}")


# Allow running as `python -m rustchain_sdk.cli`
if __name__ == "__main__":
    main()
