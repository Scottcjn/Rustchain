import pytest
import respx
import httpx
import re
import json
from unittest.mock import patch, MagicMock
from click.testing import CliRunner
from rustchain_sdk.cli import main

@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)

@pytest.fixture
def mock_wallet():
    with patch('rustchain_sdk.cli.RustChainWallet') as mock_cls:
        wallet = MagicMock()
        wallet.address = 'RTC1'
        wallet.public_key_hex = '0xpub'
        wallet.seed_phrase = ['apple'] * 12
        wallet.sign.return_value = b'dummy_signature'
        wallet.export.return_value = {"address": "RTC1", "public_key_hex": "0xpub"}
        
        def fake_sign_transfer(to_address, amount, fee, memo, chain_id):
            return {
                "from_address": wallet.address,
                "to_address": to_address,
                "amount_rtc": amount,
                "fee_rtc": fee,
                "nonce": 1,
                "signature": "dummy",
                "chain_id": chain_id or "testnet",
                "public_key": wallet.public_key_hex,
                "memo": memo or ""
            }
        wallet.sign_transfer.side_effect = fake_sign_transfer
        mock_cls.from_seed_phrase.return_value = wallet
        mock_cls.create.return_value = wallet
        yield wallet

# 1. 基础成功路径与命令覆盖
def test_help_commands(runner):
    for cmd in [['--help'], ['wallet', '--help'], ['miners', '--help']]:
        res = runner.invoke(main, cmd)
        assert res.exit_code == 0
        assert "Usage:" in res.stdout

def test_wallet_create(runner, mock_wallet):
    res = runner.invoke(main, ['wallet', 'create', '--words', '12', '--json'])
    assert res.exit_code == 0
    assert "RTC1" in res.stdout

@respx.mock
def test_wallet_balance_success(runner):
    route = respx.get("http://test/wallet/balance?address=RTC123").mock(return_value=httpx.Response(200, json={"balance": 100, "nonce": 1}))
    res = runner.invoke(main, ['wallet', 'balance', 'RTC123', '--node', 'http://test'])
    assert res.exit_code == 0
    assert route.called

@respx.mock
def test_wallet_send_success(runner, mock_wallet):
    respx.get("http://test/network/info").mock(return_value=httpx.Response(200, json={"chain_id": "testnet"}))
    route = respx.post("http://test/wallet/transfer/signed").mock(return_value=httpx.Response(200, json={"status": "success", "tx_hash": "0x123"}))
    res = runner.invoke(main, ['wallet', 'send', 'RTC1', 'RTC2', '10', '--node', 'http://test', '--seed', 'apple '*12])
    assert res.exit_code == 0
    assert route.called

@respx.mock
def test_node_success(runner):
    route = respx.get("http://test/health").mock(return_value=httpx.Response(200, json={"status": "ok"}))
    res = runner.invoke(main, ['node', '--node', 'http://test', '--json'])
    assert res.exit_code == 0
    assert route.called

@respx.mock
def test_epoch_success(runner):
    route = respx.get("http://test/epoch").mock(return_value=httpx.Response(200, json={"epoch": 1}))
    res = runner.invoke(main, ['epoch', '--node', 'http://test', '--json'])
    assert res.exit_code == 0
    assert route.called

@respx.mock
def test_miners_list_success(runner):
    route = respx.get("http://test/miners").mock(return_value=httpx.Response(200, json={"miners": []}))
    res = runner.invoke(main, ['miners', 'list', '--node', 'http://test', '--json'])
    assert res.exit_code == 0
    assert route.called

@respx.mock
def test_attest_success(runner, mock_wallet):
    route1 = respx.get("http://test/attestation/status?miner_public_key=0xpub").mock(return_value=httpx.Response(200, json={"status": "pending"}))
    route2 = respx.post("http://test/attestation/challenge").mock(return_value=httpx.Response(200, json={"challenge": "abc"}))
    route3 = respx.post("http://test/attestation/submit").mock(return_value=httpx.Response(200, json={"status": "success"}))
    res = runner.invoke(main, ['attest', 'RTC1', '--seed', 'apple '*12, '--node', 'http://test'])
    assert res.exit_code == 0
    assert route1.called
    assert route2.called
    assert route3.called

# 2. 错误路径 (非 JSON 200, 4xx/5xx 等)
@respx.mock
def test_error_unreachable_node(runner):
    route = respx.get("http://test/health").mock(side_effect=httpx.ConnectError("Unreachable"))
    res = runner.invoke(main, ['node', '--node', 'http://test'])
    assert res.exit_code != 0
    assert res.stderr.strip() != ""
    assert not res.exception or isinstance(res.exception, SystemExit)

@pytest.mark.xfail(strict=True, reason="Bounty requires non-zero exit for non-JSON 200, but CLI currently exits 0 with raw_response")
@respx.mock
def test_error_non_json_200(runner):
    route = respx.get("http://test/epoch").mock(return_value=httpx.Response(200, text="Not JSON"))
    res = runner.invoke(main, ['epoch', '--node', 'http://test'])
    assert res.exit_code != 0
    assert res.stderr.strip() != ""
    assert not res.exception or isinstance(res.exception, SystemExit)

@respx.mock
def test_error_http_500(runner):
    route = respx.get("http://test/miners").mock(return_value=httpx.Response(500, json={"error": "Server Error"}))
    res = runner.invoke(main, ['miners', 'list', '--node', 'http://test'])
    assert res.exit_code != 0
    assert res.stderr.strip() != ""
    assert not res.exception or isinstance(res.exception, SystemExit)

def test_error_missing_options(runner):
    res = runner.invoke(main, ['wallet', 'send'])
    assert res.exit_code != 0
    assert res.stderr.strip() != ""

def test_error_bad_amount_abc(runner, mock_wallet):
    res = runner.invoke(main, ['wallet', 'send', 'RTC1', 'RTC2', 'abc', '--seed', 'apple '*12])
    assert res.exit_code != 0
    assert res.stderr.strip() != ""
    assert not res.exception or isinstance(res.exception, SystemExit)

@pytest.mark.xfail(strict=True, reason="Bounty requires non-zero exit for bad amounts, but CLI currently accepts negative/zero")
@respx.mock
def test_error_bad_amount_negative_zero(runner, mock_wallet):
    respx.get("http://test/network/info").mock(return_value=httpx.Response(200, json={"chain_id": "testnet"}))
    respx.post("http://test/wallet/transfer/signed").mock(return_value=httpx.Response(200, json={"status": "success", "tx_hash": "0x123"}))
    for amt in ['-10', '0']:
        res = runner.invoke(main, ['wallet', 'send', 'RTC1', 'RTC2', amt, '--node', 'http://test', '--seed', 'apple '*12])
        assert res.exit_code != 0
        assert res.stderr.strip() != ""
        assert not res.exception or isinstance(res.exception, SystemExit)

# 3. 悬赏要求的 5 个 Regression Tests (严格 XFail)
@pytest.mark.xfail(strict=True, reason="Rustchain#8564: Fractional amounts rejected by click type=int")
@respx.mock
def test_regression_8564_fractional_amount(runner, mock_wallet):
    respx.get("http://test/network/info").mock(return_value=httpx.Response(200, json={"chain_id": "testnet"}))
    route = respx.post("http://test/wallet/transfer/signed").mock(return_value=httpx.Response(200, json={"status": "success", "tx_hash": "0x123"}))
    res = runner.invoke(main, ['wallet', 'send', 'RTC1', 'RTC2', '0.1', '--node', 'http://test', '--seed', 'apple '*12])
    assert res.exit_code == 0
    assert route.called

@pytest.mark.xfail(strict=True, reason="Rustchain#8565: README commands parser rejects 'node status'")
@respx.mock
def test_regression_8565_readme_commands(runner):
    route = respx.get("http://test/health").mock(return_value=httpx.Response(200, json={"status": "ok"}))
    res = runner.invoke(main, ['node', 'status', '--node', 'http://test'])
    assert res.exit_code == 0
    assert route.called

@pytest.mark.xfail(strict=True, reason="Rustchain#8566: attest --json returns early without attesting")
@respx.mock
def test_regression_8566_attest_json(runner, mock_wallet):
    route1 = respx.get("http://test/attestation/status?miner_public_key=0xpub").mock(return_value=httpx.Response(200, json={"status": "pending"}))
    route2 = respx.post("http://test/attestation/challenge").mock(return_value=httpx.Response(200, json={"challenge": "abc"}))
    route3 = respx.post("http://test/attestation/submit").mock(return_value=httpx.Response(200, json={"status": "success"}))
    res = runner.invoke(main, ['attest', 'RTC1', '--seed', 'apple '*12, '--node', 'http://test', '--json'])
    assert res.exit_code == 0
    assert route3.called

@pytest.mark.xfail(strict=True, reason="Rustchain#8580: balance prints 0 RTC for nested data responses")
@respx.mock
def test_regression_8580_balance_zero(runner):
    route = respx.get("http://test/wallet/balance?address=RTC123").mock(return_value=httpx.Response(200, json={"data": {"balance": 100}}))
    res = runner.invoke(main, ['wallet', 'balance', 'RTC123', '--node', 'http://test'])
    assert res.exit_code == 0
    assert not re.search(r"^Balance:\s+0\s+RTC", res.stdout, re.MULTILINE)
    assert re.search(r"^Balance:\s+100\s+RTC", res.stdout, re.MULTILINE) is not None

@pytest.mark.xfail(strict=True, reason="Rustchain#8618: float money serialization precision")
@respx.mock
def test_regression_8618_float_money(runner):
    from rustchain_sdk.wallet import RustChainWallet
    from rustchain_sdk.cli import _wallet_send
    import asyncio
    
    # 绕过 Click CLI 的 type=int 拦截 (#8564)，使用真实 Wallet 验证底层序列化精度
    wallet = RustChainWallet.create()
    respx.get("http://test/network/info").mock(return_value=httpx.Response(200, json={"chain_id": "testnet"}))
    route = respx.post("http://test/wallet/transfer/signed").mock(return_value=httpx.Response(200, json={"status": "success", "tx_hash": "0x123"}))
    
    asyncio.run(_wallet_send(
        from_address=wallet.address,
        to_address="RTC2",
        amount=0.1,
        fee=0,
        seed_phrase=wallet.seed_phrase,
        node="http://test",
        as_json=False
    ))
    
    assert route.called
    request = route.calls.last.request
    body = json.loads(request.content)
    # 期望金额被精确序列化为字符串 '0.1'，但实际可能会变成 0.10000000000000001 浮点数
    assert isinstance(body.get('amount_rtc'), str) and body.get('amount_rtc') == '0.1', 'Amount must be serialized as exact string/decimal, not float'
