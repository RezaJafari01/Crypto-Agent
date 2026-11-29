"""USD prices from DefiLlama's free public coins endpoint.

One source, no API key. Every quote carries the provider's own timestamp so the
store never has to pretend a number is fresher than it is.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

import requests

from ..config import Config
from ..store import iso

SOURCE = "defillama"
USER_AGENT = "crypto-monitor/0.2 (read-only)"


class PriceFetchError(Exception):
    """Raised when the source cannot be read. Never swallowed into a value."""


@dataclass
class Quote:
    symbol: str
    price: float
    observed_at: str          # provider timestamp, UTC ISO8601
    confidence: float | None = None
    source: str = SOURCE


def fetch_prices(cfg: Config) -> tuple[list[Quote], list[str]]:
    """Return (quotes, missing_symbols). Raises PriceFetchError on total failure."""
    by_id = {t.price_id: t.symbol for t in cfg.tokens}
    src = cfg.price_source
    url = str(src["url"]).rstrip("/") + "/" + ",".join(by_id)
    retries = int(src["retries"])
    timeout = float(src["timeout_seconds"])

    payload: dict | None = None
    last_error: Exception | None = None
    for attempt in range(retries + 1):
        try:
            resp = requests.get(
                url, timeout=timeout, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
            )
            resp.raise_for_status()
            payload = resp.json()
            break
        except Exception as exc:  # noqa: BLE001 - any transport/parse failure is a failed fetch
            last_error = exc
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))

    if payload is None:
        raise PriceFetchError(
            f"{SOURCE} unreachable after {retries + 1} attempts: "
            f"{type(last_error).__name__}: {last_error}"
        )

    coins = payload.get("coins")
    if not isinstance(coins, dict):
        raise PriceFetchError(f"{SOURCE} returned no 'coins' object")

    quotes: list[Quote] = []
    missing: list[str] = []
    for price_id, symbol in by_id.items():
        row = coins.get(price_id)
        try:
            price = float(row["price"]) if row else 0.0
        except (TypeError, ValueError, KeyError):
            price = 0.0
        if price <= 0:
            missing.append(symbol)
            continue
        ts = row.get("timestamp") if row else None
        quotes.append(
            Quote(
                symbol=symbol,
                price=price,
                observed_at=iso(ts) if ts else iso(time.time()),
                confidence=row.get("confidence") if row else None,
            )
        )

    if not quotes:
        raise PriceFetchError(f"{SOURCE} returned no usable prices for {len(by_id)} tokens")
    return quotes, missing
