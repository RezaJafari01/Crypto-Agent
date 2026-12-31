"""The heartbeat: sent when configured, skipped when not, and never fatal.

A run that could not read its data pings the check's /fail URL, so the check
says which of the two happened instead of only that the scheduler is alive.

No network: requests.get is replaced here, and the exit-code test runs the real
`monitor once` with only its fetches and its notifier stubbed.
"""

from __future__ import annotations

import dataclasses
import os
import signal

import pytest
import requests

from monitor import cli, heartbeat
import monitor.notify as notify_mod
from monitor.fetch.gas import GasRead
from monitor.fetch.prices import Quote
from monitor.rules import RULE_DEPEG, Event
from monitor.store import Store, utc_now

PING_URL = "https://hc-ping.com/00000000-0000-0000-0000-000000000000"


class Reply:
    def __init__(self, status_code: int = 200) -> None:
        self.status_code = status_code

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 300


@pytest.fixture(autouse=True)
def no_ambient_url(monkeypatch):
    """A developer's own monitor/.env or CI's GITHUB_ACTIONS must not decide
    what these tests do. A test that wants the Actions gap sets the variable."""
    monkeypatch.delenv(heartbeat.ENV_VAR, raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)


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
    _quiet_gas(monkeypatch)

    assert cli.cmd_once(cfg) == 0
    assert pings == [PING_URL]
    assert "heartbeat   not sent" not in capsys.readouterr().out


def test_a_poll_records_a_finished_run_row_for_the_report(monkeypatch, cfg):
    from monitor.store import Store

    monkeypatch.setattr(cli, "fetch_prices", lambda _cfg: ([], []))
    monkeypatch.setattr(cli, "fetch_balances", lambda _cfg: {})
    monkeypatch.setattr(cli, "fetch_positions", lambda _cfg: ([], []))
    _quiet_gas(monkeypatch)

    assert cli.cmd_once(cfg) == 0

    with Store(cfg.db_path) as store:
        rows = store.conn.execute("SELECT * FROM runs").fetchall()
    assert len(rows) == 1
    assert rows[0]["started_at"]
    assert rows[0]["finished_at"] is not None
    assert rows[0]["ok"] == 1
    assert rows[0]["failed_sources"] == ""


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


def _quiet_gas(monkeypatch):
    """The gas line is not what these tests exercise: it answers, and says nothing."""
    monkeypatch.setattr(
        cli,
        "gas_read",
        lambda *args, **kwargs: GasRead(
            "bsc", 0.05, 150_000, 100.0, 600.0, "2026-12-03T00:00:00Z"
        ),
    )


def _quiet_fetches(monkeypatch):
    """The reads a test is not exercising: both succeed, and there is no lp venue."""
    monkeypatch.setattr(cli, "fetch_prices", lambda _cfg: ([], []))
    _quiet_gas(monkeypatch)
    monkeypatch.setattr(cli, "fetch_balances", lambda _cfg: {})
    monkeypatch.setattr(cli, "fetch_positions", lambda _cfg: ([], []))


def test_a_dead_price_feed_pings_the_failure_url(monkeypatch, capsys, cfg):
    pings = _recording_pings(monkeypatch)
    _quiet_fetches(monkeypatch)
    monkeypatch.setattr(cli, "fetch_prices", _raising(cli.PriceFetchError("defillama unreachable")))

    assert cli.cmd_once(cfg) == 0
    assert pings == [PING_URL + "/fail"]
    assert "heartbeat   sent /fail (incomplete: prices)" in capsys.readouterr().out


def test_a_missing_quote_counts_as_an_unread_price(monkeypatch, capsys, cfg):
    pings = _recording_pings(monkeypatch)
    _quiet_fetches(monkeypatch)
    monkeypatch.setattr(cli, "fetch_prices", lambda _cfg: ([], ["ASTER"]))

    assert cli.cmd_once(cfg) == 0
    assert pings == [PING_URL + "/fail"]
    out = capsys.readouterr().out
    assert "no price returned for: ASTER" in out
    assert "heartbeat   sent /fail (incomplete: prices)" in out


def test_an_unreadable_wallet_pings_the_failure_url(monkeypatch, capsys, cfg):
    pings = _recording_pings(monkeypatch)
    _quiet_fetches(monkeypatch)
    monkeypatch.setattr(cli, "fetch_balances", _raising(cli.BalanceFetchError("bsc rpc timeout")))

    assert cli.cmd_once(cfg) == 0
    assert pings == [PING_URL + "/fail"]
    assert "heartbeat   sent /fail (incomplete: balances)" in capsys.readouterr().out


def test_an_unreadable_lp_pings_the_failure_url(monkeypatch, capsys, cfg):
    pings = _recording_pings(monkeypatch)
    _quiet_fetches(monkeypatch)
    monkeypatch.setattr(cli, "fetch_positions", _raising(cli.LPFetchError("pancake api down")))

    assert cli.cmd_once(cfg) == 0
    assert pings == [PING_URL + "/fail"]
    assert "heartbeat   sent /fail (incomplete: lp)" in capsys.readouterr().out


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
    assert "heartbeat   sent /fail (incomplete: pool stats)" in out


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


# ------------------------------------------- a run whose every send was refused
def _one_critical_event():
    return Event(
        rule=RULE_DEPEG,
        severity="critical",
        fingerprint="depeg:USDT:2026-12-10",
        message="USDT slipped below its peg",
    )


def _sending_state(monkeypatch, cfg):
    """Telegram configured, and one event for this run to send.

    The reads are stubbed quiet: this test is about the sends alone, and neither
    the gas read nor the log scan must add a gap of its own.
    """
    _quiet_fetches(monkeypatch)
    monkeypatch.setattr(cli, "fetch_gas_price", lambda _cfg: 5.0)
    monkeypatch.setattr(cli, "latest_block", lambda _settings: 1_000_000)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setattr(
        cli, "evaluate", lambda *args, **kwargs: ([_one_critical_event()], [])
    )


def test_a_run_whose_every_send_failed_pings_fail_and_exits_nonzero(
    monkeypatch, capsys, cfg
):
    """A revoked token must not look like a quiet day until the digest."""
    pings = _recording_pings(monkeypatch)
    _sending_state(monkeypatch, cfg)
    monkeypatch.setattr(
        notify_mod.requests, "post", _raising(requests.ConnectionError("api down"))
    )

    assert cli.cmd_once(cfg) == 1
    out = capsys.readouterr().out
    assert "ALL 1 telegram send(s) failed this run" in out
    assert "heartbeat   sent /fail (every telegram send failed)" in out
    assert pings == [PING_URL + "/fail"]


def test_a_delivered_send_leaves_the_run_green(monkeypatch, capsys, cfg):
    pings = _recording_pings(monkeypatch)
    _sending_state(monkeypatch, cfg)
    monkeypatch.setattr(cli.Notifier, "send_text", lambda self, text: None)

    assert cli.cmd_once(cfg) == 0
    assert pings == [PING_URL]
    assert "every telegram send failed" not in capsys.readouterr().out


def test_an_unconfigured_notifier_is_not_a_failed_send(monkeypatch, capsys, cfg):
    """No token means "unsent", which is a setting, not a refused delivery."""
    pings = _recording_pings(monkeypatch)
    _sending_state(monkeypatch, cfg)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)

    assert cli.cmd_once(cfg) == 0
    assert pings == [PING_URL]
    assert "every telegram send failed" not in capsys.readouterr().out


# ------------------------------------------- a run the guard kills at five minutes
def test_the_real_signal_reaches_the_handler(monkeypatch):
    """Not just the function: SIGTERM delivered to this process lands on it."""
    seen = _recording_pings(monkeypatch)
    previous = signal.getsignal(signal.SIGTERM)
    try:
        heartbeat.fail_on_terminate()
        # Checked before the kill: with no handler installed this test would
        # take the interpreter down instead of failing.
        assert signal.getsignal(signal.SIGTERM) not in (signal.SIG_DFL, signal.SIG_IGN)
        with pytest.raises(SystemExit) as exit:
            os.kill(os.getpid(), signal.SIGTERM)
    finally:
        signal.signal(signal.SIGTERM, previous)

    assert exit.value.code == 143
    assert seen == [PING_URL + "/fail"]


def test_a_signal_mid_run_escapes_the_runs_own_error_handling(monkeypatch, cfg):
    """The run catches every fetch error; it must not catch its own death."""
    seen = _recording_pings(monkeypatch)

    def killed(_cfg):
        os.kill(os.getpid(), signal.SIGTERM)

    previous = signal.getsignal(signal.SIGTERM)
    try:
        heartbeat.fail_on_terminate()
        assert signal.getsignal(signal.SIGTERM) not in (signal.SIG_DFL, signal.SIG_IGN)
        monkeypatch.setattr(cli, "fetch_prices", killed)   # the kill lands mid-poll
        with pytest.raises(SystemExit) as exit:
            cli.cmd_once(cfg)
    finally:
        signal.signal(signal.SIGTERM, previous)

    assert exit.value.code == 143
    assert seen == [PING_URL + "/fail"]


def test_the_handler_is_installed_for_the_scheduled_commands_only(monkeypatch, cfg):
    """A killed `status` says nothing about the poll, so it must not report /fail."""
    installed: list[tuple[int, object]] = []
    monkeypatch.setattr(heartbeat.signal, "signal", lambda sig, fn: installed.append((sig, fn)))
    monkeypatch.setattr(cli, "cmd_once", lambda _cfg: 0)
    monkeypatch.setattr(cli, "cmd_digest", lambda _cfg: 0)

    for command in ("once", "digest"):
        installed.clear()
        cli.main(["--config", str(cfg.path), command])
        assert len(installed) == 1 and installed[0][0] == signal.SIGTERM
        assert callable(installed[0][1])

    installed.clear()
    cli.main(["--config", str(cfg.path), "status"])
    assert installed == []


def test_a_terminated_run_without_a_url_exits_without_a_request(monkeypatch):
    def never(*args, **kwargs):
        raise AssertionError("an unset heartbeat must not make a request")

    monkeypatch.setattr(heartbeat.requests, "get", never)

    with pytest.raises(SystemExit) as exit:
        heartbeat._on_terminate(signal.SIGTERM, None)

    assert exit.value.code == 143


def test_the_digest_has_its_own_heartbeat_separate_from_the_poll(
    monkeypatch, capsys, cfg
):
    """A digest ping must not keep the poll's check green, or the reverse."""
    poll_url = PING_URL + "/poll"
    digest_url = PING_URL + "/digest"
    seen: list[str] = []
    monkeypatch.setenv(heartbeat.ENV_VAR, poll_url)
    monkeypatch.setenv(heartbeat.DIGEST_ENV_VAR, digest_url)
    monkeypatch.setattr(
        heartbeat.requests, "get",
        lambda url, **kwargs: (seen.append(url), Reply(200))[1],
    )
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setattr(cli.Notifier, "send_text", lambda self, text: None)
    monkeypatch.setattr(cli, "_weekly_day", lambda *a, **k: False)
    with Store(cfg.db_path) as store:
        store.record_snapshot("portfolio", "total_value_usd", 100.0, "USD", utc_now())

    assert cli.cmd_digest(cfg) == 0
    assert seen == [digest_url]
    assert "heartbeat   sent (digest)" in capsys.readouterr().out


def test_the_digest_refuses_an_empty_state_and_pings_fail(monkeypatch, capsys, cfg):
    """A missed cache restore in the digest job is reported, not sent as a blank day."""
    digest_url = PING_URL + "/digest"
    seen: list[str] = []
    monkeypatch.setenv(heartbeat.DIGEST_ENV_VAR, digest_url)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(
        heartbeat.requests, "get",
        lambda url, **kwargs: (seen.append(url), Reply(200))[1],
    )

    assert cli.cmd_digest(cfg) == 1

    assert seen == [digest_url + "/fail"]
    assert "state cache restore missed" in capsys.readouterr().out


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
