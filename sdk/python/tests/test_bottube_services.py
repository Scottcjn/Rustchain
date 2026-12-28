# SPDX-License-Identifier: MIT
"""Tests for the BoTTube RTC spend surface (bounty #17183).

Covers the new ``rustchain_sdk.bottube.client`` methods (``list_services`` /
``pay`` / ``use`` / ``purchases``) and the ``rustchain services`` CLI group,
with ``httpx.MockTransport`` behind the real ``BoTTubeClient`` (the same
pattern ``test_cli_error_paths.py`` uses for ``RustChainClient``) and
``CliRunner`` for the commands. No live network.

Money rules pinned here:
- ``price_rtc`` values returned by ``list_services`` are exact int micro-RTC.
- the ``pay`` wire payload carries the micro-RTC int plus its exact float
  form from ``amounts.micro_rtc_to_float`` -- never a ``float(...)`` literal.
- error paths (402 / unknown service / quantity cap / expired token) exit 1
  with a clean stderr message and never a traceback.
"""

import json

import httpx
import pytest
from click.testing import CliRunner

from rustchain_sdk import cli
from rustchain_sdk.amounts import micro_rtc_to_float, micro_rtc_to_str, to_micro_rtc
from rustchain_sdk.bottube.client import BoTTubeClient
from rustchain_sdk.bottube.exceptions import (
    InsufficientBalanceError,
    QuantityCapError,
    RtcServiceError,
    TokenExpiredError,
    UnknownServiceError,
)

BOTTUBE = "https://bottube.fixture.test"

SERVICES = [
    {"service_key": "inference_single", "name": "POWER8 Deep Chat", "price_rtc": 3, "quantity_cap": 1},
    {"service_key": "pro_api_day", "name": "Pro API day pass", "price_rtc": "10"},
    {"service_key": "render_variant", "name": "Render variant", "price_rtc": 5.0, "quantity_cap": 4},
]

SERVICES_RESPONSE = {"services": SERVICES}


class TransportLog:
    def __init__(self):
        self.requests = []

    def paths(self):
        return [(m, p) for (m, p, _b) in self.requests]


def mk_client(routes, base_url=BOTTUBE):
    """Real BoTTubeClient whose transport is an httpx.MockTransport."""
    log = TransportLog()

    def handler(request):
        body = None
        if request.content:
            try:
                body = json.loads(request.content)
            except ValueError:
                body = request.content.decode("utf-8", errors="replace")
        log.requests.append((request.method, request.url.path, body))
        route = routes.get((request.method, request.url.path))
        if route is None:
            return httpx.Response(404, json={"error": f"no fixture route for {request.url.path}"})
        if isinstance(route, Exception):
            raise route
        return route

    client = BoTTubeClient(base_url=base_url, api_key="fixture-api-key")
    client._http = httpx.Client(base_url=base_url, transport=httpx.MockTransport(handler))
    return client, log


def patch_cli(monkeypatch, routes, base_url=BOTTUBE):
    client, log = mk_client(routes, base_url=base_url)
    monkeypatch.setattr(cli, "BoTTubeClient", lambda **kwargs: client)
    return client, log


def runner():
    try:
        return CliRunner(mix_stderr=False)
    except TypeError:
        return CliRunner()


def stderr_of(result):
    err = getattr(result, "stderr", None)
    return err if err else result.output


def assert_clean(result, exit_code=1, needle=None):
    assert result.exit_code == exit_code, f"expected exit {exit_code}, got {result.exit_code}: {result.output!r}"
    combined = result.output + stderr_of(result)
    assert "Traceback" not in combined, f"traceback leaked: {combined}"
    assert result.exception is None or isinstance(result.exception, SystemExit), f"exception leaked: {result.exception!r}"
    assert stderr_of(result).strip(), "expected a message on stderr"
    if needle is not None:
        assert needle in stderr_of(result), f"stderr {stderr_of(result)!r} lacks {needle!r}"


def assert_ok(result):
    assert result.exit_code == 0, f"exit {result.exit_code}: {result.output!r}"
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "Traceback" not in result.output


@pytest.fixture()
def services_env(monkeypatch):
    # The API key comes from the env (BOTTUBE_API_KEY), never a CLI flag --
    # nothing lands in shell history for these commands.
    monkeypatch.setenv("BOTTUBE_API_KEY", "fixture-api-key")


# ---------------------------------------------------------------------------
# Client method tests (real BoTTubeClient + MockTransport)
# ---------------------------------------------------------------------------
class TestBottubeClientServices:
    def test_list_services_parses_fixture_prices(self):
        routes = {("GET", "/api/rtc/services"): httpx.Response(200, json=SERVICES_RESPONSE)}
        client, log = mk_client(routes)

        services = client.list_services()

        assert log.paths() == [("GET", "/api/rtc/services")]
        assert len(services) == 3
        inference = next(s for s in services if s["service_key"] == "inference_single")
        # price_rtc is an exact int micro-RTC count -- never a float.
        assert isinstance(inference["price_rtc"], int) and not isinstance(inference["price_rtc"], bool)
        assert inference["price_rtc"] == to_micro_rtc("3") == 3_000_000
        assert inference["price_rtc_str"] == micro_rtc_to_str(3_000_000) == "3"
        pro = next(s for s in services if s["service_key"] == "pro_api_day")
        assert pro["price_rtc"] == to_micro_rtc("10") == 10_000_000
        variant = next(s for s in services if s["service_key"] == "render_variant")
        assert variant["price_rtc"] == to_micro_rtc("5") == 5_000_000

    def test_list_services_handles_bare_list_response(self):
        routes = {("GET", "/api/rtc/services"): httpx.Response(200, json=SERVICES)}
        client, _log = mk_client(routes)
        services = client.list_services()
        assert len(services) == 3
        assert all(isinstance(s["price_rtc"], int) for s in services)

    def test_list_services_unknown_key_is_not_a_service(self):
        routes = {("GET", "/api/rtc/services"): httpx.Response(200, json={"services": [{"foo": "bar"}]})}
        client, _log = mk_client(routes)
        services = client.list_services()
        assert services[0]["service_key"] == ""
        assert services[0]["price_rtc"] == 0

    def test_pay_wire_payload_carries_exact_micro_int_and_float(self):
        routes = {
            ("GET", "/api/rtc/services"): httpx.Response(200, json=SERVICES_RESPONSE),
            ("POST", "/api/rtc/pay"): httpx.Response(200, json={"service_token": "tok-abc", "purchase_id": "pur-1"}),
        }
        client, log = mk_client(routes)

        result = client.pay("inference_single", quantity=1, price_micro=to_micro_rtc("3"))

        assert result["service_token"] == "tok-abc"
        method, path, payload = log.requests[-1]
        assert (method, path) == ("POST", "/api/rtc/pay")
        assert payload is not None
        assert payload["service_key"] == "inference_single"
        assert payload["quantity"] == 1
        # Exact micro-RTC int on the wire.
        assert payload["price_micro_rtc"] == to_micro_rtc("3") == 3_000_000
        assert isinstance(payload["price_micro_rtc"], int)
        # Float form is the exact double from micro_rtc_to_float, not a literal.
        assert payload["price_rtc"] == micro_rtc_to_float(3_000_000)
        assert str(payload["price_rtc"]) == "3.0"

    def test_pay_resolves_price_from_services_when_omitted(self):
        routes = {
            ("GET", "/api/rtc/services"): httpx.Response(200, json=SERVICES_RESPONSE),
            ("POST", "/api/rtc/pay"): httpx.Response(200, json={"service_token": "tok-abc"}),
        }
        client, log = mk_client(routes)

        client.pay("inference_single", quantity=1)

        method, path, payload = log.requests[-1]
        assert (method, path) == ("POST", "/api/rtc/pay")
        assert payload["price_micro_rtc"] == 3_000_000

    def test_pay_does_not_call_services_when_price_given(self):
        routes = {
            ("POST", "/api/rtc/pay"): httpx.Response(200, json={"service_token": "tok-abc"}),
        }
        client, log = mk_client(routes)

        client.pay("inference_single", quantity=1, price_micro=3_000_000)

        assert log.paths() == [("POST", "/api/rtc/pay")]

    def test_pay_quantity_zero_raises_cap_error_before_network(self):
        client, log = mk_client({})
        with pytest.raises(QuantityCapError):
            client.pay("inference_single", quantity=0)
        assert log.requests == []

    def test_pay_402_insufficient_balance(self):
        routes = {
            ("GET", "/api/rtc/services"): httpx.Response(200, json=SERVICES_RESPONSE),
            ("POST", "/api/rtc/pay"): httpx.Response(402, json={"error": "insufficient balance"}),
        }
        client, _log = mk_client(routes)
        with pytest.raises(InsufficientBalanceError) as exc_info:
            client.pay("inference_single", quantity=1, price_micro=3_000_000)
        assert "insufficient balance" in str(exc_info.value).lower()

    def test_pay_unknown_service_server_404(self):
        routes = {
            ("POST", "/api/rtc/pay"): httpx.Response(404, json={"error": "unknown service: nope"}),
        }
        client, _log = mk_client(routes)
        with pytest.raises(UnknownServiceError):
            client.pay("nope", quantity=1, price_micro=0)

    def test_pay_quantity_over_server_cap(self):
        routes = {
            ("POST", "/api/rtc/pay"): httpx.Response(400, json={"error": "quantity over cap"}),
        }
        client, _log = mk_client(routes)
        with pytest.raises(QuantityCapError):
            client.pay("inference_single", quantity=9001, price_micro=3_000_000)

    def test_use_success(self):
        routes = {
            ("POST", "/api/rtc/use"): httpx.Response(200, json={"result": "ok", "output": "chat reply"}),
        }
        client, log = mk_client(routes)

        result = client.use("tok-abc", prompt="hello", mode="chat")

        assert result["result"] == "ok"
        method, path, payload = log.requests[-1]
        assert (method, path) == ("POST", "/api/rtc/use")
        assert payload["service_token"] == "tok-abc"
        assert payload["prompt"] == "hello"
        assert payload["mode"] == "chat"

    def test_use_expired_token(self):
        routes = {
            ("POST", "/api/rtc/use"): httpx.Response(400, json={"error": "token expired"}),
        }
        client, _log = mk_client(routes)
        with pytest.raises(TokenExpiredError):
            client.use("tok-expired")

    def test_purchases_parses_and_normalizes_money(self):
        routes = {
            ("GET", "/api/rtc/purchases"): httpx.Response(
                200, json=[{"purchase_id": "pur-1", "service_key": "inference_single", "price_rtc": "3"}]
            )
        }
        client, log = mk_client(routes)

        purchases = client.purchases()

        assert log.paths() == [("GET", "/api/rtc/purchases")]
        assert isinstance(purchases, list) and len(purchases) == 1
        assert purchases[0]["purchase_id"] == "pur-1"
        assert purchases[0]["price_rtc_micro"] == to_micro_rtc("3") == 3_000_000

    def test_purchases_handles_dict_wrapper(self):
        routes = {
            ("GET", "/api/rtc/purchases"): httpx.Response(200, json={"purchases": [{"purchase_id": "pur-1"}]})
        }
        client, _log = mk_client(routes)
        assert client.purchases()[0]["purchase_id"] == "pur-1"


# ---------------------------------------------------------------------------
# CLI tests (CliRunner + monkeypatched BoTTubeClient transport)
# ---------------------------------------------------------------------------
class TestServicesCLI:
    def test_services_group_registered(self):
        assert "services" in cli.main.commands

    def test_services_list_json_parses_fixture(self, services_env, monkeypatch):
        routes = {("GET", "/api/rtc/services"): httpx.Response(200, json=SERVICES_RESPONSE)}
        _client, _log = patch_cli(monkeypatch, routes)
        run = runner()

        result = run.invoke(cli.main, ["services", "list", "--node", BOTTUBE, "--json"])

        assert_ok(result)
        services = json.loads(result.output.strip())
        assert len(services) == 3
        assert all(isinstance(s["price_rtc"], int) for s in services)
        assert services[0]["price_rtc"] == 3_000_000

    def test_services_buy_yes_skips_confirmation(self, services_env, monkeypatch):
        routes = {
            ("GET", "/api/rtc/services"): httpx.Response(200, json=SERVICES_RESPONSE),
            ("POST", "/api/rtc/pay"): httpx.Response(200, json={"service_token": "tok-abc", "purchase_id": "pur-1"}),
        }
        client, log = patch_cli(monkeypatch, routes)
        confirm_calls = []
        monkeypatch.setattr(cli.click, "confirm", lambda *args, **kwargs: confirm_calls.append(args) or True)
        run = runner()

        result = run.invoke(
            cli.main, ["services", "buy", "inference_single", "--qty", "1", "--yes", "--node", BOTTUBE, "--json"]
        )

        assert_ok(result)
        assert confirm_calls == [], "confirmation prompt should be skipped with --yes"
        assert "service_token" in result.output
        assert "tok-abc" in result.output
        method, path, payload = log.requests[-1]
        assert (method, path) == ("POST", "/api/rtc/pay")
        assert payload["price_micro_rtc"] == to_micro_rtc("3") == 3_000_000
        assert str(payload["price_rtc"]) == "3.0"

    def test_services_buy_prints_price_times_qty(self, services_env, monkeypatch):
        routes = {
            ("GET", "/api/rtc/services"): httpx.Response(200, json=SERVICES_RESPONSE),
            ("POST", "/api/rtc/pay"): httpx.Response(200, json={"service_token": "tok-abc"}),
        }
        client, _log = patch_cli(monkeypatch, routes)
        monkeypatch.setattr(cli.click, "confirm", lambda *args, **kwargs: True)
        run = runner()

        result = run.invoke(cli.main, ["services", "buy", "render_variant", "--qty", "2", "--yes", "--node", BOTTUBE])

        assert_ok(result)
        assert "5 x 2 = 10 RTC" in result.output

    def test_services_buy_402_insufficient_balance(self, services_env, monkeypatch):
        routes = {
            ("GET", "/api/rtc/services"): httpx.Response(200, json=SERVICES_RESPONSE),
            ("POST", "/api/rtc/pay"): httpx.Response(402, json={"error": "insufficient balance"}),
        }
        client, log = patch_cli(monkeypatch, routes)
        run = runner()

        result = run.invoke(cli.main, ["services", "buy", "inference_single", "--yes", "--node", BOTTUBE])

        assert_clean(result, exit_code=1, needle="insufficient balance")
        assert ("POST", "/api/rtc/pay") in log.paths()

    def test_services_buy_unknown_service_exits_1(self, services_env, monkeypatch):
        routes = {("GET", "/api/rtc/services"): httpx.Response(200, json={"services": [{"service_key": "other"}]})}
        client, log = patch_cli(monkeypatch, routes)
        run = runner()

        result = run.invoke(cli.main, ["services", "buy", "inference_single", "--yes", "--node", BOTTUBE])

        assert_clean(result, exit_code=1, needle="unknown service")
        assert ("POST", "/api/rtc/pay") not in log.paths()

    def test_services_buy_quantity_over_cap_exits_1(self, services_env, monkeypatch):
        routes = {
            ("GET", "/api/rtc/services"): httpx.Response(200, json=SERVICES_RESPONSE),
            ("POST", "/api/rtc/pay"): httpx.Response(400, json={"error": "quantity over cap"}),
        }
        client, _log = patch_cli(monkeypatch, routes)
        run = runner()

        result = run.invoke(cli.main, ["services", "buy", "inference_single", "--qty", "9001", "--yes", "--node", BOTTUBE])

        assert_clean(result, exit_code=1)
        combined = result.output + stderr_of(result)
        assert "cap" in combined.lower() or "quantity" in combined.lower()

    def test_services_buy_bad_quantity_exits_1_before_network(self, services_env, monkeypatch):
        routes = {("GET", "/api/rtc/services"): httpx.Response(200, json=SERVICES_RESPONSE)}
        client, log = patch_cli(monkeypatch, routes)
        run = runner()

        result = run.invoke(cli.main, ["services", "buy", "inference_single", "--qty", "0", "--yes", "--node", BOTTUBE])

        assert_clean(result, exit_code=1)
        assert ("POST", "/api/rtc/pay") not in log.paths()

    def test_services_use_success(self, services_env, monkeypatch):
        routes = {
            ("POST", "/api/rtc/use"): httpx.Response(200, json={"result": "ok", "output": "chat reply"}),
        }
        client, log = patch_cli(monkeypatch, routes)
        run = runner()

        result = run.invoke(cli.main, ["services", "use", "tok-abc", "prompt=hello", "--node", BOTTUBE, "--json"])

        assert_ok(result)
        body = json.loads(result.output.strip())
        assert body["result"] == "ok"
        method, path, payload = log.requests[-1]
        assert (method, path) == ("POST", "/api/rtc/use")
        assert payload["service_token"] == "tok-abc"
        assert payload["prompt"] == "hello"

    def test_services_use_expired_token_exits_1(self, services_env, monkeypatch):
        routes = {
            ("POST", "/api/rtc/use"): httpx.Response(400, json={"error": "token expired"}),
        }
        client, _log = patch_cli(monkeypatch, routes)
        run = runner()

        result = run.invoke(cli.main, ["services", "use", "tok-expired", "--node", BOTTUBE])

        assert_clean(result, exit_code=1, needle="expired")

    def test_services_purchases_json_parses(self, services_env, monkeypatch):
        routes = {
            ("GET", "/api/rtc/purchases"): httpx.Response(
                200, json=[{"purchase_id": "pur-1", "service_key": "inference_single", "price_rtc": "3"}]
            )
        }
        client, _log = patch_cli(monkeypatch, routes)
        run = runner()

        result = run.invoke(cli.main, ["services", "purchases", "--node", BOTTUBE, "--json"])

        assert_ok(result)
        purchases = json.loads(result.output.strip())
        assert isinstance(purchases, list) and len(purchases) == 1
        assert purchases[0]["purchase_id"] == "pur-1"
        assert purchases[0]["price_rtc_micro"] == 3_000_000

    def test_services_no_api_key_flag_exists(self):
        # The API key must never be a CLI flag (shell-history rule).
        for cmd in ("list", "buy", "use", "purchases"):
            params = [p.name for p in cli.main.commands["services"].commands[cmd].params]
            assert "api_key" not in params, f"{cmd} must not take an api_key flag"