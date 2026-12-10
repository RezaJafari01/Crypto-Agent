"""Telegram delivery for a private chat only.

Two limits, both enforced here: at most 10 Telegram messages per hour, and no
digest-tier alert during quiet hours. Phase 1 sends no digest-tier events and
has no digest to hold one for, so nothing here waits for morning.
Alerts that do not go out are stored with the reason instead of vanishing.
"""

from __future__ import annotations

import html
import importlib.util
import os
from datetime import datetime, time, timedelta
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests

from .config import Config
from .rules import Event
from .store import Store, iso, parse_iso, utc_now

TELEGRAM_API = "https://api.telegram.org"


class NotifyError(Exception):
    pass


def _socks_support() -> bool:
    """Whether requests can read a socks:// proxy here, which needs PySocks."""
    return importlib.util.find_spec("socks") is not None


PROXY_SCHEMES = ("http", "https", "socks4", "socks4a", "socks5", "socks5h")

# What the hour's slots are spent on first. A digest-tier note can wait for the
# digest, a critical alert cannot, so the cap must never spend its last slot on
# the first of the two just because a rule listed it first.
SEVERITY_RANK = {"critical": 0, "warn": 1, "digest": 2}


def proxy_problem(proxy: str) -> str | None:
    """Why this TELEGRAM_PROXY value cannot work here, or None when it can.

    requests reads a socks:// value only with PySocks, and its errors name
    neither the setting nor the fix. So the value is checked here, before the
    request: an unusable one is reported at the setting that holds it. The value
    is never echoed, because it can carry a proxy password.
    """
    try:
        parts = urlsplit(proxy) if proxy else None
    except ValueError:
        return (
            "TELEGRAM_PROXY cannot be read as a url. Write it as"
            " http://127.0.0.1:2080"
        )
    scheme = parts.scheme.lower() if parts else ""
    if not parts:
        return None
    if scheme not in PROXY_SCHEMES:
        found = f"{scheme}://" if scheme else "no scheme"
        return (
            f"TELEGRAM_PROXY has {found}, which requests cannot send through."
            " Write it as http://127.0.0.1:2080, or socks5://127.0.0.1:1080"
            " for a socks proxy"
        )
    if not parts.hostname:
        return (
            "TELEGRAM_PROXY has no host. Write it as http://127.0.0.1:2080"
        )
    if scheme.startswith("socks") and not _socks_support():
        return (
            f"TELEGRAM_PROXY is {scheme}, and a socks proxy needs the PySocks"
            " package, which is not installed. Set TELEGRAM_PROXY to an http proxy"
            " such as http://127.0.0.1:2080, or install PySocks"
        )
    return None


def _failed(method: str, exc: Exception) -> str:
    """One short line for a call that failed, built without the error's own text.

    requests puts its retry boilerplate and the request url in that text, and
    the url holds the bot token. Neither is safe to store or useful to read, so
    the words here are fixed.
    """
    if isinstance(exc, requests.exceptions.ProxyError):
        return f"telegram {method} failed: proxy not reachable"
    return f"telegram {method} failed: {type(exc).__name__}"


class Notifier:
    def __init__(self, cfg: Config, store: Store):
        self.cfg = cfg
        self.store = store
        self.token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
        self.chat_id = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
        # Optional, and only for this transport: where api.telegram.org is not
        # reachable directly, alerts go through a local proxy, http or socks.
        # Price, rpc and heartbeat traffic do not use it.
        self.proxy = (os.environ.get("TELEGRAM_PROXY") or "").strip()

    @property
    def configured(self) -> bool:
        return bool(self.token and self.chat_id)

    def redact(self, text: str) -> str:
        if self.token:
            text = text.replace(self.token, "<redacted>")
        return text

    # -- transport -------------------------------------------------------
    def _call(self, method: str, payload: dict) -> dict:
        if not self.token:
            raise NotifyError("TELEGRAM_BOT_TOKEN is not set in monitor/.env")
        problem = proxy_problem(self.proxy)
        if problem:
            raise NotifyError(problem)
        try:
            resp = requests.post(
                f"{TELEGRAM_API}/bot{self.token}/{method}",
                json=payload,
                timeout=15,
                headers={"User-Agent": "crypto-monitor/0.1 (read-only; phase 1)"},
                proxies={"http": self.proxy, "https": self.proxy} if self.proxy else None,
            )
        except Exception as exc:  # noqa: BLE001
            raise NotifyError(self.redact(_failed(method, exc))) from exc

        try:
            body = resp.json()
        except ValueError:
            raise NotifyError(self.redact(f"telegram {method} returned non-JSON (HTTP {resp.status_code})"))

        if not body.get("ok"):
            detail = body.get("description") or f"HTTP {resp.status_code}"
            raise NotifyError(self.redact(f"telegram {method} refused: {detail}"))
        return body

    def send_text(self, text: str) -> None:
        self._call(
            "sendMessage",
            {
                "chat_id": self.chat_id,
                "text": html.escape(text),
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
        )

    def get_me(self) -> dict:
        return self._call("getMe", {})

    def get_chat(self) -> dict:
        """Read the configured chat, so a wrong TELEGRAM_CHAT_ID shows up here."""
        return self._call("getChat", {"chat_id": self.chat_id})

    # -- policy ----------------------------------------------------------
    def in_quiet_hours(self) -> bool:
        window = (self.cfg.schedule.quiet_hours or "").strip()
        if not window or "-" not in window:
            return False
        try:
            tz = ZoneInfo(self.cfg.schedule.digest_timezone)
        except (ZoneInfoNotFoundError, ValueError):
            return False
        start_s, end_s = window.split("-", 1)
        try:
            start = time.fromisoformat(start_s.strip())
            end = time.fromisoformat(end_s.strip())
        except ValueError:
            return False
        now = datetime.now(tz).time()
        if start <= end:
            return start <= now < end
        return now >= start or now < end

    def _hour_count(self) -> int:
        # By send time, not raise time: a late retry spends a slot in the hour
        # it actually leaves, so a backlog cannot all go out at once. The unit is
        # messages: a digest that carries ten held alerts spends one slot, so it
        # cannot block the next hour's alerts.
        return self.store.sent_since(iso(parse_iso(utc_now()) - timedelta(hours=1)))

    def deliver(self, events: list[Event]) -> list[tuple[Event, str, str]]:
        """Send events. Returns (event, delivery, note) per event.

        The list is sorted by severity before the cap is checked, because each
        send raises the hour's count for the next one. Sorted is stable, so
        events of one tier keep the order the rules produced.
        """
        results: list[tuple[Event, str, str]] = []
        cap = self.cfg.thresholds.max_alerts_per_hour
        quiet = self.in_quiet_hours()

        for event in sorted(
            events,
            key=lambda e: SEVERITY_RANK.get(e.severity, len(SEVERITY_RANK)),
        ):
            alert_id = self.store.record_alert(
                event.rule, event.severity, event.message, event.fingerprint
            )

            if not self.configured:
                self.store.set_delivery(alert_id, False, "unsent")
                results.append((event, "unsent", "TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID not set"))
                continue

            if quiet and event.severity == "digest":
                self.store.set_delivery(alert_id, False, "quiet")
                results.append((event, "quiet", "held for the next digest"))
                continue

            if self._hour_count() >= cap:
                self.store.set_delivery(alert_id, False, "capped")
                results.append((event, "capped", f"{cap}/hour reached; rolled into the digest"))
                continue

            try:
                self.send_text(event.message)
            except NotifyError as exc:
                self.store.set_delivery(alert_id, False, "failed")
                results.append((event, "failed", str(exc)))
                continue

            self.store.set_delivery(alert_id, True, "ok")
            self.store.record_send()
            self.store.mark_rule_fired(event.rule)
            results.append((event, "ok", ""))

        return results
