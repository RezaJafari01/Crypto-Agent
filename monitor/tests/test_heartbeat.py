"""The heartbeat: sent when configured, skipped when not, and never fatal.

No network: requests.get is replaced here, and the exit-code test runs the real
`monitor once` with only its fetches and its notifier stubbed.
"""

from __future__ import annotations

import pytest
import requests

from monitor import cli, heartbeat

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
