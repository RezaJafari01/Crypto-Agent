"""Dead-man's switch: tell an outside service how this run ended.

Nothing on this machine can notice that the scheduler has stopped, because the
scheduler is what would notice. A ping the service expects and does not receive
is the one signal that outlives the machine, so each run reports itself here.

A plain ping would only prove the scheduler is alive: a run whose every fetch
failed still finishes, so it would report all well while the digest had nothing
fresh in it. A run that ends with a read unavailable pings the check's /fail URL
instead, so the service goes red for the same reason the run's output gives.
The same happens when a run tried to send an alert and every send was refused:
a dead token or a blocked bot reads nothing wrong, only the send is lost.

A run can also be killed before it reaches the ping at all: the crontab gives it
five minutes and TERM if it overruns. Silence there would only turn the check red
once its period and grace had gone by, so the signal is caught and reported as a
failure first — a killed run is a run that did not finish, which is the same news
`/fail` already carries. A KILL that follows a refused TERM cannot be caught, so
that one still ends in silence.

The ping is best-effort on purpose. A heartbeat service being unreachable says
nothing about the data this run just read, so every failure comes back as a
short reason for the run's own output instead of an exception.
"""

from __future__ import annotations

import os
import signal

import requests

ENV_VAR = "HEARTBEAT_URL"
DIGEST_ENV_VAR = "DIGEST_HEARTBEAT_URL"
FAIL_SUFFIX = "/fail"
TIMEOUT_SECONDS = 5
USER_AGENT = "crypto-monitor/0.1 (read-only; phase 1)"


def heartbeat_url(env_var: str = ENV_VAR) -> str:
    """The configured ping URL, or "" when no heartbeat is set up."""
    return (os.environ.get(env_var) or "").strip()


def ping(
    url: str | None = None,
    failed: bool = False,
    timeout: float = TIMEOUT_SECONDS,
    env_var: str = ENV_VAR,
) -> str:
    """Send the heartbeat, as a failure signal when the run could not read its data.

    `failed` swaps the check's plain URL for its /fail URL, so the service marks
    the run red instead of green. Returns "" when the ping was sent or when no
    URL is configured, otherwise a short reason it did not go out. Never raises:
    the caller has already done its work and its exit code must not depend on
    this.
    """
    target = heartbeat_url(env_var) if url is None else url.strip()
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


def _on_terminate(signum: int, frame, env_var: str = ENV_VAR) -> None:  # noqa: ARG001
    """Report the kill, then exit the way the signal meant to.

    The ping is the point: without it a killed run is indistinguishable from a
    scheduler that stopped, and the check waits out its period and grace before
    saying anything. The exit code keeps `128 + signum`, the shell's convention
    for dying on a signal, so a caller still sees a kill rather than a clean 0.
    """
    ping(failed=True, env_var=env_var)
    raise SystemExit(128 + signum)


def fail_on_terminate(env_var: str = ENV_VAR) -> None:
    """Have this run ping /fail if it is killed before its own ping."""
    signal.signal(signal.SIGTERM, lambda signum, frame: _on_terminate(signum, frame, env_var))
