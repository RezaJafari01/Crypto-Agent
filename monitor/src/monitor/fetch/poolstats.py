"""Fee APR, 24h volume and TVL per PancakeSwap v3 pool.

PancakeSwap's own explorer API: the same three numbers the pool page shows,
public and unauthenticated. One call per distinct pair, then the row is picked
by pool address, because a pair can have several v3 pools and only one of them
is where the position lives.

A failure raises or returns an issue: a missing figure is never filled with an
older one.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

import requests

from .. import __version__
from ..config import Config
from .lp import Position

SOURCE = "pancakeswap_pools"
API = "https://explorer.pancakeswap.com/api/cached/pools/list/pair"
USER_AGENT = f"crypto-monitor/{__version__} (read-only)"


class PoolStatsError(Exception):
    """Raised when no pool figure could be read. Never swallowed into a number."""


@dataclass
class PoolStats:
    tvl_usd: float
    volume_usd_24h: float
    fee_apr: float             # fraction: 0.0156 is 1.56% a year


def _number(row: dict, key: str) -> float:
    """One figure from a row; a missing, unparseable or negative one raises."""
    value = float(row[key])
    if not value >= 0:          # also rejects nan
        raise ValueError(f"{key} is {row[key]!r}")
    return value


def _rows(cfg: Config, address0: str, address1: str, pair: str) -> list[dict]:
    url = f"{API}/{address0.lower()}/{address1.lower()}"
    params = {"chains": "bsc", "protocols": "v3", "orderBy": "tvlUSD"}
    timeout = float(cfg.price_source["timeout_seconds"])
    retries = int(cfg.price_source["retries"])
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}

    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            resp = requests.get(url, params=params, timeout=timeout, headers=headers)
            resp.raise_for_status()
            payload = resp.json()
        except Exception as exc:  # noqa: BLE001 - a transport failure is a missing read
            last = exc
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
            continue

        rows = payload.get("rows") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            raise PoolStatsError(f"{pair}: response has no 'rows' list")
        return rows

    raise PoolStatsError(
        f"{pair} unreachable after {retries + 1} attempts: {type(last).__name__}: {last}"
    )


def fetch_pool_stats(
    cfg: Config, positions: list[Position]
) -> tuple[dict[str, PoolStats], list[str]]:
    """Return ({pool address: stats}, issues). Raises PoolStatsError if nothing read."""
    if not positions:
        return {}, []

    contracts = {t.symbol.upper(): t.contract.lower() for t in cfg.tokens if t.contract}
    by_pair: dict[str, list[Position]] = {}
    for pos in positions:
        by_pair.setdefault(pos.pair.upper(), []).append(pos)

    stats: dict[str, PoolStats] = {}
    issues: list[str] = []

    for pair, group in by_pair.items():
        names = [part.strip() for part in pair.split("/")]
        missing = [name for name in names if name not in contracts]
        if len(names) != 2 or missing:
            issues.append(
                f"{pair}: no contract in config tokens for {', '.join(missing) or pair}"
            )
            continue

        try:
            rows = _rows(cfg, contracts[names[0]], contracts[names[1]], pair)
        except PoolStatsError as exc:
            issues.append(str(exc))
            continue

        by_pool = {str(row.get("id", "")).lower(): row for row in rows}
        for pos in group:
            row = by_pool.get(pos.pool.lower())
            if row is None:
                issues.append(f"{pair} pool {pos.pool} is not in the pools api")
                continue
            try:
                stats[pos.pool.lower()] = PoolStats(
                    tvl_usd=_number(row, "tvlUSD"),
                    volume_usd_24h=_number(row, "volumeUSD24h"),
                    fee_apr=_number(row, "apr24h"),
                )
            except (KeyError, TypeError, ValueError) as exc:
                issues.append(f"{pair} pool {pos.pool}: malformed row ({exc})")

    if not stats:
        raise PoolStatsError("; ".join(issues) or "the pools api returned nothing")
    return stats, issues
