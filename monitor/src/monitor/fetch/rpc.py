"""Read-only JSON-RPC for BNB Smart Chain.

Only eth_getBalance, eth_call, block-number reads and eth_getLogs are ever sent:
no key, no signature, no transaction. Anything outside READ_METHODS is refused
before a request is made.
"""

from __future__ import annotations

import os
import time

import requests

DEFAULT_RPC = "https://bsc-dataseed.binance.org"
USER_AGENT = "crypto-monitor/0.2 (read-only)"
READ_METHODS = frozenset(
    {
        "eth_getBalance",
        "eth_call",
        "eth_blockNumber",
        "eth_chainId",
        "eth_gasPrice",
        "eth_getLogs",
    }
)


class RpcError(Exception):
    """A read that did not come back. Callers report it; they never fill the gap."""


# A load-balanced public endpoint sends one request to different backends. Some
# are behind or have pruned older history, so the same read can fail on one
# answer and succeed on the next. These messages are retried; a real bad query
# (for example an invalid address) is not.
RETRYABLE_ERRORS = (
    "pruned history",
    "missing trie node",
    "header not found",
    "rate limit",
    "limit exceeded",
    "too many requests",
    "temporarily unavailable",
    "timeout",
    "busy",
)


def _retryable(detail: str) -> bool:
    low = detail.lower()
    return any(marker in low for marker in RETRYABLE_ERRORS)


def endpoint() -> str:
    return (os.environ.get("BSC_RPC_URL") or "").strip() or DEFAULT_RPC


def _rpc(url: str, method: str, params: list, timeout: float, retries: int):
    """Send one read and return the JSON reply, retrying transport and node errors.

    Failure text never includes the endpoint URL. requests puts the URL in its
    exception messages, and a keyed endpoint keeps its key there; this text is
    printed to the poll log and stored in the state database.
    """
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    last = "no attempt"

    for attempt in range(retries + 1):
        try:
            resp = requests.post(
                url, json=body, timeout=timeout, headers={"User-Agent": USER_AGENT}
            )
        except Exception as exc:  # noqa: BLE001 - any transport failure is a missing read
            last = type(exc).__name__
        else:
            if resp.status_code >= 400:
                last = f"HTTP {resp.status_code}"
            else:
                try:
                    payload = resp.json()
                except ValueError as exc:
                    last = str(exc)
                else:
                    if isinstance(payload, dict) and payload.get("error"):
                        detail = payload["error"].get("message") or payload["error"]
                        if attempt < retries and _retryable(str(detail)):
                            last = f"bsc rpc {method} error: {detail}"
                        else:
                            raise RpcError(f"bsc rpc {method} error: {detail}")
                    else:
                        return payload
        if attempt < retries:
            time.sleep(1.5 * (attempt + 1))

    raise RpcError(f"bsc rpc {method} failed: {last}")


def call(url: str, method: str, params: list, timeout: float, retries: int = 1) -> str:
    """Return the hex result of one read, retrying transport and node errors."""
    if method not in READ_METHODS:
        raise RpcError(f"refusing a non-read rpc method: {method}")

    payload = _rpc(url, method, params, timeout, retries)
    result = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(result, str) or not result.startswith("0x"):
        raise RpcError(f"bsc rpc {method} returned no hex result")
    return result


def logs(
    url: str,
    address: str,
    topics: list[str | None],
    from_block: int,
    to_block: int,
    timeout: float,
    retries: int = 1,
) -> list[dict]:
    """Return the event logs for one contract over a block range.

    Separate from call() because a log result is a list, not a hex string, and
    because every query here names a contract: public endpoints refuse a
    network-wide scan, and a named one is also the honest thing to ask for.
    """
    if "eth_getLogs" not in READ_METHODS:
        raise RpcError("refusing a non-read rpc method: eth_getLogs")

    params = [
        {
            "address": address,
            "fromBlock": hex(from_block),
            "toBlock": hex(to_block),
            "topics": topics,
        }
    ]
    payload = _rpc(url, "eth_getLogs", params, timeout, retries)
    result = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(result, list):
        raise RpcError("bsc rpc eth_getLogs returned no log list")
    return result
