"""Telegram transport: the optional proxy reaches these calls and nothing else.

No network and no real Telegram: requests.post is replaced here, so these tests
see the exact arguments a real send would make.
"""

from __future__ import annotations

import pytest
import requests

import monitor.notify as notify_mod
from monitor import cli
from monitor.notify import Notifier, NotifyError

PROXY = "http://127.0.0.1:2080"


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
        # requests puts the full url, token included, in the ProxyError text.
        raise requests.exceptions.ProxyError(
            "HTTPSConnectionPool(host='127.0.0.1', port=2080): Max retries exceeded "
            f"with url: /bot{token}/sendMessage (Caused by ProxyError('Unable to connect "
            "to proxy', NewConnectionError('Connection refused')))"
        )

    monkeypatch.setattr(notify_mod.requests, "post", dead_proxy)

    with pytest.raises(NotifyError) as raised:
        Notifier(cfg, store).send_text("hello")

    message = str(raised.value)
    assert token not in message
    assert "<redacted>" in message
    assert "ProxyError" in message


def test_status_names_the_proxy_without_its_credentials(cfg, capsys, monkeypatch):
    monkeypatch.setenv("TELEGRAM_PROXY", "http://bob:hunter2@127.0.0.1:2080")
    assert cli.cmd_status(cfg) == 0
    out = capsys.readouterr().out
    assert "TELEGRAM_PROXY http://127.0.0.1:2080 (credentials set, not shown)" in out
    assert "hunter2" not in out
    assert "bob" not in out

    monkeypatch.delenv("TELEGRAM_PROXY")
    assert cli.cmd_status(cfg) == 0
    assert "TELEGRAM_PROXY not set" in capsys.readouterr().out
