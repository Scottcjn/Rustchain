# SPDX-License-Identifier: MIT
"""Tests for the BoTTube RTC spend surface (bounty #17183).

Covers ``BoTTubeClient.list_services`` / ``pay`` / ``use`` / ``purchases`` and
the ``rustchain services`` CLI group, with ``httpx.MockTransport`` behind the
real ``BoTTubeClient`` and ``CliRunner`` for the commands. No live network.

The fixtures copy the response shapes of BoTTube's ``rtc_services.py``:
``/api/rtc/services`` returns ``{"services": [...]}`` with float ``price_rtc``;
``/api/rtc/pay`` reads ``service_key`` + ``quantity`` and identifies the buyer
from the ``X-API-Key`` header; errors are ``{"error": "..."}``.

Rules pinned here:
- ``/api/rtc/*`` requests carry ``X-API-Key`` and never ``Authorization``.
- prices are ``Decimal`` RTC plus an exact ``int`` of micro-RTC, never float.
- the ``pay`` body is exactly ``{"service_key", "quantity"}``.
- ``pay`` refuses (no POST) on an unknown service, on a failed listing
  lookup, and when the listed price differs from the expected price.
- error paths exit 1 with a clean stderr message and never a traceback.
"""

import json
from decimal import Decimal

import httpx
import pytest
from click.testing import CliRunner

from rustchain_sdk import cli
from rustchain_sdk.bottube import (
    AuthenticationError,
    BoTTubeClient,
    PriceMismatchError,
    Purchase,
    PurchaseReceipt,
    Service,
    UseResult,
)
from rustchain_sdk.bottube.exceptions import (
    APIError,
    InsufficientBalanceError,
    QuantityCapError,
    TokenExpiredError,
    UnknownServiceError,
)

BOTTUBE = "https://bottube.fixture.test"
API_KEY = "fixture-api-key"

SERVICES = [
    {
        "service_key": "inference_single",
        "name": "POWER8 Deep Chat",
        "description": "One chat request",
        "price_rtc": 3.0,
        "ttl_hours": 1.0,
        "uses": 1,
    },
    {"service_key": "pro_api_day", "name": "Pro API Day Pass", "price_rtc": 10.0, "ttl_hours": 24.0, "uses": 1000},
    {"service_key": "render_variant", "name": "AI Video Variant / Retry", "price_rtc": 5.0, "ttl_hours": 1.0, "uses": 1},
]

SERVICES_RESPONSE = {"note": "Pay with RTC.", "services": SERVICES}

PAY_OK = {
    "ok": True,
    "service": "POWER8 Deep Chat",
    "service_key": "inference_single",
    "amount_rtc": 3.0,
    "service_token": "tok-abc",
    "expires_at": 1798765432.0,
    "expires_in_hours": 1.0,
    "uses_remaining": 1,
    "balance_remaining": 7.5,
    "note": "Store this token — it will not be shown again",
}

PURCHASES_RESPONSE = {
    "purchases": [
        {
            "service_key": "inference_single",
            "quantity": 1,
            "amount_rtc": 3.0,
            "status": "active",
            "uses_total": 1,
            "uses_remaining": 1,
            "created_at": 1798761832.0,
            "expires_at": 1798765432.0,
        }
    ],
    "balance": 7.5,
}


class TransportLog:
    def __init__(self):
        self.requests = []  # (method, path, body, headers)

    def paths(self):
        return [(m, p) for (m, p, _b, _h) in self.requests]

    def last(self):
        return self.requests[-1]


def mk_client(routes, base_url=BOTTUBE, api_key=API_KEY):
    """Real BoTTubeClient whose transport is an httpx.MockTransport."""
    log = TransportLog()

    def handler(request):
        body = None
        if request.content:
            try:
                body = json.loads(request.content)
            except ValueError:
                body = request.content.decode("utf-8", errors="replace")
        log.requests.append((request.method, request.url.path, body, dict(request.headers)))
        route = routes.get((request.method, request.url.path))
        if route is None:
            return httpx.Response(404, json={"error": f"no fixture route for {request.url.path}"})
        if isinstance(route, Exception):
            raise route
        return route

    client = BoTTubeClient(base_url=base_url, api_key=api_key)
    client._http = httpx.Client(base_url=base_url, transport=httpx.MockTransport(handler))
    return client, log


def patch_cli(monkeypatch, routes, base_url=BOTTUBE, api_key=API_KEY):
    client, log = mk_client(routes, base_url=base_url, api_key=api_key)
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
    # The API key comes from the env (BOTTUBE_API_KEY), never a CLI flag.
    monkeypatch.setenv("BOTTUBE_API_KEY", API_KEY)


def pay_routes(pay_response=None):
    return {
        ("GET", "/api/rtc/services"): httpx.Response(200, json=SERVICES_RESPONSE),
        ("POST", "/api/rtc/pay"): pay_response or httpx.Response(200, json=PAY_OK),
    }


# ---------------------------------------------------------------------------
# Auth header
# ---------------------------------------------------------------------------
class TestRtcAuthHeader:
    def test_pay_sends_x_api_key_and_no_bearer(self):
        client, log = mk_client(pay_routes())

        client.pay("inference_single")

        for _method, path, _body, headers in log.requests:
            assert headers.get("x-api-key") == API_KEY, f"{path} lacks X-API-Key"
            assert "authorization" not in headers, f"{path} must not send Authorization"

    def test_purchases_sends_x_api_key(self):
        client, log = mk_client({("GET", "/api/rtc/purchases"): httpx.Response(200, json=PURCHASES_RESPONSE)})

        client.purchases()

        _m, _p, _b, headers = log.last()
        assert headers.get("x-api-key") == API_KEY
        assert "authorization" not in headers

    def test_real_transport_client_has_no_bearer_default_header(self):
        client = BoTTubeClient(base_url=BOTTUBE, api_key=API_KEY)
        http = client._get_http()
        try:
            assert "authorization" not in http.headers
            assert client._rtc_headers()["X-API-Key"] == API_KEY
        finally:
            http.close()

    def test_pay_without_api_key_fails_before_network(self):
        client, log = mk_client(pay_routes(), api_key=None)
        with pytest.raises(AuthenticationError) as exc_info:
            client.pay("inference_single")
        assert "BOTTUBE_API_KEY" in str(exc_info.value)
        assert log.requests == []

    def test_purchases_without_api_key_fails_before_network(self):
        client, log = mk_client({}, api_key=None)
        with pytest.raises(AuthenticationError) as exc_info:
            client.purchases()
        assert "BOTTUBE_API_KEY" in str(exc_info.value)
        assert log.requests == []

    def test_401_maps_to_authentication_error_naming_the_env_var(self):
        routes = pay_routes(httpx.Response(401, json={"error": "Unauthorized — X-API-Key required"}))
        client, _log = mk_client(routes)
        with pytest.raises(AuthenticationError) as exc_info:
            client.pay("inference_single")
        message = str(exc_info.value)
        assert "401" in message and "BOTTUBE_API_KEY" in message

    def test_list_services_is_public_no_key_needed(self):
        routes = {("GET", "/api/rtc/services"): httpx.Response(200, json=SERVICES_RESPONSE)}
        client, log = mk_client(routes, api_key=None)
        assert len(client.list_services()) == 3
        assert "x-api-key" not in log.last()[3]


# ---------------------------------------------------------------------------
# Client methods
# ---------------------------------------------------------------------------
class TestBottubeClientServices:
    def test_list_services_returns_typed_decimal_prices(self):
        routes = {("GET", "/api/rtc/services"): httpx.Response(200, json=SERVICES_RESPONSE)}
        client, log = mk_client(routes)

        services = client.list_services()

        assert log.paths() == [("GET", "/api/rtc/services")]
        assert len(services) == 3 and all(isinstance(s, Service) for s in services)
        inference = next(s for s in services if s.service_key == "inference_single")
        assert isinstance(inference.price_rtc, Decimal)
        assert inference.price_rtc == Decimal("3")
        assert isinstance(inference.price_micro_rtc, int) and not isinstance(inference.price_micro_rtc, bool)
        assert inference.price_micro_rtc == 3_000_000
        assert inference.name == "POWER8 Deep Chat"
        assert inference.uses == 1 and inference.ttl_hours == 1.0
        assert inference.raw["price_rtc"] == 3.0  # server object kept unchanged
        pro = next(s for s in services if s.service_key == "pro_api_day")
        assert pro.price_rtc == Decimal("10") and pro.price_micro_rtc == 10_000_000

    def test_service_to_dict_has_no_float_money(self):
        routes = {("GET", "/api/rtc/services"): httpx.Response(200, json=SERVICES_RESPONSE)}
        client, _log = mk_client(routes)
        d = client.list_services()[0].to_dict()
        assert d["price_rtc"] == "3" and d["price_micro_rtc"] == 3_000_000
        json.dumps(d)

    def test_list_services_skips_entries_without_key_or_price(self):
        body = {"services": [{"foo": "bar"}, {"service_key": "no_price"}, {"service_key": "bad", "price_rtc": "abc"}, SERVICES[0]]}
        client, _log = mk_client({("GET", "/api/rtc/services"): httpx.Response(200, json=body)})
        services = client.list_services()
        assert [s.service_key for s in services] == ["inference_single"]

    def test_list_services_rejects_non_list_payload(self):
        client, _log = mk_client({("GET", "/api/rtc/services"): httpx.Response(200, json={"services": "nope"})})
        with pytest.raises(APIError):
            client.list_services()

    def test_pay_body_is_exactly_service_key_and_quantity(self):
        client, log = mk_client(pay_routes())

        receipt = client.pay("inference_single", quantity=1, expected_price_micro=3_000_000)

        method, path, payload, _h = log.last()
        assert (method, path) == ("POST", "/api/rtc/pay")
        assert payload == {"service_key": "inference_single", "quantity": 1}
        assert isinstance(receipt, PurchaseReceipt)
        assert receipt.service_token == "tok-abc"
        assert receipt.amount_rtc == Decimal("3") and receipt.amount_micro_rtc == 3_000_000
        assert receipt.balance_remaining_rtc == Decimal("7.5")
        assert receipt.uses_remaining == 1
        assert receipt.to_dict()["amount_rtc"] == "3"

    def test_pay_checks_listing_first(self):
        client, log = mk_client(pay_routes())
        client.pay("inference_single")
        assert log.paths() == [("GET", "/api/rtc/services"), ("POST", "/api/rtc/pay")]

    def test_pay_refuses_when_listed_price_differs(self):
        client, log = mk_client(pay_routes())
        with pytest.raises(PriceMismatchError) as exc_info:
            client.pay("inference_single", expected_price_micro=2_000_000)
        assert "nothing was bought" in str(exc_info.value)
        assert ("POST", "/api/rtc/pay") not in log.paths()

    def test_pay_does_not_swallow_failed_listing(self):
        routes = {
            ("GET", "/api/rtc/services"): httpx.Response(500, json={"error": "boom"}),
            ("POST", "/api/rtc/pay"): httpx.Response(200, json=PAY_OK),
        }
        client, log = mk_client(routes)
        with pytest.raises(APIError):
            client.pay("inference_single")
        assert ("POST", "/api/rtc/pay") not in log.paths()

    def test_pay_unknown_service_refused_without_post(self):
        client, log = mk_client(pay_routes())
        with pytest.raises(UnknownServiceError):
            client.pay("nope")
        assert ("POST", "/api/rtc/pay") not in log.paths()

    def test_pay_server_unknown_service_400(self):
        routes = pay_routes(httpx.Response(400, json={"error": "Unknown service: inference_single", "available": []}))
        client, _log = mk_client(routes)
        with pytest.raises(UnknownServiceError):
            client.pay("inference_single")

    @pytest.mark.parametrize("bad", [0, -1, True, 1.5, "2"])
    def test_pay_bad_quantity_raises_before_network(self, bad):
        client, log = mk_client(pay_routes())
        with pytest.raises(QuantityCapError):
            client.pay("inference_single", quantity=bad)
        assert log.requests == []

    def test_pay_402_insufficient_balance(self):
        routes = pay_routes(httpx.Response(402, json={"error": "Insufficient RTC balance", "balance": 1.0, "cost": 3.0}))
        client, _log = mk_client(routes)
        with pytest.raises(InsufficientBalanceError) as exc_info:
            client.pay("inference_single")
        assert exc_info.value.status_code == 402

    def test_pay_quantity_over_server_cap(self):
        routes = pay_routes(httpx.Response(400, json={"error": "quantity must be between 1 and 100", "got": 9001}))
        client, _log = mk_client(routes)
        with pytest.raises(QuantityCapError):
            client.pay("inference_single", quantity=9001)

    def test_use_success(self):
        ok = {"ok": True, "service_key": "inference_single", "uses_remaining": 0, "expires_at": 1798765432.0}
        client, log = mk_client({("POST", "/api/rtc/use"): httpx.Response(200, json=ok)})

        result = client.use("tok-abc", prompt="hello")

        assert isinstance(result, UseResult)
        assert result.service_key == "inference_single" and result.uses_remaining == 0
        method, path, payload, _h = log.last()
        assert (method, path) == ("POST", "/api/rtc/use")
        assert payload == {"service_token": "tok-abc", "prompt": "hello"}

    @pytest.mark.parametrize(
        "status,error",
        [(410, "Token expired"), (410, "No uses remaining"), (404, "Invalid or expired token")],
    )
    def test_use_dead_token(self, status, error):
        client, _log = mk_client({("POST", "/api/rtc/use"): httpx.Response(status, json={"error": error})})
        with pytest.raises(TokenExpiredError):
            client.use("tok-dead")

    def test_purchases_returns_typed_rows(self):
        client, log = mk_client({("GET", "/api/rtc/purchases"): httpx.Response(200, json=PURCHASES_RESPONSE)})

        purchases = client.purchases()

        assert log.paths() == [("GET", "/api/rtc/purchases")]
        assert len(purchases) == 1 and isinstance(purchases[0], Purchase)
        p = purchases[0]
        assert p.service_key == "inference_single" and p.quantity == 1 and p.status == "active"
        assert p.amount_rtc == Decimal("3") and p.amount_micro_rtc == 3_000_000
        assert p.to_dict()["amount_rtc"] == "3"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
class TestServicesCLI:
    def test_services_group_registered(self):
        assert "services" in cli.main.commands

    def test_services_list_json(self, services_env, monkeypatch):
        routes = {("GET", "/api/rtc/services"): httpx.Response(200, json=SERVICES_RESPONSE)}
        patch_cli(monkeypatch, routes)

        result = runner().invoke(cli.main, ["services", "list", "--node", BOTTUBE, "--json"])

        assert_ok(result)
        services = json.loads(result.output.strip())
        assert len(services) == 3
        assert services[0]["price_rtc"] == "3" and services[0]["price_micro_rtc"] == 3_000_000

    def test_services_list_text(self, services_env, monkeypatch):
        routes = {("GET", "/api/rtc/services"): httpx.Response(200, json=SERVICES_RESPONSE)}
        patch_cli(monkeypatch, routes)
        result = runner().invoke(cli.main, ["services", "list", "--node", BOTTUBE])
        assert_ok(result)
        assert "inference_single" in result.output and "3 RTC" in result.output

    def test_services_buy_yes_skips_confirmation(self, services_env, monkeypatch):
        _client, log = patch_cli(monkeypatch, pay_routes())
        confirm_calls = []
        monkeypatch.setattr(cli.click, "confirm", lambda *args, **kwargs: confirm_calls.append(args) or True)

        result = runner().invoke(
            cli.main, ["services", "buy", "inference_single", "--qty", "1", "--yes", "--node", BOTTUBE, "--json"]
        )

        assert_ok(result)
        assert confirm_calls == [], "confirmation prompt should be skipped with --yes"
        assert "tok-abc" in result.output
        method, path, payload, headers = log.last()
        assert (method, path) == ("POST", "/api/rtc/pay")
        assert payload == {"service_key": "inference_single", "quantity": 1}
        assert headers.get("x-api-key") == API_KEY

    def test_services_buy_asks_for_confirmation_without_yes(self, services_env, monkeypatch):
        _client, log = patch_cli(monkeypatch, pay_routes())

        result = runner().invoke(cli.main, ["services", "buy", "inference_single", "--node", BOTTUBE], input="n\n")

        assert result.exit_code != 0
        assert ("POST", "/api/rtc/pay") not in log.paths()

    def test_services_buy_prints_price_times_qty(self, services_env, monkeypatch):
        two = dict(PAY_OK, service_key="render_variant", amount_rtc=10.0, uses_remaining=2)
        patch_cli(monkeypatch, pay_routes(httpx.Response(200, json=two)))

        result = runner().invoke(cli.main, ["services", "buy", "render_variant", "--qty", "2", "--yes", "--node", BOTTUBE])

        assert_ok(result)
        assert "5 x 2 = 10 RTC" in result.output
        assert "for 10 RTC" in result.output

    def test_services_buy_refuses_when_price_changes_after_display(self, services_env, monkeypatch):
        calls = {"n": 0}
        log = TransportLog()

        def handler(request):
            log.requests.append((request.method, request.url.path, None, dict(request.headers)))
            if request.url.path == "/api/rtc/services":
                calls["n"] += 1
                services = [dict(s) for s in SERVICES]
                if calls["n"] > 1:
                    services[0]["price_rtc"] = 30.0  # price raised after the user saw 3
                return httpx.Response(200, json={"services": services})
            return httpx.Response(200, json=PAY_OK)

        client = BoTTubeClient(base_url=BOTTUBE, api_key=API_KEY)
        client._http = httpx.Client(base_url=BOTTUBE, transport=httpx.MockTransport(handler))
        monkeypatch.setattr(cli, "BoTTubeClient", lambda **kwargs: client)

        result = runner().invoke(cli.main, ["services", "buy", "inference_single", "--yes", "--node", BOTTUBE])

        assert_clean(result, exit_code=1, needle="price changed")
        assert ("POST", "/api/rtc/pay") not in log.paths()

    def test_services_buy_402_insufficient_balance(self, services_env, monkeypatch):
        routes = pay_routes(httpx.Response(402, json={"error": "Insufficient RTC balance"}))
        _client, log = patch_cli(monkeypatch, routes)

        result = runner().invoke(cli.main, ["services", "buy", "inference_single", "--yes", "--node", BOTTUBE])

        assert_clean(result, exit_code=1, needle="insufficient balance")
        assert ("POST", "/api/rtc/pay") in log.paths()

    def test_services_buy_401_tells_user_to_set_key(self, services_env, monkeypatch):
        routes = pay_routes(httpx.Response(401, json={"error": "Unauthorized — X-API-Key required"}))
        patch_cli(monkeypatch, routes)

        result = runner().invoke(cli.main, ["services", "buy", "inference_single", "--yes", "--node", BOTTUBE])

        assert_clean(result, exit_code=1, needle="BOTTUBE_API_KEY")

    def test_services_buy_without_key_exits_before_post(self, monkeypatch):
        monkeypatch.delenv("BOTTUBE_API_KEY", raising=False)
        _client, log = patch_cli(monkeypatch, pay_routes(), api_key=None)

        result = runner().invoke(cli.main, ["services", "buy", "inference_single", "--yes", "--node", BOTTUBE])

        assert_clean(result, exit_code=1, needle="BOTTUBE_API_KEY")
        assert ("POST", "/api/rtc/pay") not in log.paths()

    def test_services_buy_unknown_service_exits_1(self, services_env, monkeypatch):
        _client, log = patch_cli(monkeypatch, pay_routes())

        result = runner().invoke(cli.main, ["services", "buy", "nope", "--yes", "--node", BOTTUBE])

        assert_clean(result, exit_code=1, needle="unknown service")
        assert ("POST", "/api/rtc/pay") not in log.paths()

    def test_services_buy_quantity_over_cap_exits_1(self, services_env, monkeypatch):
        routes = pay_routes(httpx.Response(400, json={"error": "quantity must be between 1 and 100", "got": 9001}))
        patch_cli(monkeypatch, routes)

        result = runner().invoke(
            cli.main, ["services", "buy", "inference_single", "--qty", "9001", "--yes", "--node", BOTTUBE]
        )

        assert_clean(result, exit_code=1, needle="quantity")

    def test_services_buy_bad_quantity_exits_1_before_network(self, services_env, monkeypatch):
        _client, log = patch_cli(monkeypatch, pay_routes())

        result = runner().invoke(cli.main, ["services", "buy", "inference_single", "--qty", "0", "--yes", "--node", BOTTUBE])

        assert_clean(result, exit_code=1, needle="quantity")
        assert log.requests == []

    def test_services_use_success(self, services_env, monkeypatch):
        ok = {"ok": True, "service_key": "inference_single", "uses_remaining": 0, "expires_at": 1798765432.0}
        _client, log = patch_cli(monkeypatch, {("POST", "/api/rtc/use"): httpx.Response(200, json=ok)})

        result = runner().invoke(cli.main, ["services", "use", "tok-abc", "prompt=hello", "--node", BOTTUBE, "--json"])

        assert_ok(result)
        body = json.loads(result.output.strip())
        assert body["ok"] is True and body["uses_remaining"] == 0
        _m, _p, payload, _h = log.last()
        assert payload == {"service_token": "tok-abc", "prompt": "hello"}

    def test_services_use_expired_token_exits_1(self, services_env, monkeypatch):
        patch_cli(monkeypatch, {("POST", "/api/rtc/use"): httpx.Response(410, json={"error": "Token expired"})})

        result = runner().invoke(cli.main, ["services", "use", "tok-expired", "--node", BOTTUBE])

        assert_clean(result, exit_code=1, needle="expired")

    def test_services_purchases_json(self, services_env, monkeypatch):
        patch_cli(monkeypatch, {("GET", "/api/rtc/purchases"): httpx.Response(200, json=PURCHASES_RESPONSE)})

        result = runner().invoke(cli.main, ["services", "purchases", "--node", BOTTUBE, "--json"])

        assert_ok(result)
        purchases = json.loads(result.output.strip())
        assert len(purchases) == 1
        assert purchases[0]["service_key"] == "inference_single"
        assert purchases[0]["amount_rtc"] == "3" and purchases[0]["amount_micro_rtc"] == 3_000_000

    def test_services_no_api_key_flag_exists(self):
        # The API key must never be a CLI flag (shell-history rule).
        for cmd in ("list", "buy", "use", "purchases"):
            params = [p.name for p in cli.main.commands["services"].commands[cmd].params]
            assert "api_key" not in params, f"{cmd} must not take an api_key flag"
