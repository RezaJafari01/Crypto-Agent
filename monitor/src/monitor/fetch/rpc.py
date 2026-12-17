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


def call(url: str, method: str, params: list, timeout: float, retries: int = 1) -> str:
    """Return the hex result of one read, retrying transport and node errors."""
    if method not in READ_METHODS:
        raise RpcError(f"refusing a non-read rpc method: {method}")

    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    last: Exception | None = None

    for attempt in range(retries + 1):
        try:
            resp = requests.post(
                url, json=body, timeout=timeout, headers={"User-Agent": USER_AGENT}
            )
            resp.raise_for_status()
            payload = resp.json()
        except Exception as exc:  # noqa: BLE001 - any transport or parse failure is a missing read
            last = exc
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
            continue

        if isinstance(payload, dict) and payload.get("error"):
            detail = payload["error"].get("message") or payload["error"]
            if attempt < retries and _retryable(str(detail)):
                last = RpcError(f"bsc rpc {method} error: {detail}")
                time.sleep(1.5 * (attempt + 1))
                continue
            raise RpcError(f"bsc rpc {method} error: {detail}")
        result = payload.get("result") if isinstance(payload, dict) else None
        if not isinstance(result, str) or not result.startswith("0x"):
            raise RpcError(f"bsc rpc {method} returned no hex result")
        return result

    raise RpcError(f"bsc rpc {method} failed: {type(last).__name__}: {last}")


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

    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "eth_getLogs",
        "params": [
            {
                "address": address,
                "fromBlock": hex(from_block),
                "toBlock": hex(to_block),
                "topics": topics,
            }
        ],
    }
    last: Exception | None = None

    for attempt in range(retries + 1):
        try:
            resp = requests.post(
                url, json=body, timeout=timeout, headers={"User-Agent": USER_AGENT}
            )
            resp.raise_for_status()
            payload = resp.json()
        except Exception as exc:  # noqa: BLE001 - any transport or parse failure is a missing read
            last = exc
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
            continue

        if isinstance(payload, dict) and payload.get("error"):
            detail = payload["error"].get("message") or payload["error"]
            if attempt < retries and _retryable(str(detail)):
                last = RpcError(f"bsc rpc eth_getLogs error: {detail}")
                time.sleep(1.5 * (attempt + 1))
                continue
            raise RpcError(f"bsc rpc eth_getLogs error: {detail}")
        result = payload.get("result") if isinstance(payload, dict) else None
        if not isinstance(result, list):
            raise RpcError("bsc rpc eth_getLogs returned no log list")
        return result

    raise RpcError(f"bsc rpc eth_getLogs failed: {type(last).__name__}: {last}")
