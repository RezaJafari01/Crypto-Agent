"""Read-only JSON-RPC for BNB Smart Chain.

Only eth_getBalance and eth_call are ever sent: no key, no signature, no
transaction. Anything outside READ_METHODS is refused before a request is made.
"""

from __future__ import annotations

import os
import time

import requests

DEFAULT_RPC = "https://bsc-dataseed.binance.org"
USER_AGENT = "crypto-monitor/0.2 (read-only)"
READ_METHODS = frozenset(
    {"eth_getBalance", "eth_call", "eth_blockNumber", "eth_chainId", "eth_gasPrice"}
)


class RpcError(Exception):
    """A read that did not come back. Callers report it; they never fill the gap."""


def endpoint() -> str:
    return (os.environ.get("BSC_RPC_URL") or "").strip() or DEFAULT_RPC


def call(url: str, method: str, params: list, timeout: float, retries: int = 1) -> str:
    """Return the hex result of one read, retrying transport failures only."""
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
            raise RpcError(f"bsc rpc {method} error: {detail}")
        result = payload.get("result") if isinstance(payload, dict) else None
        if not isinstance(result, str) or not result.startswith("0x"):
            raise RpcError(f"bsc rpc {method} returned no hex result")
        return result

    raise RpcError(f"bsc rpc {method} failed: {type(last).__name__}: {last}")
