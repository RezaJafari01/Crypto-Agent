"""Dead-man's switch: tell an outside service how this run ended.

Nothing on this machine can notice that the scheduler has stopped, because the
scheduler is what would notice. A ping the service expects and does not receive
is the one signal that outlives the machine, so each run reports itself here.

A plain ping would only prove the scheduler is alive: a run whose every fetch
failed still finishes, so it would report all well while the digest had nothing
fresh in it. A run that ends with a read unavailable pings the check's /fail URL
instead, so the service goes red for the same reason the run's output gives.

The ping is best-effort on purpose. A heartbeat service being unreachable says
nothing about the data this run just read, so every failure comes back as a
short reason for the run's own output instead of an exception.
"""

from __future__ import annotations

import os

import requests

ENV_VAR = "HEARTBEAT_URL"
FAIL_SUFFIX = "/fail"
TIMEOUT_SECONDS = 5
USER_AGENT = "crypto-monitor/0.1 (read-only; phase 1)"


def heartbeat_url() -> str:
    """The configured ping URL, or "" when no heartbeat is set up."""
    return (os.environ.get(ENV_VAR) or "").strip()


def ping(
    url: str | None = None, failed: bool = False, timeout: float = TIMEOUT_SECONDS
) -> str:
    """Send the heartbeat, as a failure signal when the run could not read its data.

    `failed` swaps the check's plain URL for its /fail URL, so the service marks
    the run red instead of green. Returns "" when the ping was sent or when no
    URL is configured, otherwise a short reason it did not go out. Never raises:
    the caller has already done its work and its exit code must not depend on
    this.
    """
    target = heartbeat_url() if url is None else url.strip()
    if not target:
        return ""
    if failed:
        target = target.rstrip("/") + FAIL_SUFFIX
    try:
        resp = requests.get(target, timeout=timeout, headers={"User-Agent": USER_AGENT})
    except Exception as exc:  # noqa: BLE001 - every failure here is reportable, not fatal
        return f"{type(exc).__name__}: {exc}"
    if not resp.ok:
        return f"HTTP {resp.status_code}"
    return ""
