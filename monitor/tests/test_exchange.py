"""The exchange gate: no balance is read unless the key proves it is read-only."""

from __future__ import annotations

import base64
import hashlib
import hmac
from datetime import datetime, timezone

import pytest
import requests

from monitor.config import ExchangeSettings
from monitor.exchange import (
    ExchangeError,
    KeyNotConfigured,
    KrakenAdapter,
    OkxAdapter,
    RequestsTransport,
    UnsafeKey,
    adapter_for,
)

BASE = "https://openapi.okx.com"
CONFIG_URL = f"{BASE}/api/v5/account/config"
BALANCE_URL = f"{BASE}/api/v5/account/balance"
ENV = {
    "OKX_API_KEY": "test-key",
    "OKX_API_SECRET": "test-secret",
    "OKX_API_PASSPHRASE": "test-passphrase",
}
FIXED = datetime(2026, 12, 5, 11, 0, 0, 123000, tzinfo=timezone.utc)


class FakeTransport:
    def __init__(self, responses: dict):
        self.responses = responses
        self.calls: list[tuple[str, str, dict, float]] = []

    def request(self, method: str, url: str, headers: dict, timeout: float, body=None):
        self.calls.append((method, url, dict(headers), body))
        value = self.responses[url]
        if isinstance(value, tuple):
            return value
        return 200, value


def config_payload(perm="read_only", ip="", acct_lv="1"):
    return {"code": "0", "msg": "", "data": [{"perm": perm, "ip": ip, "acctLv": acct_lv}]}


def balance_payload(*rows):
    return {"code": "0", "msg": "", "data": [{"details": list(rows)}]}


def make(
    perm="read_only", *, balance=None, env=None, ip="", acct_lv="1", transport=None
):
    if transport is None:
        responses = {CONFIG_URL: config_payload(perm, ip, acct_lv)}
        if balance is not None:
            responses[BALANCE_URL] = balance
        transport = FakeTransport(responses)
    settings = ExchangeSettings(enabled=True, base_url=BASE)
    adapter = OkxAdapter(
        settings,
        transport=transport,
        env=ENV if env is None else env,
        now=lambda: FIXED,
    )
    return adapter, transport


# ------------------------------------------------------------- scope report
def test_a_read_only_key_passes_and_reports_its_restrictions():
    adapter, _ = make(ip="203.0.113.7")
    report = adapter.scopes()

    assert report.ok and report.read and report.unsafe == ()
    assert report.ip_restricted is True
    assert report.account_mode == "1"
    assert report.perm_text == "read_only"


def test_trade_and_withdraw_are_named_individually():
    adapter, _ = make("read_only,trade,withdraw")
    report = adapter.scopes()

    assert not report.ok
    assert report.problems() == ["trade", "withdraw"]
    with pytest.raises(UnsafeKey, match="trade, withdraw"):
        adapter.require_read_only()


def test_missing_read_scope_fails_even_with_nothing_else_enabled():
    adapter, _ = make("trade")
    assert adapter.scopes().problems() == ["reading", "trade"]


def test_an_unknown_scope_is_treated_as_unsafe():
    adapter, _ = make("read_only,transfer")
    report = adapter.scopes()
    assert report.unsafe == ("transfer",)
    assert not report.ok


def test_a_missing_perm_field_is_an_error_not_a_pass():
    transport = FakeTransport({CONFIG_URL: {"code": "0", "data": [{"ip": "", "acctLv": "1"}]}})
    adapter = OkxAdapter(
        ExchangeSettings(enabled=True, base_url=BASE),
        transport=transport,
        env=ENV,
        now=lambda: FIXED,
    )
    with pytest.raises(ExchangeError, match="did not report the key's permission scopes"):
        adapter.scopes()


def test_an_exchange_error_code_is_reported_with_its_code():
    transport = FakeTransport(
        {CONFIG_URL: {"code": "50111", "msg": "Invalid OK-ACCESS-KEY", "data": []}}
    )
    adapter = OkxAdapter(
        ExchangeSettings(enabled=True, base_url=BASE),
        transport=transport,
        env=ENV,
        now=lambda: FIXED,
    )
    with pytest.raises(ExchangeError, match="50111"):
        adapter.scopes()


# --------------------------------------------------------------- fail closed
def test_balance_is_refused_before_the_balance_endpoint_is_called():
    adapter, transport = make("read_only,trade")
    with pytest.raises(UnsafeKey):
        adapter.spot_balances()
    assert [url for _, url, _, _ in transport.calls] == [CONFIG_URL]


def test_missing_credentials_are_named_and_no_request_is_made():
    adapter, transport = make(env={})
    with pytest.raises(KeyNotConfigured, match="OKX_API_KEY"):
        adapter.scopes()
    assert transport.calls == []


def test_a_disabled_exchange_refuses_before_touching_credentials(cfg):
    assert cfg.exchange.enabled is False
    with pytest.raises(KeyNotConfigured, match="disabled"):
        adapter_for(cfg)


def test_an_unimplemented_exchange_is_refused(cfg):
    cfg.exchange.enabled = True
    cfg.exchange.name = "binance"
    with pytest.raises(KeyNotConfigured, match="no adapter"):
        adapter_for(cfg)


# ---------------------------------------------------------------- balances
def test_balances_come_from_cash_balance_and_skip_empty_rows():
    adapter, transport = make(
        balance=balance_payload(
            {"ccy": "BTC", "cashBal": "0.5", "availBal": "0.5", "frozenBal": "0"},
            {"ccy": "USDT", "cashBal": "0"},
            {"ccy": "ETH", "cashBal": "2.25"},
        )
    )
    assert adapter.spot_balances() == {"BTC": 0.5, "ETH": 2.25}
    # Both calls were reads, and the balance call came only after the gate.
    assert [url for _, url, _, _ in transport.calls] == [CONFIG_URL, BALANCE_URL]


def test_a_negative_cash_balance_is_refused_not_summed():
    adapter, _ = make(balance=balance_payload({"ccy": "USDT", "cashBal": "-10"}))
    with pytest.raises(ExchangeError, match="negative"):
        adapter.spot_balances()


def test_an_asset_without_cash_balance_is_refused_not_zeroed():
    adapter, _ = make(balance=balance_payload({"ccy": "BTC"}))
    with pytest.raises(ExchangeError, match="no cashBal"):
        adapter.spot_balances()


# ------------------------------------------------------------------ signing
def test_the_timestamp_and_signature_match_the_documented_scheme():
    adapter, transport = make()
    adapter.scopes()

    method, url, headers, _ = transport.calls[0]
    expected_ts = "2026-12-05T11:00:00.123Z"
    expected_sign = base64.b64encode(
        hmac.new(
            b"test-secret",
            f"{expected_ts}GET/api/v5/account/config".encode(),
            hashlib.sha256,
        ).digest()
    ).decode()
    assert method == "GET"
    assert headers["OK-ACCESS-TIMESTAMP"] == expected_ts
    assert headers["OK-ACCESS-SIGN"] == expected_sign
    assert headers["OK-ACCESS-KEY"] == "test-key"
    assert headers["OK-ACCESS-PASSPHRASE"] == "test-passphrase"


def test_a_scope_report_is_cache_within_one_adapter():
    adapter, transport = make()
    adapter.scopes()
    adapter.scopes()
    assert len(transport.calls) == 1


# ================================================================== Kraken
KRAKEN_BASE = "https://api.kraken.com"
KEY_INFO_URL = f"{KRAKEN_BASE}/0/private/GetApiKeyInfo"
KRAKEN_BALANCE_URL = f"{KRAKEN_BASE}/0/private/Balance"
KRAKEN_ENV = {
    "KRAKEN_API_KEY": "kraken-key",
    "KRAKEN_API_SECRET": base64.b64encode(b"kraken-secret").decode(),
}


def kraken(perms=(), *, balance=None, env=None, ip_allowlist=None, transport=None):
    if transport is None:
        responses = {
            KEY_INFO_URL: {
                "error": [],
                "result": {
                    "permissions": list(perms),
                    "ip_allowlist": ip_allowlist or [],
                    "signing_alg": "v_1",
                },
            }
        }
        if balance is not None:
            responses[KRAKEN_BALANCE_URL] = {"error": [], "result": balance}
        transport = FakeTransport(responses)
    adapter = KrakenAdapter(
        ExchangeSettings(enabled=True, name="kraken", base_url=KRAKEN_BASE),
        transport=transport,
        env=KRAKEN_ENV if env is None else env,
        now=lambda: FIXED,
    )
    return adapter, transport


def test_kraken_query_permissions_are_enough_and_reported():
    adapter, _ = kraken(
        ["query-funds", "query-closed-trades"], ip_allowlist=["203.0.113.9"]
    )
    report = adapter.scopes()

    assert report.ok and report.read
    assert report.unsafe == ()
    assert report.ip_restricted is True
    assert report.perm_text == "query-closed-trades,query-funds"


def test_kraken_withdraw_permission_is_named():
    adapter, _ = kraken(["query-funds", "withdraw-funds"])
    assert adapter.scopes().problems() == ["withdraw"]
    with pytest.raises(UnsafeKey, match="withdraw"):
        adapter.require_read_only()


def test_kraken_an_address_permission_alone_counts_as_withdraw():
    # Redirecting a withdrawal address is enough to steal a later withdrawal.
    adapter, _ = kraken(["query-funds", "update-withdraw-address"])
    assert adapter.scopes().problems() == ["withdraw"]


def test_kraken_trade_permissions_are_named():
    adapter, _ = kraken(["query-funds", "close-trades"])
    assert adapter.scopes().problems() == ["trade"]


def test_kraken_deposit_and_earn_are_not_read_only():
    adapter, _ = kraken(["query-funds", "add-funds", "earn-funds"])
    report = adapter.scopes()
    assert report.other == ("add-funds", "earn-funds")
    assert report.problems() == ["add-funds", "earn-funds"]


def test_kraken_an_unknown_permission_is_unsafe():
    adapter, _ = kraken(["query-funds", "some-future-scope"])
    assert adapter.scopes().problems() == ["some-future-scope"]


def test_kraken_a_missing_permission_list_is_an_error():
    transport = FakeTransport(
        {KEY_INFO_URL: {"error": [], "result": {"ip_allowlist": []}}}
    )
    adapter = KrakenAdapter(
        ExchangeSettings(enabled=True, name="kraken", base_url=KRAKEN_BASE),
        transport=transport,
        env=KRAKEN_ENV,
        now=lambda: FIXED,
    )
    with pytest.raises(ExchangeError, match="did not report the key's permissions"):
        adapter.scopes()


def test_kraken_an_api_error_is_surfaced():
    transport = FakeTransport(
        {KEY_INFO_URL: {"error": ["EAPI:Invalid key"], "result": {}}}
    )
    adapter = KrakenAdapter(
        ExchangeSettings(enabled=True, name="kraken", base_url=KRAKEN_BASE),
        transport=transport,
        env=KRAKEN_ENV,
        now=lambda: FIXED,
    )
    with pytest.raises(ExchangeError, match="EAPI:Invalid key"):
        adapter.scopes()


def test_kraken_balance_is_refused_before_the_balance_endpoint():
    adapter, transport = kraken(["query-funds", "withdraw-funds"])
    with pytest.raises(UnsafeKey):
        adapter.spot_balances()
    assert [call[1] for call in transport.calls] == [KEY_INFO_URL]


def test_kraken_balance_asks_for_display_tickers():
    adapter, transport = kraken(
        ["query-funds"], balance={"BTC": "0.5", "USD": "0.00", "ETH": "2"}
    )
    assert adapter.spot_balances() == {"BTC": 0.5, "ETH": 2.0}

    balance_call = transport.calls[-1]
    assert balance_call[1] == KRAKEN_BALANCE_URL
    assert "assetVersion=1" in balance_call[3]


def test_kraken_a_negative_balance_is_refused():
    adapter, _ = kraken(["query-funds"], balance={"USD": "-5"})
    with pytest.raises(ExchangeError, match="negative"):
        adapter.spot_balances()


def test_kraken_signature_matches_the_documented_algorithm():
    adapter, transport = kraken(["query-funds"])
    adapter.scopes()

    _, _, headers, body = transport.calls[0]
    nonce = str(int(FIXED.timestamp() * 1000))
    assert body == f"nonce={nonce}"
    digest = hashlib.sha256((nonce + body).encode()).digest()
    expected = base64.b64encode(
        hmac.new(
            b"kraken-secret", b"/0/private/GetApiKeyInfo" + digest, hashlib.sha512
        ).digest()
    ).decode()
    assert headers["API-Sign"] == expected
    assert headers["API-Key"] == "kraken-key"


def test_kraken_nonce_increases_between_calls():
    adapter, transport = kraken(["query-funds"], balance={"BTC": "1"})
    adapter.spot_balances()

    first = transport.calls[0][3].split("nonce=", 1)[1].split("&", 1)[0]
    second = transport.calls[1][3].split("nonce=", 1)[1].split("&", 1)[0]
    assert int(second) > int(first)


def test_kraken_missing_credentials_make_no_request():
    adapter, transport = kraken(["query-funds"], env={})
    with pytest.raises(KeyNotConfigured, match="KRAKEN_API_KEY"):
        adapter.scopes()
    assert transport.calls == []


def test_kraken_a_403_reads_as_a_network_or_region_block_not_a_key_problem():
    # Kraken reports its own errors at HTTP 200, so a bare 403 comes from a WAF
    # or a regional block in front of the API. Rotating the key cannot fix it.
    adapter, _ = kraken(transport=FakeTransport({KEY_INFO_URL: (403, {})}))
    with pytest.raises(ExchangeError, match="network or region"):
        adapter.scopes()


def test_kraken_a_block_page_at_200_is_not_reported_as_a_key_problem():
    # A non-JSON body arrives as {}, which is what a 200 block page leaves here.
    adapter, _ = kraken(transport=FakeTransport({KEY_INFO_URL: (200, {})}))
    with pytest.raises(ExchangeError, match="without a JSON body"):
        adapter.scopes()


def test_okx_a_block_page_at_200_is_not_reported_as_a_key_problem():
    adapter, _ = make(transport=FakeTransport({CONFIG_URL: (200, {})}))
    with pytest.raises(ExchangeError, match="without a JSON body"):
        adapter.scopes()


def test_okx_a_451_is_not_reported_as_a_key_problem():
    adapter, _ = make(transport=FakeTransport({CONFIG_URL: (451, {})}))
    with pytest.raises(ExchangeError, match="not a key-permission problem"):
        adapter.scopes()


# --------------------------------------------------------------- transport
def test_a_non_json_200_body_reaches_the_adapter_as_an_empty_payload(monkeypatch):
    # The block-page tests above hand {} to FakeTransport; this is the step they
    # stand in for. requests raises on .json() for an HTML page, and that error
    # must not escape the transport as an exception.
    page = requests.Response()
    page.status_code = 200
    page._content = b"<html><body>Access Denied</body></html>"
    calls = []

    def blocked(method, url, **kwargs):
        calls.append((method, url))
        return page

    monkeypatch.setattr(requests, "request", blocked)

    status, payload = RequestsTransport().request("GET", CONFIG_URL, {}, 5)

    assert calls == [("GET", CONFIG_URL)]
    assert (status, payload) == (200, {})


def test_kraken_a_secret_that_is_not_base64_is_named():
    adapter, transport = kraken(
        ["query-funds"],
        env={"KRAKEN_API_KEY": "k", "KRAKEN_API_SECRET": "not base64!!"},
    )
    with pytest.raises(KeyNotConfigured, match="not valid base64"):
        adapter.scopes()
    assert transport.calls == []
