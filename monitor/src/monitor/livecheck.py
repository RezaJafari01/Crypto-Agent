"""Read the live endpoints the monitor depends on, once, and say what answered.

The suite is fully mocked on purpose: it must pass with no network at all. That
is also its blind spot. A provider that changes the shape of its reply leaves
every test green while the monitor reads nothing, and the heartbeat only says
the run is alive, not that its reads came back.

This module asks the four live sources the monitor cannot work without —
DefiLlama for prices, a BSC node for the chain head, the separate node that
serves log queries for the approval watch, and Telegram's getMe for the alert
route — and fails when one stops answering in the shape the code expects. It
only reads: no key moves, no message is sent, nothing is stored.

Run it by hand:

    cd monitor && PYTHONPATH=src python -m monitor.livecheck
"""

from __future__ import annotations

import os
import sys

import requests

from .config import Config, ConfigError, load_config
from .fetch import rpc, wallet_events
from .fetch.prices import PriceFetchError, fetch_prices
from .fetch.wallet_events import APPROVAL_TOPIC

USER_AGENT = "crypto-monitor/0.2 (read-only)"
TELEGRAM_API = "https://api.telegram.org"
BSC_CHAIN_ID = 56
TIMEOUT_SECONDS = 15.0

Check = tuple[bool | None, str]


def check_prices(cfg: Config) -> Check:
    """Every configured token must come back with a positive price."""
    try:
        quotes, missing = fetch_prices(cfg)
    except PriceFetchError as exc:
        return False, f"defillama failed: {exc}"
    if missing:
        return False, f"defillama returned no price for: {', '.join(missing)}"
    sample = ", ".join(f"{q.symbol} {q.price:g}" for q in quotes[:3])
    return True, f"{len(quotes)} prices (for example {sample}); newest {quotes[0].observed_at}"


def check_rpc() -> Check:
    """The default endpoint must still be BSC, and must still serve a head."""
    url = rpc.endpoint()
    try:
        chain_hex = rpc.call(url, "eth_chainId", [], TIMEOUT_SECONDS)
        head_hex = rpc.call(url, "eth_blockNumber", [], TIMEOUT_SECONDS)
    except rpc.RpcError as exc:
        return False, str(exc)
    chain = int(chain_hex, 16)
    if chain != BSC_CHAIN_ID:
        return False, f"rpc answered chain {chain}, expected {BSC_CHAIN_ID}"
    head = int(head_hex, 16)
    if head <= 0:
        return False, "rpc answered block 0"
    return True, f"chain {chain} at block {head}"


def check_wallet_logs(cfg: Config) -> Check:
    """One small eth_getLogs on the node the approval watch depends on.

    The default BSC endpoint refuses eth_getLogs, which is why the watch names
    its own node. The range is the same 64 blocks below the head that the scan
    leaves for a load-balanced node, so this asks the question the watch asks.
    """
    settings = cfg.wallet_events
    if not settings.enabled:
        return None, "not checked: wallet_events.enabled is false"
    if not cfg.wallet.configured:
        return None, "not checked: the wallet address is not a valid 0x address"
    token = next((t for t in cfg.tokens if t.contract), None)
    if token is None:
        return None, "not checked: no token in config has a contract"

    try:
        head = wallet_events.latest_block(settings)
        owner = "0x" + cfg.wallet.address[2:].lower().rjust(64, "0")
        rows = rpc.logs(
            settings.rpc_url,
            str(token.contract),
            [APPROVAL_TOPIC, owner],
            max(0, head - 64),
            head - 1,
            float(settings.timeout_seconds),
            int(settings.retries),
        )
    except rpc.RpcError as exc:
        return False, str(exc)
    return True, f"{len(rows)} {token.symbol} approval logs in 64 blocks below {head}"


def check_telegram() -> Check:
    """getMe proves the token and the API host still work, without sending.

    A missing token is not a failed read: this job must not go red because a
    secret was never added. It is also not a pass, so the run says so out loud
    and GitHub shows the warning on the run.
    """
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token:
        print("::warning::telegram getMe was not checked: TELEGRAM_BOT_TOKEN is not set")
        return None, "not checked: TELEGRAM_BOT_TOKEN is empty"

    url = f"{TELEGRAM_API}/bot{token}/getMe"
    try:
        resp = requests.get(url, timeout=TIMEOUT_SECONDS, headers={"User-Agent": USER_AGENT})
    except Exception as exc:  # noqa: BLE001 - the type is the whole message here
        # Never the exception text: requests puts the request url, and the token, in it.
        return False, f"getMe failed: {type(exc).__name__}"
    if not resp.ok:
        return False, f"getMe returned HTTP {resp.status_code}"
    try:
        body = resp.json()
    except ValueError:
        return False, "getMe returned non-JSON"
    if not body.get("ok"):
        detail = body.get("description") or "no description"
        return False, f"getMe refused: {detail}"
    username = (body.get("result") or {}).get("username")
    return True, f"getMe ok as @{username}" if username else "getMe ok, no username"


def main() -> int:
    try:
        cfg = load_config()
    except ConfigError as exc:
        print(f"config    FAIL {exc}")
        return 1

    results = [
        ("prices", check_prices(cfg)),
        ("bsc rpc", check_rpc()),
        ("wallet logs", check_wallet_logs(cfg)),
        ("telegram", check_telegram()),
    ]

    failed = False
    lines: list[str] = []
    for name, (ok, detail) in results:
        if ok is None:
            state = "skip"
        elif ok:
            state = "ok"
        else:
            state = "FAIL"
            failed = True
        lines.append(f"{name:<11} {state:<4} {detail}")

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
