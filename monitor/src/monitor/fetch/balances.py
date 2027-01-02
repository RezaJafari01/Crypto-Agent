"""Read-only BNB / BEP-20 balances for the public address in config.yaml.

eth_getBalance and eth_call(balanceOf) are pure reads: no key, no signature, no
transaction. If any part of the read fails the whole fetch fails, because a
partial total would be an invented number.
"""

from __future__ import annotations

from ..config import Config
from .rpc import RpcError, call as _rpc, endpoints

BALANCE_OF = "0x70a08231"   # balanceOf(address)


class BalanceFetchError(Exception):
    """Raised when balances cannot be read. Callers must report, not guess."""


def fetch_balances(cfg: Config) -> dict[str, float]:
    wallet = cfg.wallet
    if not wallet.configured:
        raise BalanceFetchError(
            f"wallet '{wallet.label}' has no valid bsc address in config.yaml"
        )

    urls = endpoints(cfg)
    timeout = float(cfg.price_source["timeout_seconds"])
    retries = int(cfg.price_source["retries"])

    try:
        balances: dict[str, float] = {}
        wei = int(
            _rpc(urls, "eth_getBalance", [wallet.address, "latest"], timeout, retries), 16
        )
        balances["BNB"] = wei / 10**18

        padded = wallet.address[2:].lower().rjust(64, "0")
        for token in cfg.tokens:
            if not token.contract:
                continue
            raw = _rpc(
                urls,
                "eth_call",
                [{"to": token.contract, "data": BALANCE_OF + padded}, "latest"],
                timeout,
                retries,
            )
            balances[token.symbol] = int(raw, 16) / 10**token.decimals
    except RpcError as exc:
        raise BalanceFetchError(str(exc)) from exc

    return balances
