"""The heartbeat: sent when configured, skipped when not, and never fatal.

A run that could not read its data pings the check's /fail URL, so the check
says which of the two happened instead of only that the scheduler is alive.

No network: requests.get is replaced here, and the exit-code test runs the real
`monitor once` with only its fetches and its notifier stubbed.
"""

from __future__ import annotations

import dataclasses

import pytest
import requests

from monitor import cli, heartbeat
from monitor.fetch.prices import Quote

PING_URL = "https://hc-ping.com/00000000-0000-0000-0000-000000000000"


class Reply:
    def __init__(self, status_code: int = 200) -> None:
        self.status_code = status_code

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 300


@pytest.fixture(autouse=True)
def no_ambient_url(monkeypatch):
    """A developer's own monitor/.env must not decide what these tests do."""
    monkeypatch.delenv(heartbeat.ENV_VAR, raising=False)


def test_unset_url_skips_without_asking_anyone(monkeypatch):
    def never(*args, **kwargs):
        raise AssertionError("an unset heartbeat must not make a request")

    monkeypatch.setattr(heartbeat.requests, "get", never)

    assert heartbeat.heartbeat_url() == ""
    assert heartbeat.ping() == ""


def test_configured_url_is_pinged_once(monkeypatch):
    calls: list[tuple[str, float]] = []

    def get(url, timeout=None, **kwargs):
        calls.append((url, timeout))
        return Reply(200)

    monkeypatch.setenv(heartbeat.ENV_VAR, PING_URL)
    monkeypatch.setattr(heartbeat.requests, "get", get)

    assert heartbeat.ping() == ""
    assert calls == [(PING_URL, heartbeat.TIMEOUT_SECONDS)]


def test_network_failure_comes_back_as_a_reason(monkeypatch):
    def down(url, **kwargs):
        raise requests.ConnectionError("Name or service not known")

    monkeypatch.setenv(heartbeat.ENV_VAR, PING_URL)
    monkeypatch.setattr(heartbeat.requests, "get", down)

    reason = heartbeat.ping()

    assert "Name or service not known" in reason
    assert "ConnectionError" in reason


def test_refused_ping_is_reported_not_raised(monkeypatch):
    monkeypatch.setenv(heartbeat.ENV_VAR, PING_URL)
    monkeypatch.setattr(heartbeat.requests, "get", lambda url, **kwargs: Reply(503))

    assert heartbeat.ping() == "HTTP 503"


# ------------------------------------------------------------ the contract
def test_a_failing_ping_leaves_the_runs_exit_code_alone(monkeypatch, capsys, cfg):
    """A heartbeat outage must not turn a good run into a failed one."""

    def down(url, **kwargs):
        raise requests.ConnectionError("hc-ping.com is down")

    monkeypatch.setenv(heartbeat.ENV_VAR, PING_URL)
    monkeypatch.setattr(heartbeat.requests, "get", down)
    monkeypatch.setattr(cli, "fetch_prices", lambda _cfg: ([], []))
    monkeypatch.setattr(cli, "fetch_balances", lambda _cfg: {})
    monkeypatch.setattr(cli, "fetch_positions", lambda _cfg: ([], []))

    assert cli.cmd_once(cfg) == 0

    out = capsys.readouterr().out
    assert "heartbeat   not sent (ConnectionError: hc-ping.com is down)" in out
    # The rest of the run still reported itself normally.
    assert "alerts      none this run" in out


def test_a_successful_run_pings_after_its_work(monkeypatch, capsys, cfg):
    pings: list[str] = []

    monkeypatch.setenv(heartbeat.ENV_VAR, PING_URL)
    monkeypatch.setattr(
        heartbeat.requests, "get",
        lambda url, **kwargs: (pings.append(url), Reply(200))[1],
    )
    monkeypatch.setattr(cli, "fetch_prices", lambda _cfg: ([], []))
    monkeypatch.setattr(cli, "fetch_balances", lambda _cfg: {})
    monkeypatch.setattr(cli, "fetch_positions", lambda _cfg: ([], []))

    assert cli.cmd_once(cfg) == 0
    assert pings == [PING_URL]
    assert "heartbeat   not sent" not in capsys.readouterr().out


# ------------------------------------------- a run that could not read its data
def _recording_pings(monkeypatch) -> list[str]:
    """Configure a heartbeat whose requests land in a list the test can read."""
    seen: list[str] = []
    monkeypatch.setenv(heartbeat.ENV_VAR, PING_URL)
    monkeypatch.setattr(
        heartbeat.requests, "get",
        lambda url, **kwargs: (seen.append(url), Reply(200))[1],
    )
    return seen


def _raising(exc: Exception):
    def boom(*args, **kwargs):
        raise exc

    return boom


def _quiet_fetches(monkeypatch):
    """The reads a test is not exercising: both succeed, and there is no lp venue."""
    monkeypatch.setattr(cli, "fetch_prices", lambda _cfg: ([], []))
    monkeypatch.setattr(cli, "fetch_balances", lambda _cfg: {})
    monkeypatch.setattr(cli, "fetch_positions", lambda _cfg: ([], []))


def test_a_dead_price_feed_pings_the_failure_url(monkeypatch, capsys, cfg):
    pings = _recording_pings(monkeypatch)
    _quiet_fetches(monkeypatch)
    monkeypatch.setattr(cli, "fetch_prices", _raising(cli.PriceFetchError("defillama unreachable")))

    assert cli.cmd_once(cfg) == 0
    assert pings == [PING_URL + "/fail"]
    assert "heartbeat   sent /fail (prices unavailable this run)" in capsys.readouterr().out


def test_a_missing_quote_counts_as_an_unread_price(monkeypatch, capsys, cfg):
    pings = _recording_pings(monkeypatch)
    _quiet_fetches(monkeypatch)
    monkeypatch.setattr(cli, "fetch_prices", lambda _cfg: ([], ["ASTER"]))

    assert cli.cmd_once(cfg) == 0
    assert pings == [PING_URL + "/fail"]
    out = capsys.readouterr().out
    assert "no price returned for: ASTER" in out
    assert "heartbeat   sent /fail (prices unavailable this run)" in out


def test_an_unreadable_wallet_pings_the_failure_url(monkeypatch, capsys, cfg):
    pings = _recording_pings(monkeypatch)
    _quiet_fetches(monkeypatch)
    monkeypatch.setattr(cli, "fetch_balances", _raising(cli.BalanceFetchError("bsc rpc timeout")))

    assert cli.cmd_once(cfg) == 0
    assert pings == [PING_URL + "/fail"]
    assert "heartbeat   sent /fail (balances unavailable this run)" in capsys.readouterr().out


def test_an_unreadable_lp_pings_the_failure_url(monkeypatch, capsys, cfg):
    pings = _recording_pings(monkeypatch)
    _quiet_fetches(monkeypatch)
    monkeypatch.setattr(cli, "fetch_positions", _raising(cli.LPFetchError("pancake api down")))

    assert cli.cmd_once(cfg) == 0
    assert pings == [PING_URL + "/fail"]
    assert "heartbeat   sent /fail (lp unavailable this run)" in capsys.readouterr().out


def test_unread_pool_figures_alone_are_enough_to_report_failure(
    monkeypatch, capsys, cfg, position
):
    """The positions read and were valued; the pool figures did not arrive."""
    pings = _recording_pings(monkeypatch)
    _quiet_fetches(monkeypatch)
    with_venue = dataclasses.replace(cfg, venues=[{"kind": "lp"}])
    quotes = [
        Quote("CAKE", 2.0, "2026-11-30T00:00:00Z"),
        Quote("USDT", 1.0, "2026-11-30T00:00:00Z"),
    ]
    monkeypatch.setattr(cli, "fetch_prices", lambda _cfg: (quotes, []))
    monkeypatch.setattr(cli, "fetch_positions", lambda _cfg: ([position()], []))
    monkeypatch.setattr(
        cli, "fetch_pool_stats", _raising(cli.PoolStatsError("pool api down"))
    )

    assert cli.cmd_once(with_venue) == 0
    assert pings == [PING_URL + "/fail"]
    out = capsys.readouterr().out
    # Only the pool figures are missing, so only they are named.
    assert "heartbeat   sent /fail (pool stats unavailable this run)" in out


def test_no_url_means_no_failure_ping_even_when_a_read_failed(monkeypatch, capsys, cfg):
    def never(*args, **kwargs):
        raise AssertionError("an unset heartbeat must not make a request")

    monkeypatch.setattr(heartbeat.requests, "get", never)
    _quiet_fetches(monkeypatch)
    monkeypatch.setattr(cli, "fetch_prices", _raising(cli.PriceFetchError("down")))

    assert cli.cmd_once(cfg) == 0
    assert "heartbeat" not in capsys.readouterr().out


def test_a_failure_url_is_used_and_never_doubled(monkeypatch):
    seen = _recording_pings(monkeypatch)

    assert heartbeat.ping(failed=True) == ""
    monkeypatch.setenv(heartbeat.ENV_VAR, PING_URL + "/")
    assert heartbeat.ping(failed=True) == ""
    assert seen == [PING_URL + "/fail", PING_URL + "/fail"]


def test_a_failed_failure_ping_still_leaves_the_run_at_zero(monkeypatch, capsys, cfg):
    """The route to /fail being unreachable must not fail the run that used it."""
    monkeypatch.setenv(heartbeat.ENV_VAR, PING_URL)
    monkeypatch.setattr(heartbeat.requests, "get", _raising(requests.ConnectionError("hc down")))
    _quiet_fetches(monkeypatch)
    monkeypatch.setattr(cli, "fetch_prices", _raising(cli.PriceFetchError("defillama unreachable")))

    assert cli.cmd_once(cfg) == 0
    out = capsys.readouterr().out
    assert "heartbeat   not sent (ConnectionError: hc down)" in out
    assert "prices      unavailable as of" in out
