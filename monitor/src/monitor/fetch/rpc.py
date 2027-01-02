"""Read-only JSON-RPC for BNB Smart Chain.

Only eth_getBalance, eth_call, block-number reads and eth_getLogs are ever sent:
no key, no signature, no transaction. Anything outside READ_METHODS is refused
before a request is made.

An endpoint can be one URL or an ordered list. With a list, a dead or overloaded
endpoint hands the read to the next one, and the endpoint that answered is
remembered for later reads in the same process. Failure text never includes a
URL, because a keyed endpoint keeps its key in the path.
"""

from __future__ import annotations

import os
import time
from collections.abc import Sequence

import requests

from ..config import DEFAULT_RPC_URLS

DEFAULT_RPC = DEFAULT_RPC_URLS[0]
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

    def __init__(self, message: str, *, try_next: bool = True):
        super().__init__(message)
        # A bad query (for example an invalid address) will fail on every
        # endpoint, so failover stops instead of asking the rest of the list.
        self.try_next = try_next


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

# The last endpoint that answered for a URL list, so the next read goes there
# first. In memory only; a keyed URL is never printed or stored.
_preferred: dict[tuple[str, ...], str] = {}


def reset_preferred() -> None:
    """Forget which endpoints answered (tests start from a clean order)."""
    _preferred.clear()


def _retryable(detail: str) -> bool:
    low = detail.lower()
    return any(marker in low for marker in RETRYABLE_ERRORS)


def endpoints(cfg=None) -> list[str]:
    """The ordered BSC endpoints, with any environment URL first.

    Config loads the full list, including environment overrides. The no-config
    form remains for callers that only need the default public list.
    """
    if cfg is not None:
        configured = [str(url).strip() for url in (getattr(cfg, "rpc_urls", ()) or ())]
        configured = [url for url in configured if url]
        if configured:
            return configured
    urls: list[str] = []
    single = (os.environ.get("BSC_RPC_URL") or "").strip()
    if single:
        urls.append(single)
    for part in (os.environ.get("BSC_RPC_URLS") or "").split(","):
        candidate = part.strip()
        if candidate and candidate not in urls:
            urls.append(candidate)
    for url in DEFAULT_RPC_URLS:
        if url not in urls:
            urls.append(url)
    return urls


def endpoint() -> str:
    return endpoints()[0]


def _rpc_one(
    url: str,
    method: str,
    params: list,
    timeout: float,
    retries: int,
    *,
    retry_transport: bool = True,
):
    """Send one read to one endpoint, retrying node and (optionally) transport errors.

    Failure text never includes the endpoint URL. requests puts the URL in its
    exception messages, and a keyed endpoint keeps its key there; this text is
    printed to the poll log and stored in the state database.
    """
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    last = "no attempt"

    for attempt in range(retries + 1):
        can_retry = retry_transport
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
                        if _retryable(str(detail)):
                            last = f"bsc rpc {method} error: {detail}"
                            can_retry = True
                        else:
                            raise RpcError(
                                f"bsc rpc {method} error: {detail}", try_next=False
                            )
                    else:
                        return payload
        if attempt < retries and can_retry:
            time.sleep(1.5 * (attempt + 1))
        else:
            break

    raise RpcError(f"bsc rpc {method} failed: {last}")


def _rpc(urls: str | Sequence[str], method: str, params: list, timeout: float,
         retries: int):
    """Send one read, moving down the endpoint list on a dead or overloaded node."""
    if isinstance(urls, str):
        return _rpc_one(urls, method, params, timeout, retries)
    ordered: list[str] = []
    for candidate in urls:
        url = str(candidate).strip()
        if url and url not in ordered:
            ordered.append(url)
    if not ordered:
        raise RpcError(f"bsc rpc {method} failed: no endpoint is configured")
    if len(ordered) == 1:
        return _rpc_one(ordered[0], method, params, timeout, retries)

    key = tuple(ordered)
    preferred = _preferred.get(key)
    if preferred in ordered:
        ordered = [preferred] + [url for url in ordered if url != preferred]

    failures: list[str] = []
    for url in ordered:
        try:
            # A transport or HTTP failure moves straight to the next endpoint;
            # retries stay for node answers such as pruned history.
            payload = _rpc_one(
                url, method, params, timeout, retries, retry_transport=False
            )
        except RpcError as exc:
            if not exc.try_next:
                raise
            failures.append(str(exc))
            continue
        _preferred[key] = url
        return payload

    detail = failures[-1] if failures else "no attempt"
    raise RpcError(f"{detail} (all {len(ordered)} endpoints failed)")


def call(
    urls: str | Sequence[str],
    method: str,
    params: list,
    timeout: float,
    retries: int = 1,
) -> str:
    """Return the hex result of one read, retrying transport and node errors."""
    if method not in READ_METHODS:
        raise RpcError(f"refusing a non-read rpc method: {method}")

    payload = _rpc(urls, method, params, timeout, retries)
    result = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(result, str) or not result.startswith("0x"):
        raise RpcError(f"bsc rpc {method} returned no hex result")
    return result


def logs(
    urls: str | Sequence[str],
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
    payload = _rpc(urls, "eth_getLogs", params, timeout, retries)
    result = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(result, list):
        raise RpcError("bsc rpc eth_getLogs returned no log list")
    return result
