"""Telegram transport: the optional proxy reaches these calls and nothing else.

No network and no real Telegram: requests.post is replaced here, so these tests
see the exact arguments a real send would make.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
import requests

import monitor.notify as notify_mod
from monitor import cli
from monitor.notify import Notifier, NotifyError
from monitor.rules import RULE_DEPEG, Event
from monitor.store import iso, parse_iso, utc_now

PROXY = "http://127.0.0.1:2080"
SOCKS = "socks5://127.0.0.1:1080"


class FakeResponse:
    status_code = 200

    def json(self):
        return {"ok": True, "result": {"message_id": 1}}


def capture(monkeypatch) -> list[dict]:
    calls: list[dict] = []

    def fake_post(url, **kwargs):
        calls.append({"url": url, **kwargs})
        return FakeResponse()

    monkeypatch.setattr(notify_mod.requests, "post", fake_post)
    return calls


def socks_setup(monkeypatch, pysocks: bool) -> None:
    """Telegram configured with a socks proxy, with PySocks present or not."""
    monkeypatch.setattr(notify_mod, "_socks_support", lambda: pysocks)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setenv("TELEGRAM_PROXY", SOCKS)


@pytest.mark.parametrize("value", [None, "   "])
def test_unset_or_blank_proxy_passes_none(cfg, store, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("TELEGRAM_PROXY", raising=False)
    else:
        monkeypatch.setenv("TELEGRAM_PROXY", value)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    calls = capture(monkeypatch)

    Notifier(cfg, store).send_text("hello")

    assert calls[0]["url"] == "https://api.telegram.org/bot123:abc/sendMessage"
    assert calls[0]["proxies"] is None


def test_proxy_is_passed_for_both_schemes(cfg, store, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setenv("TELEGRAM_PROXY", PROXY)
    calls = capture(monkeypatch)

    Notifier(cfg, store).send_text("hello")

    assert calls[0]["proxies"] == {"http": PROXY, "https": PROXY}


def test_get_me_goes_through_the_same_proxy(cfg, store, monkeypatch):
    # check-keys' telegram line rests on this: getMe must carry the proxy too.
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_PROXY", PROXY)
    calls = capture(monkeypatch)

    Notifier(cfg, store).get_me()

    assert calls[0]["url"].endswith("/getMe")
    assert calls[0]["proxies"] == {"http": PROXY, "https": PROXY}


def test_dead_proxy_error_does_not_leak_the_token(cfg, store, monkeypatch):
    token = "123456:secret"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", token)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setenv("TELEGRAM_PROXY", PROXY)

    def dead_proxy(url, **kwargs):
        # The shape requests produced against a closed port here: the url holds the
        # token, and the reason sits at the end of a long retry line.
        raise requests.exceptions.ProxyError(
            "HTTPSConnectionPool(host='api.telegram.org', port=443): Max retries "
            f"exceeded with url: /bot{token}/sendMessage (Caused by "
            "ProxyError('Unable to connect to proxy', "
            'NewConnectionError("HTTPSConnection(host=\'127.0.0.1\', port=1): Failed '
            'to establish a new connection: [Errno 111] Connection refused")))'
        )

    monkeypatch.setattr(notify_mod.requests, "post", dead_proxy)

    with pytest.raises(NotifyError) as raised:
        Notifier(cfg, store).send_text("hello")

    message = str(raised.value)
    assert message == "telegram sendMessage failed: proxy not reachable"
    assert token not in message


def test_a_dead_proxy_reads_the_same_whatever_requests_puts_in_its_text(
    cfg, store, monkeypatch
):
    """The message comes from the error type alone, never from its text."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setenv("TELEGRAM_PROXY", PROXY)
    seen = []

    for text in ("Unable to connect to proxy", "connection reset by peer: something else"):
        def dead_proxy(url, **kwargs):
            raise requests.exceptions.ProxyError(text)

        monkeypatch.setattr(notify_mod.requests, "post", dead_proxy)
        with pytest.raises(NotifyError) as raised:
            Notifier(cfg, store).send_text("hello")
        seen.append(str(raised.value))

    assert seen == [
        "telegram sendMessage failed: proxy not reachable",
        "telegram sendMessage failed: proxy not reachable",
    ]


def test_another_transport_error_names_only_its_type(cfg, store, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")

    def slow(url, **kwargs):
        raise requests.exceptions.ReadTimeout(f"with url: /bot123:abc/sendMessage {kwargs}")

    monkeypatch.setattr(notify_mod.requests, "post", slow)

    with pytest.raises(NotifyError) as raised:
        Notifier(cfg, store).send_text("hello")

    assert str(raised.value) == "telegram sendMessage failed: ReadTimeout"


@pytest.mark.parametrize(
    "value",
    ["127.0.0.1:2080", "htp://127.0.0.1:2080", "http://", "ftp://127.0.0.1:21"],
)
def test_a_proxy_value_requests_cannot_use_is_named_at_the_setting(
    cfg, store, monkeypatch, value
):
    """A typo must be reported where it is set, not as a requests error."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setenv("TELEGRAM_PROXY", value)
    calls = capture(monkeypatch)

    with pytest.raises(NotifyError) as refused:
        Notifier(cfg, store).send_text("hello")

    assert "TELEGRAM_PROXY" in str(refused.value)
    assert "http://127.0.0.1:2080" in str(refused.value)
    assert calls == []


def test_the_usable_proxy_schemes_pass(monkeypatch):
    monkeypatch.setattr(notify_mod, "_socks_support", lambda: True)
    for value in (PROXY, "https://127.0.0.1:8443", SOCKS, "socks4://127.0.0.1:1080"):
        assert notify_mod.proxy_problem(value) is None
    assert notify_mod.proxy_problem("") is None


def test_redact_hides_the_bot_token(cfg, store, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")

    text = Notifier(cfg, store).redact("bot123:abc failed, a network error")

    assert text == "bot<redacted> failed, a network error"


def test_redact_leaves_a_short_proxy_user_name_alone(cfg, store, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_PROXY", "http://a:secret@127.0.0.1:2080")

    line = "telegram getMe failed: proxy not reachable, a network error"

    assert Notifier(cfg, store).redact(line) == line


def test_a_socks_proxy_is_refused_when_pysocks_is_missing(cfg, store, monkeypatch):
    """requests' own error for this names neither TELEGRAM_PROXY nor the fix."""
    socks_setup(monkeypatch, pysocks=False)
    calls = capture(monkeypatch)

    with pytest.raises(NotifyError) as refused:
        Notifier(cfg, store).send_text("hello")

    assert "TELEGRAM_PROXY" in str(refused.value)
    assert "http://127.0.0.1:2080" in str(refused.value)
    assert calls == []


def test_a_socks_proxy_is_used_when_pysocks_is_installed(cfg, store, monkeypatch):
    """The refusal is about the missing package, not about socks as such."""
    socks_setup(monkeypatch, pysocks=True)
    calls = capture(monkeypatch)

    Notifier(cfg, store).send_text("hello")

    assert calls[0]["proxies"]["https"] == SOCKS


def test_check_keys_fails_on_a_socks_proxy_instead_of_confirming(cfg, monkeypatch, capsys):
    socks_setup(monkeypatch, pysocks=False)
    # The command reads this file to scan it for credentials.
    cfg.path.write_text("base_currency: USD\n", encoding="utf-8")

    assert cli.cmd_check_keys(cfg) == 1

    out = capsys.readouterr().out
    assert "FAIL  proxy" in out
    assert "check FAILED — telegram delivery: proxy" in out
    assert "confirmed" not in out


def test_check_keys_fails_when_the_proxy_rejects_get_me(cfg, monkeypatch, capsys):
    """A dead proxy is not an unverified route: no alert can leave through it."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setenv("TELEGRAM_PROXY", PROXY)
    cfg.path.write_text("base_currency: USD\n", encoding="utf-8")

    def dead_proxy(url, **kwargs):
        raise requests.exceptions.ProxyError("Unable to connect to proxy")

    monkeypatch.setattr(notify_mod.requests, "post", dead_proxy)

    assert cli.cmd_check_keys(cfg) == 1

    out = capsys.readouterr().out
    assert "FAIL  telegram" in out
    assert "through TELEGRAM_PROXY" in out
    assert "check FAILED — telegram delivery: telegram" in out
    assert "confirmed" not in out


class _Reply:
    status_code = 200

    def __init__(self, body):
        self.body = body

    def json(self):
        return self.body


def test_check_keys_fails_on_a_chat_id_that_does_not_resolve(cfg, monkeypatch, capsys):
    """getMe never reads TELEGRAM_CHAT_ID, so a wrong one would pass without this."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    cfg.path.write_text("base_currency: USD\n", encoding="utf-8")

    def fake_post(url, **kwargs):
        if url.endswith("/getMe"):
            return _Reply({"ok": True, "result": {"username": "bot"}})
        return _Reply({"ok": False, "description": "Bad Request: chat not found"})

    monkeypatch.setattr(notify_mod.requests, "post", fake_post)

    assert cli.cmd_check_keys(cfg) == 1

    out = capsys.readouterr().out
    assert "ok    telegram" in out
    assert "FAIL  chat" in out
    assert "check FAILED — telegram delivery: chat" in out


def test_check_keys_confirms_a_token_and_a_chat(cfg, monkeypatch, capsys):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    cfg.path.write_text("base_currency: USD\n", encoding="utf-8")

    def fake_post(url, **kwargs):
        if url.endswith("/getMe"):
            return _Reply({"ok": True, "result": {"username": "bot"}})
        return _Reply({"ok": True, "result": {"title": "My chat"}})

    monkeypatch.setattr(notify_mod.requests, "post", fake_post)

    assert cli.cmd_check_keys(cfg) == 0

    out = capsys.readouterr().out
    assert "ok    chat" in out
    assert "My chat 42 reachable" in out
    assert "read-only confirmed and telegram delivery reached" in out


def test_check_keys_does_not_read_a_comment_as_a_credential(cfg, monkeypatch, capsys):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    cfg.path.write_text(
        "# This file is public. Neither value is a key: neither is a secret.\n"
        "base_currency: USD\n",
        encoding="utf-8",
    )

    def fake_post(url, **kwargs):
        if url.endswith("/getMe"):
            return _Reply({"ok": True, "result": {"username": "bot"}})
        return _Reply({"ok": True, "result": {"title": "My chat"}})

    monkeypatch.setattr(notify_mod.requests, "post", fake_post)

    assert cli.cmd_check_keys(cfg) == 0
    assert "no credentials in config.yaml" in capsys.readouterr().out


def test_the_poll_retry_reports_a_socks_proxy_instead_of_sending(cfg, store, monkeypatch):
    socks_setup(monkeypatch, pysocks=False)
    alert_id = store.record_alert("peg_depeg", "critical", "USDT slipped", "fp:1")
    store.set_delivery(alert_id, False, "failed")
    calls = capture(monkeypatch)

    # The proxy problem stops the send, so the retry counts as a failed attempt:
    # a run whose sends all fail this way must go red rather than look quiet.
    assert cli._retry_failed(Notifier(cfg, store), store, cfg) == (0, 1)
    assert calls == []


def test_a_failed_retry_is_counted_so_the_run_can_go_red(cfg, store, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    alert_id = store.record_alert("peg_depeg", "critical", "USDT slipped", "fp:1")
    store.set_delivery(alert_id, False, "failed")

    def refused(url, **kwargs):
        raise requests.ConnectionError("api.telegram.org unreachable")

    monkeypatch.setattr(notify_mod.requests, "post", refused)

    assert cli._retry_failed(Notifier(cfg, store), store, cfg) == (0, 1)


def test_a_failed_send_is_retried_on_the_next_poll(cfg, store, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    alert_id = store.record_alert("peg_depeg", "critical", "USDT slipped", "fp:1")
    store.set_delivery(alert_id, False, "failed")
    calls = capture(monkeypatch)

    sent, failed = cli._retry_failed(Notifier(cfg, store), store, cfg)

    assert (sent, failed) == (1, 0)
    row = store.conn.execute(
        "SELECT time, delivered, delivery FROM alerts WHERE id=?", (alert_id,)
    ).fetchone()
    assert calls[0]["json"]["text"] == (
        f"Late alert — first fired {row['time']}\nUSDT slipped"
    )
    assert (row["delivered"], row["delivery"]) == (1, "ok")


def test_a_retry_does_not_restart_the_rules_cooldown(cfg, store, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    alert_id = store.record_alert("peg_depeg", "critical", "USDT slipped", "fp:1")
    store.set_delivery(alert_id, False, "failed")
    store.mark_rule_fired("peg_depeg")
    fired_at = "2000-01-01T00:00:00Z"
    with store.conn:
        store.conn.execute(
            "UPDATE rule_state SET last_fired=? WHERE rule=?", (fired_at, "peg_depeg")
        )
    capture(monkeypatch)

    assert cli._retry_failed(Notifier(cfg, store), store, cfg) == (1, 0)

    state = store.rule_state("peg_depeg")
    assert state["last_fired"] == fired_at
    assert state["counter"] == 1


def test_a_failed_send_older_than_the_retry_window_waits_for_the_digest(
    cfg, store, monkeypatch
):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    alert_id = store.record_alert("peg_depeg", "critical", "USDT slipped", "fp:1")
    store.set_delivery(alert_id, False, "failed")
    with store.conn:
        store.conn.execute(
            "UPDATE alerts SET time=? WHERE id=?",
            ("2000-01-01T00:00:00Z", alert_id),
        )
    calls = capture(monkeypatch)

    assert cli._retry_failed(Notifier(cfg, store), store, cfg) == (0, 0)
    assert calls == []


def test_the_hourly_cap_counts_a_late_retry_in_the_hour_it_was_sent(
    cfg, store, monkeypatch
):
    """A backlog must not leave at once: a late send spends a slot now.

    The alert was raised five hours ago, so a cap that counted raise times
    would not see the retry at all and would then send a tenth message on top
    of it. Counted by send time, the retry fills the hour.
    """
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    alert_id = store.record_alert("peg_depeg", "critical", "USDT slipped", "fp:old")
    store.set_delivery(alert_id, False, "failed")
    raised = iso(parse_iso(utc_now()) - timedelta(hours=5))
    with store.conn:
        store.conn.execute("UPDATE alerts SET time=? WHERE id=?", (raised, alert_id))
    capture(monkeypatch)

    assert cli._retry_failed(Notifier(cfg, store), store, cfg) == (1, 0)
    hour_ago = iso(parse_iso(utc_now()) - timedelta(hours=1))
    assert store.sent_since(hour_ago) == 1

    _fill_hour(cfg, store, keep_free=1)
    live = Event(
        rule=RULE_DEPEG, severity="critical", fingerprint="fp:live", message="USDT slipped"
    )

    assert [d for _, d, _ in Notifier(cfg, store).deliver([live])] == ["capped"]


def test_the_hourly_cap_spends_its_slots_on_the_most_severe_alerts(
    cfg, store, monkeypatch
):
    """A digest note must not take the last slot a critical alert needed."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    calls = capture(monkeypatch)
    low = [
        Event(rule=RULE_DEPEG, severity="digest", fingerprint=f"low:{i}", message=f"low {i}")
        for i in range(2)
    ]
    high = [
        Event(rule=RULE_DEPEG, severity="critical", fingerprint=f"high:{i}", message=f"high {i}")
        for i in range(cfg.thresholds.max_alerts_per_hour)
    ]

    results = Notifier(cfg, store).deliver(low + high)

    held = [event for event, delivery, _ in results if delivery == "capped"]
    assert [event.severity for event in held] == ["digest", "digest"]
    assert len(calls) == cfg.thresholds.max_alerts_per_hour
    sent = [call["json"]["text"] for call in calls]
    assert all(text.startswith("high ") for text in sent)


def _fill_hour(cfg, store, keep_free: int) -> None:
    """Deliver enough alerts that only `keep_free` slots are left this hour."""
    for n in range(cfg.thresholds.max_alerts_per_hour - keep_free):
        ok_id = store.record_alert("gas_spike", "warn", "gas up", f"fp:ok:{n}")
        store.set_delivery(ok_id, True, "ok")
        store.record_send()


def test_the_retry_leaves_the_last_slot_to_a_live_critical_alert(cfg, store, monkeypatch):
    """The retry runs first, so an old digest-tier failure must not take this slot."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    _fill_hour(cfg, store, keep_free=1)
    old_id = store.record_alert("gas_cost_share", "digest", "gas is cheap", "fp:old")
    store.set_delivery(old_id, False, "failed")
    critical = Event(
        rule=RULE_DEPEG, severity="critical", fingerprint="fp:depeg", message="USDT slipped"
    )
    calls = capture(monkeypatch)

    assert cli._retry_failed(Notifier(cfg, store), store, cfg, [critical]) == (0, 0)
    assert calls == []
    assert [d for _, d, _ in Notifier(cfg, store).deliver([critical])] == ["ok"]


def test_a_dead_route_stops_the_retry_after_a_few_tries(cfg, store, monkeypatch):
    """Each try can wait 15 seconds, and the cron window is five minutes."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    for n in range(5):
        alert_id = store.record_alert("peg_depeg", "critical", f"slip {n}", f"fp:{n}")
        store.set_delivery(alert_id, False, "failed")
    tries = []

    def refused(url, **kwargs):
        tries.append(kwargs)
        raise requests.ConnectionError("api.telegram.org unreachable")

    monkeypatch.setattr(notify_mod.requests, "post", refused)

    assert cli._retry_failed(Notifier(cfg, store), store, cfg) == (0, cli.MAX_RETRY_FAILURES)
    assert len(tries) == cli.MAX_RETRY_FAILURES


def test_the_retry_sends_the_worst_failure_first(cfg, store, monkeypatch):
    """One slot, two failed rows: the newer critical one must be the one sent."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    _fill_hour(cfg, store, keep_free=1)
    old = store.record_alert("gas_cost_share", "digest", "gas is cheap", "fp:old")
    store.set_delivery(old, False, "failed")
    recent = store.record_alert("peg_depeg", "critical", "USDT slipped", "fp:new")
    store.set_delivery(recent, False, "failed")
    calls = capture(monkeypatch)

    assert cli._retry_failed(Notifier(cfg, store), store, cfg) == (1, 0)

    assert len(calls) == 1
    assert "USDT slipped" in calls[0]["json"]["text"]
    assert "gas is cheap" not in calls[0]["json"]["text"]


def test_a_run_without_a_critical_event_lets_the_retry_use_the_last_slot(
    cfg, store, monkeypatch
):
    """The held-back slot is for critical alerts only, not for every run."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    _fill_hour(cfg, store, keep_free=1)
    old_id = store.record_alert("gas_cost_share", "digest", "gas is cheap", "fp:old")
    store.set_delivery(old_id, False, "failed")
    warn = Event(
        rule=RULE_DEPEG, severity="warn", fingerprint="fp:warn", message="USDT off peg"
    )
    calls = capture(monkeypatch)

    assert cli._retry_failed(Notifier(cfg, store), store, cfg, [warn]) == (1, 0)
    assert len(calls) == 1


def test_a_full_hour_leaves_no_room_for_the_retry(cfg, store, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    for n in range(cfg.thresholds.max_alerts_per_hour):
        ok_id = store.record_alert("gas_spike", "warn", "gas up", f"fp:ok:{n}")
        store.set_delivery(ok_id, True, "ok")
        store.record_send()
    failed_id = store.record_alert("peg_depeg", "critical", "USDT slipped", "fp:1")
    store.set_delivery(failed_id, False, "failed")
    calls = capture(monkeypatch)

    assert cli._retry_failed(Notifier(cfg, store), store, cfg) == (0, 0)
    assert calls == []


def test_status_counts_delivery_over_the_last_day(cfg, store, capsys):
    sent = store.record_alert("gas_spike", "warn", "gas up", "fp:sent")
    store.set_delivery(sent, True, "ok")
    held = store.record_alert("gas_spike", "warn", "gas up", "fp:held")
    store.set_delivery(held, False, "quiet")

    assert cli.cmd_status(cfg) == 0

    out = capsys.readouterr().out
    assert "alerts last 24h    2 raised · 1 delivered · 1 held" in out


def test_status_names_the_proxy_without_its_credentials(cfg, capsys, monkeypatch):
    monkeypatch.setenv("TELEGRAM_PROXY", "http://bob:hunter2@127.0.0.1:2080")
    assert cli.cmd_status(cfg) == 0
    out = capsys.readouterr().out
    assert "TELEGRAM_PROXY http://127.0.0.1:2080 (credentials set, not shown)" in out
    assert "hunter2" not in out
    assert "bob" not in out

    monkeypatch.setenv("TELEGRAM_PROXY", "127.0.0.1:2080")
    assert cli.cmd_status(cfg) == 0
    assert "TELEGRAM_PROXY set, but unreadable" in capsys.readouterr().out

    monkeypatch.delenv("TELEGRAM_PROXY")
    assert cli.cmd_status(cfg) == 0
    assert "TELEGRAM_PROXY not set" in capsys.readouterr().out
