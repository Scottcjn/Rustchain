# SPDX-License-Identifier: MIT
"""Tests for the BoTTube RTC service marketplace SDK + CLI (#17183).

Command -> test mapping:
  list_services()          -> TestListServices
  pay()                    -> TestPay
  use()                    -> TestUse
  purchases()              -> TestPurchases
  rustchain services list  -> TestServicesCli.test_list_*
  rustchain services buy   -> TestServicesCli.test_buy_*
  rustchain services use   -> TestServicesCli.test_use_*
  rustchain services purchases -> TestServicesCli.test_purchases_*

All HTTP is mocked at ``urllib.request.urlopen``; no network, no real RTC.
"""

import io
import json
import unittest
from decimal import Decimal
from unittest.mock import MagicMock, Mock, patch
from urllib.error import HTTPError, URLError

from click.testing import CliRunner

from rustchain_sdk import cli
from rustchain_sdk.bottube import BoTTubeClient
from rustchain_sdk.bottube.exceptions import (
    APIError,
    AuthenticationError,
    ExpiredTokenError,
    InsufficientBalanceError,
    InvalidTokenError,
    QuantityLimitError,
    ServiceBusyError,
    TokenExhaustedError,
    UnknownServiceError,
)

SERVICES_BODY = {
    "note": "Pay with RTC. Need RTC? Top up at /credits",
    "services": [
        {
            "service_key": "pro_api_day",
            "name": "Pro API Day Pass",
            "description": "24-hour access",
            "price_rtc": 10.0,
            "ttl_hours": 24.0,
            "uses": 1000,
        },
        {
            "service_key": "inference_single",
            "name": "POWER8 Deep Chat",
            "description": "One chat request to GPT-OSS 120B",
            "price_rtc": 3.0,
            "ttl_hours": 0.1,
            "uses": 1,
        },
    ],
}

PAY_BODY = {
    "ok": True,
    "service": "POWER8 Deep Chat",
    "service_key": "inference_single",
    "amount_rtc": 3.0,
    "service_token": "tok-secret-123",
    "expires_at": 1797547200.0,
    "expires_in_hours": 0.1,
    "uses_remaining": 1,
    "balance_remaining": 42.5,
    "note": "Store this token — it will not be shown again",
}

USE_BODY = {
    "ok": True,
    "service_key": "inference_single",
    "uses_remaining": 0,
    "expires_at": 1797547200.0,
}

PURCHASES_BODY = {
    "purchases": [
        {
            "service_key": "inference_single",
            "quantity": 1,
            "amount_rtc": 3.0,
            "status": "active",
            "uses_total": 1,
            "uses_remaining": 1,
            "created_at": 1797543600.0,
            "expires_at": 1797547200.0,
        }
    ],
    "balance": 42.5,
}


def _ok_response(body):
    mock = MagicMock()
    mock.read.return_value = json.dumps(body).encode()
    mock.__enter__ = Mock(return_value=mock)
    mock.__exit__ = Mock(return_value=None)
    return mock


def _http_error(code, body):
    return HTTPError(
        url="https://bottube.ai/api/rtc/pay",
        code=code,
        msg="error",
        hdrs=None,
        fp=io.BytesIO(json.dumps(body).encode()),
    )


class TestListServices(unittest.TestCase):
    @patch("rustchain_sdk.bottube.client.urllib.request.urlopen")
    def test_list_services_decimal_prices(self, mock_urlopen):
        mock_urlopen.return_value = _ok_response(SERVICES_BODY)
        services = BoTTubeClient().list_services()
        self.assertEqual([s.service_key for s in services], ["pro_api_day", "inference_single"])
        self.assertEqual(services[0].price_rtc, Decimal("10"))
        self.assertIsInstance(services[1].price_rtc, Decimal)
        self.assertEqual(services[1].ttl_hours, Decimal("0.1"))
        self.assertEqual(services[1].uses, 1)
        req = mock_urlopen.call_args[0][0]
        self.assertEqual(req.full_url, "https://bottube.ai/api/rtc/services")
        self.assertEqual(req.get_method(), "GET")

    @patch("rustchain_sdk.bottube.client.urllib.request.urlopen")
    def test_list_services_connection_error(self, mock_urlopen):
        mock_urlopen.side_effect = URLError("refused")
        with self.assertRaises(APIError):
            BoTTubeClient().list_services()


class TestPay(unittest.TestCase):
    @patch("rustchain_sdk.bottube.client.urllib.request.urlopen")
    def test_pay_success_sends_api_key_header_and_body(self, mock_urlopen):
        mock_urlopen.return_value = _ok_response(PAY_BODY)
        purchase = BoTTubeClient(api_key="key-1").pay("inference_single", quantity=2)
        self.assertEqual(purchase.amount_rtc, Decimal("3"))
        self.assertEqual(purchase.balance_remaining, Decimal("42.5"))
        self.assertEqual(purchase.service_token, "tok-secret-123")
        self.assertNotIn("tok-secret-123", repr(purchase))
        req = mock_urlopen.call_args[0][0]
        self.assertEqual(req.get_header("X-api-key"), "key-1")
        self.assertEqual(
            json.loads(req.data.decode()),
            {"service_key": "inference_single", "quantity": 2},
        )

    @patch("rustchain_sdk.bottube.client.urllib.request.urlopen")
    def test_pay_insufficient_balance_402(self, mock_urlopen):
        mock_urlopen.side_effect = _http_error(402, {
            "error": "Insufficient RTC balance",
            "balance": 1.5,
            "cost": 3.0,
            "need": 1.5,
            "hint": "Top up at /credits or earn through mining",
        })
        with self.assertRaises(InsufficientBalanceError) as ctx:
            BoTTubeClient(api_key="k").pay("inference_single")
        self.assertEqual(ctx.exception.balance, Decimal("1.5"))
        self.assertEqual(ctx.exception.cost, Decimal("3"))
        self.assertEqual(ctx.exception.need, Decimal("1.5"))
        self.assertEqual(ctx.exception.status_code, 402)

    @patch("rustchain_sdk.bottube.client.urllib.request.urlopen")
    def test_pay_unknown_service(self, mock_urlopen):
        mock_urlopen.side_effect = _http_error(400, {
            "error": "Unknown service: nope",
            "available": ["pro_api_day", "inference_single"],
        })
        with self.assertRaises(UnknownServiceError) as ctx:
            BoTTubeClient(api_key="k").pay("nope")
        self.assertEqual(ctx.exception.available, ["pro_api_day", "inference_single"])

    def test_pay_quantity_client_side_bounds(self):
        client = BoTTubeClient(api_key="k")
        for bad in (0, -1, 101, 1.5, "2", True):
            with self.assertRaises(QuantityLimitError):
                client.pay("inference_single", quantity=bad)

    @patch("rustchain_sdk.bottube.client.urllib.request.urlopen")
    def test_pay_quantity_server_400(self, mock_urlopen):
        mock_urlopen.side_effect = _http_error(
            400, {"error": "quantity must be between 1 and 100"}
        )
        with self.assertRaises(QuantityLimitError):
            BoTTubeClient(api_key="k").pay("inference_single", quantity=100)

    def test_pay_requires_api_key(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(AuthenticationError):
                BoTTubeClient().pay("inference_single")

    @patch("rustchain_sdk.bottube.client.urllib.request.urlopen")
    def test_pay_401(self, mock_urlopen):
        mock_urlopen.side_effect = _http_error(
            401, {"error": "Unauthorized — X-API-Key required"}
        )
        with self.assertRaises(AuthenticationError):
            BoTTubeClient(api_key="bad").pay("inference_single")


class TestUse(unittest.TestCase):
    @patch("rustchain_sdk.bottube.client.urllib.request.urlopen")
    def test_use_success_forwards_payload(self, mock_urlopen):
        mock_urlopen.return_value = _ok_response(USE_BODY)
        result = BoTTubeClient().use("tok", prompt="hello")
        self.assertEqual(result.uses_remaining, 0)
        req = mock_urlopen.call_args[0][0]
        self.assertEqual(
            json.loads(req.data.decode()),
            {"prompt": "hello", "service_token": "tok"},
        )

    @patch("rustchain_sdk.bottube.client.urllib.request.urlopen")
    def test_use_expired_token(self, mock_urlopen):
        mock_urlopen.side_effect = _http_error(410, {"error": "Token expired"})
        with self.assertRaises(ExpiredTokenError):
            BoTTubeClient().use("tok")

    @patch("rustchain_sdk.bottube.client.urllib.request.urlopen")
    def test_use_exhausted_token(self, mock_urlopen):
        mock_urlopen.side_effect = _http_error(410, {"error": "No uses remaining"})
        with self.assertRaises(TokenExhaustedError):
            BoTTubeClient().use("tok")

    @patch("rustchain_sdk.bottube.client.urllib.request.urlopen")
    def test_use_invalid_token(self, mock_urlopen):
        mock_urlopen.side_effect = _http_error(404, {"error": "Invalid or expired token"})
        with self.assertRaises(InvalidTokenError):
            BoTTubeClient().use("tok")

    @patch("rustchain_sdk.bottube.client.urllib.request.urlopen")
    def test_use_busy(self, mock_urlopen):
        mock_urlopen.side_effect = _http_error(
            503, {"error": "Service temporarily busy — please retry"}
        )
        with self.assertRaises(ServiceBusyError):
            BoTTubeClient().use("tok")

    def test_use_empty_token(self):
        with self.assertRaises(InvalidTokenError):
            BoTTubeClient().use("")


class TestPurchases(unittest.TestCase):
    @patch("rustchain_sdk.bottube.client.urllib.request.urlopen")
    def test_purchases_success(self, mock_urlopen):
        mock_urlopen.return_value = _ok_response(PURCHASES_BODY)
        result = BoTTubeClient(api_key="k").purchases()
        self.assertEqual(result.balance, Decimal("42.5"))
        self.assertEqual(result.purchases[0].amount_rtc, Decimal("3"))
        self.assertEqual(result.purchases[0].status, "active")
        req = mock_urlopen.call_args[0][0]
        self.assertEqual(req.get_header("X-api-key"), "k")

    @patch("rustchain_sdk.bottube.client.urllib.request.urlopen")
    def test_purchases_401(self, mock_urlopen):
        mock_urlopen.side_effect = _http_error(401, {"error": "Unauthorized"})
        with self.assertRaises(AuthenticationError):
            BoTTubeClient(api_key="bad").purchases()


class _FakeClient:
    """Stand-in for BoTTubeClient in CLI tests (records calls)."""

    def __init__(self, trace, **kwargs):
        self.trace = trace
        trace.append(["client", kwargs])

    def list_services(self):
        from rustchain_sdk.bottube.client import Service

        return [Service.from_dict(row) for row in SERVICES_BODY["services"]]

    def pay(self, service_key, quantity=1):
        from rustchain_sdk.bottube.client import Purchase

        self.trace.append(["pay", service_key, quantity])
        return Purchase.from_dict(PAY_BODY)

    def use(self, token, **payload):
        from rustchain_sdk.bottube.client import UseResult

        self.trace.append(["use", token, payload])
        return UseResult.from_dict(USE_BODY)

    def purchases(self):
        from rustchain_sdk.bottube.client import PurchasesResult

        return PurchasesResult.from_dict(PURCHASES_BODY)


class TestServicesCli(unittest.TestCase):
    def setUp(self):
        self.runner = CliRunner()
        self.trace = []
        self.orig_client = cli.BoTTubeClient
        trace = self.trace
        cli.BoTTubeClient = lambda **kw: _FakeClient(trace, **kw)

    def tearDown(self):
        cli.BoTTubeClient = self.orig_client

    def test_list_json(self):
        result = self.runner.invoke(cli.main, ["services", "list", "--json"])
        self.assertEqual(result.exit_code, 0, result.output)
        data = json.loads(result.output)
        self.assertEqual(data[1]["service_key"], "inference_single")
        self.assertEqual(data[1]["price_rtc"], "3")

    def test_list_human(self):
        result = self.runner.invoke(cli.main, ["services", "list"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("inference_single", result.output)
        self.assertIn("3 RTC", result.output)

    def test_buy_yes_skips_prompt(self):
        result = self.runner.invoke(
            cli.main, ["services", "buy", "inference_single", "--qty", "2", "--yes"]
        )
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn(["pay", "inference_single", 2], self.trace)
        self.assertIn("tok-secret-123", result.output)

    def test_buy_confirm_prompt_shows_total_and_aborts(self):
        result = self.runner.invoke(
            cli.main, ["services", "buy", "pro_api_day", "--qty", "3"], input="n\n"
        )
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("10 RTC × 3 = 30 RTC", result.output)
        self.assertNotIn("pay", [t[0] for t in self.trace])

    def test_buy_unknown_service(self):
        result = self.runner.invoke(cli.main, ["services", "buy", "nope", "--yes"])
        self.assertEqual(result.exit_code, 1)
        self.assertIn("Unknown service: nope", result.output)
        self.assertIn("inference_single", result.output)

    def test_buy_json(self):
        result = self.runner.invoke(
            cli.main, ["services", "buy", "inference_single", "--yes", "--json"]
        )
        self.assertEqual(result.exit_code, 0, result.output)
        data = json.loads(result.output)
        self.assertEqual(data["amount_rtc"], "3")
        self.assertEqual(data["service_token"], "tok-secret-123")

    def test_use_with_data(self):
        result = self.runner.invoke(
            cli.main,
            ["services", "use", "tok", "--data", "prompt=hello", "--data", "n=2", "--json"],
        )
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn(["use", "tok", {"prompt": "hello", "n": 2}], self.trace)

    def test_use_token_from_env(self):
        result = self.runner.invoke(
            cli.main, ["services", "use"], env={"BOTTUBE_SERVICE_TOKEN": "env-tok"}
        )
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn(["use", "env-tok", {}], self.trace)

    def test_use_missing_token(self):
        result = self.runner.invoke(cli.main, ["services", "use"], env={})
        self.assertEqual(result.exit_code, 1)
        self.assertIn("No service token", result.output)

    def test_purchases_json(self):
        result = self.runner.invoke(cli.main, ["services", "purchases", "--json"])
        self.assertEqual(result.exit_code, 0, result.output)
        data = json.loads(result.output)
        self.assertEqual(data["balance"], "42.5")
        self.assertEqual(data["purchases"][0]["service_key"], "inference_single")


if __name__ == "__main__":
    unittest.main()
