"""Read the live endpoints the monitor depends on, once, and say what answered.

The suite is fully mocked on purpose: it must pass with no network at all. That
is also its blind spot. A provider that changes the shape of its reply leaves
every test green while the monitor reads nothing, and the heartbeat only says
the run is alive, not that its reads came back.

This module asks the six live sources the monitor cannot work without —
DefiLlama for prices, a BSC node for the chain head, the separate node that
serves log queries for the approval watch, Telegram's getMe for the alert
route, the 3-month bill's sources, and the chain read of every lp position —
and fails when one stops answering in the shape the code expects. One
exception is a price that one token does not get: that is a warning, not a
failure, so a delisted token cannot keep the job red. It only reads: no key
moves, no message is sent, nothing is stored.

Run it by hand:

    cd monitor && PYTHONPATH=src python -m monitor.livecheck
"""

from __future__ import annotations

import json
import os
import sys
import time

import requests
import websocket

from .config import Config, ConfigError, load_config
from .fetch import lp_stream, rpc, wallet_events
from .fetch.lp import LPFetchError, fetch_positions
from .fetch.prices import PriceFetchError, fetch_prices
from .fetch.wallet_events import APPROVAL_TOPIC
from .fetch.yields import YieldFetchError, latest_tbill

USER_AGENT = "crypto-monitor/0.2 (read-only)"
TELEGRAM_API = "https://api.telegram.org"
BSC_CHAIN_ID = 56
TIMEOUT_SECONDS = 15.0
# How long the stream check waits for one Swap frame after subscribing. A node
# can accept the subscription and then never push a frame; 45 seconds is long
# enough for an active pool to show a trade and short enough for a daily job.
STREAM_FRAME_SECONDS = 45.0

# (state, detail). State is "ok", "warn", "skip" or "fail".
Check = tuple[str, str]
DISPLAY = {"ok": "ok", "warn": "WARN", "skip": "skip", "fail": "FAIL"}


def annotate(level: str, name: str, detail: str) -> None:
    """Put one workflow command line on the run page, so the cause needs no log.

    GitHub ends a workflow command at a newline, so a wrapped detail would cut
    the annotation short. The text is folded to one line first.
    """
    print(f"::{level}::{name}: {' '.join(detail.split())}")


def check_prices(cfg: Config) -> Check:
    """A total price failure fails. A single token without a price only warns.

    DefiLlama still answers when one token leaves its list. A red run every day
    for one delisted token teaches everyone to ignore the job, so that case is
    reported as a warning and the rest of the prices still count.
    """
    try:
        quotes, missing = fetch_prices(cfg)
    except PriceFetchError as exc:
        return "fail", f"defillama failed: {exc}"
    sample = ", ".join(f"{q.symbol} {q.price:g}" for q in quotes[:3])
    got = f"{len(quotes)} prices (for example {sample}); newest {quotes[0].observed_at}"
    if missing:
        return "warn", f"defillama returned no price for: {', '.join(missing)}; got {got}"
    return "ok", got


def check_rpc(cfg: Config) -> Check:
    """The endpoint list must still reach BSC, and must still serve a head."""
    urls = rpc.endpoints(cfg)
    try:
        chain_hex = rpc.call(urls, "eth_chainId", [], TIMEOUT_SECONDS)
        head_hex = rpc.call(urls, "eth_blockNumber", [], TIMEOUT_SECONDS)
    except rpc.RpcError as exc:
        return "fail", str(exc)
    chain = int(chain_hex, 16)
    if chain != BSC_CHAIN_ID:
        return "fail", f"rpc answered chain {chain}, expected {BSC_CHAIN_ID}"
    head = int(head_hex, 16)
    if head <= 0:
        return "fail", "rpc answered block 0"
    return "ok", f"chain {chain} at block {head}"


def check_wallet_logs(cfg: Config) -> Check:
    """One small eth_getLogs on the node the approval watch depends on.

    The default BSC endpoint refuses eth_getLogs, which is why the watch names
    its own node. The range is the same 64 blocks below the head that the scan
    leaves for a load-balanced node, so this asks the question the watch asks.
    """
    settings = cfg.wallet_events
    if not settings.enabled:
        return "skip", "not checked: wallet_events.enabled is false"
    if not cfg.wallet.configured:
        return "skip", "not checked: the wallet address is not a valid 0x address"
    token = next((t for t in cfg.tokens if t.contract), None)
    if token is None:
        return "skip", "not checked: no token in config has a contract"

    try:
        head = wallet_events.latest_block(settings)
        owner = "0x" + cfg.wallet.address[2:].lower().rjust(64, "0")
        rows = rpc.logs(
            wallet_events.endpoints(settings),
            str(token.contract),
            [APPROVAL_TOPIC, owner],
            max(0, head - 64),
            head - 1,
            float(settings.timeout_seconds),
            int(settings.retries),
        )
    except rpc.RpcError as exc:
        return "fail", str(exc)
    return "ok", f"{len(rows)} {token.symbol} approval logs in 64 blocks below {head}"


def check_tbill(cfg: Config) -> Check:
    """Read the 3-month bill from the first source that answers, storing nothing.

    When the first configured source fails and the next one answers, the read
    works but the order did not: that is a warning, so a quiet fallback shows
    on the run page before it hides a worse break.
    """
    try:
        source, day, rate = latest_tbill(cfg)
    except YieldFetchError as exc:
        return "fail", f"t-bill failed: {exc}"
    got = f"3-month bill {rate * 100:.2f}% for {day} from {source}"
    first = cfg.tbill_sources[0]
    if source != first:
        return "warn", f"{got}; {first} was tried first and did not answer"
    return "ok", got


def check_positions(cfg: Config) -> Check:
    """Read every lp position from the chain: one position per lp venue.

    A short count means a venue did not answer, and the poll would print a gap
    instead of a position. The failure detail carries the masked issue lines;
    no full token id is ever printed here.
    """
    venues = [v for v in cfg.venues if str(v.get("kind", "")).lower() == "lp"]
    if not venues:
        return "skip", "not checked: no lp venue in config"
    try:
        positions, issues = fetch_positions(cfg)
    except LPFetchError as exc:
        return "fail", f"lp read failed: {exc}"
    if len(positions) != len(venues):
        why = "; ".join(issues) or "no issue was reported"
        return "fail", f"{len(positions)} of {len(venues)} lp positions read: {why}"
    return "ok", f"{len(positions)} of {len(venues)} lp positions read"


def check_stream(cfg: Config) -> Check:
    """Subscribe to each pool's Swap logs and wait for one frame.

    The stream is the fastest path for an LP band edge. Its known silent
    failure is a node that accepts a subscription and never pushes a frame.
    Endpoints are tried in order; a refusal on all of them fails the check. A
    subscription that answers but stays quiet for STREAM_FRAME_SECONDS is a
    warning, not a failure: a quiet pool can be real, but it should show on
    the run page.
    """
    settings = cfg.lp_stream
    if not settings.enabled:
        return "skip", "not checked: lp_stream.enabled is false"
    try:
        positions, _issues = fetch_positions(cfg)
    except LPFetchError as exc:
        return "fail", f"stream not checked, lp read failed: {exc}"
    pools = sorted(lp_stream.by_pool(positions))
    if not pools:
        return "skip", "not checked: no lp position to subscribe to"
    urls = settings.urls or list(lp_stream.DEFAULT_STREAM_URLS)
    last = "no endpoint was tried"
    for url in urls:
        ws = None
        try:
            ws = websocket.create_connection(
                url,
                timeout=settings.connect_seconds,
                header=[f"User-Agent: {lp_stream.USER_AGENT}"],
            )
            lp_stream._subscribe(ws, pools)
            saw_swap = False
            deadline = time.monotonic() + STREAM_FRAME_SECONDS
            while time.monotonic() < deadline:
                ws.settimeout(max(0.1, deadline - time.monotonic()))
                try:
                    raw = ws.recv()
                except websocket.WebSocketTimeoutException:
                    break
                try:
                    message = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                params = message.get("params") if isinstance(message, dict) else None
                if not isinstance(params, dict) or "result" not in params:
                    continue
                if lp_stream.swap_tick(params["result"]) is not None:
                    saw_swap = True
                    break
            if saw_swap:
                return "ok", (
                    f"subscribed and saw a Swap frame via {lp_stream.safe_url(url)}"
                )
            return "warn", (
                f"subscribed via {lp_stream.safe_url(url)} but saw no Swap frame"
                f" in {STREAM_FRAME_SECONDS:.0f}s; the socket may be silent"
            )
        except Exception as exc:  # noqa: BLE001 - any failure moves to the next endpoint
            last = (
                f"{lp_stream.safe_url(url)}: {type(exc).__name__}:"
                f" {lp_stream.scrub(exc)}"
            )
        finally:
            if ws is not None:
                try:
                    ws.close()
                except Exception:  # noqa: BLE001 - closing a dead socket may fail
                    pass
    return "fail", f"stream could not subscribe: {last}"


def check_telegram() -> Check:
    """getMe proves the token and the API host still work, without sending.

    A missing token is not a failed read: this job must not go red because a
    secret was never added. It is also not a pass, so the run says so out loud
    and GitHub shows the warning on the run.
    """
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token:
        print("::warning::telegram getMe was not checked: TELEGRAM_BOT_TOKEN is not set")
        return "skip", "not checked: TELEGRAM_BOT_TOKEN is empty"

    url = f"{TELEGRAM_API}/bot{token}/getMe"
    try:
        resp = requests.get(url, timeout=TIMEOUT_SECONDS, headers={"User-Agent": USER_AGENT})
    except Exception as exc:  # noqa: BLE001 - the type is the whole message here
        # Never the exception text: requests puts the request url, and the token, in it.
        return "fail", f"getMe failed: {type(exc).__name__}"
    if not resp.ok:
        return "fail", f"getMe returned HTTP {resp.status_code}"
    try:
        body = resp.json()
    except ValueError:
        return "fail", "getMe returned non-JSON"
    if not body.get("ok"):
        detail = body.get("description") or "no description"
        return "fail", f"getMe refused: {detail}"
    username = (body.get("result") or {}).get("username")
    return "ok", f"getMe ok as @{username}" if username else "getMe ok, no username"


def main() -> int:
    try:
        cfg = load_config()
    except ConfigError as exc:
        print(f"config    FAIL {exc}")
        annotate("error", "config", str(exc))
        return 1

    results = [
        ("prices", check_prices(cfg)),
        ("bsc rpc", check_rpc(cfg)),
        ("wallet logs", check_wallet_logs(cfg)),
        ("t-bill", check_tbill(cfg)),
        ("lp positions", check_positions(cfg)),
        ("stream", check_stream(cfg)),
        ("telegram", check_telegram()),
    ]

    failed = False
    lines: list[str] = []
    for name, (state, detail) in results:
        if state == "fail":
            failed = True
            annotate("error", name, detail)
        elif state == "warn":
            annotate("warning", name, detail)
        lines.append(f"{name:<11} {DISPLAY[state]:<4} {detail}")

    report = "\n".join(lines)
    print(report)

    # The job's own page is where someone looks after a red run; the log is not
    # always kept long enough.
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        try:
            with open(summary_path, "a", encoding="utf-8") as fh:
                fh.write(f"```\n{report}\n```\n")
        except OSError:
            pass
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
