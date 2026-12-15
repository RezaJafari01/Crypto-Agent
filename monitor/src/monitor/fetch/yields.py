"""Supply APY per venue, and the 3-month Treasury bill as the "do nothing" rate.

Two public sources, no key. DefiLlama's per-pool chart gives one row a day for a
venue, which is the history the 30-day average, the 7-day trend and the "better
venue" rule stand on. FRED's DTB3 series is the 3-month bill's secondary-market
yield, published every business day.

A figure that cannot be read is reported unavailable. Nothing here carries an
older number forward as if it were current.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import requests

from .. import __version__
from ..config import Config
from ..store import Store, iso, parse_iso, utc_now

SOURCE = "defillama_yields"
TB_SOURCE = "fred"
CHART = "https://yields.llama.fi/chart/{}"
USER_AGENT = f"crypto-monitor/{__version__} (read-only)"

YIELD_REFRESH_HOURS = 4     # the underlying series is daily; four reads a day is plenty
TBILL_REFRESH_HOURS = 12


class YieldFetchError(Exception):
    """Raised when a venue's rate could not be read. Callers report it, never guess."""


@dataclass
class YieldRead:
    name: str
    apy: float              # fraction: 0.038 is 3.8% a year
    tvl_usd: float
    observed_at: str        # provider timestamp
    stable: bool
    held: bool


def _iso(raw: str) -> str:
    return (
        datetime.fromisoformat(raw.replace("Z", "+00:00"))
        .astimezone(timezone.utc)
        .strftime("%Y-%m-%dT%H:%M:%SZ")
    )


def _get(cfg: Config, url: str) -> requests.Response:
    timeout = float(cfg.price_source["timeout_seconds"])
    retries = int(cfg.price_source["retries"])
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json, text/csv"}
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            resp = requests.get(url, timeout=timeout, headers=headers)
            resp.raise_for_status()
            return resp
        except Exception as exc:  # noqa: BLE001 - a transport failure is a missing read
            last = exc
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
    raise YieldFetchError(
        f"{url} unreachable after {retries + 1} attempts: {type(last).__name__}: {last}"
    )


def _chart(cfg: Config, pool_id: str, name: str) -> list[tuple[str, float, float]]:
    """(time, apy fraction, tvl) for one pool, oldest first. Missing rows skipped."""
    resp = _get(cfg, CHART.format(pool_id))
    try:
        rows = resp.json()["data"]
    except (ValueError, KeyError, TypeError) as exc:
        raise YieldFetchError(f"{name}: chart response has no data list ({exc})") from None

    series: list[tuple[str, float, float]] = []
    for row in rows:
        apy = row.get("apy")
        tvl = row.get("tvlUsd")
        if apy is None or tvl is None:
            continue
        try:
            series.append((_iso(str(row["timestamp"])), float(apy) / 100, float(tvl)))
        except (KeyError, TypeError, ValueError):
            continue
    if not series:
        raise YieldFetchError(f"{name}: chart returned no usable row")
    return series


def _insert(store: Store, name: str, series: list[tuple[str, float, float]]) -> None:
    for stamp, apy, tvl in series:
        store.record_snapshot(f"yields:{name}", "apy", apy, "RATIO", stamp)
        store.record_snapshot(f"yields:{name}", "tvl_usd", tvl, "USD", stamp)


def _stored_age(store: Store, name: str) -> float | None:
    row = store.latest_snapshot("apy", source=f"yields:{name}")
    if row is None:
        return None
    return (datetime.now(timezone.utc) - parse_iso(row["time"])).total_seconds() / 3600


def fetch_yields(
    store: Store, cfg: Config, force: bool = False
) -> tuple[dict[str, YieldRead], list[str]]:
    """This run's rate per venue, reading the network only when the stored read is old.

    Four reads a day is enough for a daily series, so a poll inside that window
    reuses the stored row rather than asking the API again.
    """
    reads: dict[str, YieldRead] = {}
    issues: list[str] = []
    stamp = utc_now()

    for venue in cfg.yield_venues:
        age = _stored_age(store, venue.name)
        try:
            if force or age is None or age >= YIELD_REFRESH_HOURS:
                series = _chart(cfg, venue.pool_id, venue.name)
                last_stored = store.latest_snapshot("apy", source=f"yields:{venue.name}")
                fresh = [row for row in series if last_stored is None or row[0] > last_stored["time"]]
                _insert(store, venue.name, fresh or series[-1:])
                stamp_row = series[-1]
            else:
                row = store.latest_snapshot("apy", source=f"yields:{venue.name}")
                tvl = store.latest_snapshot("tvl_usd", source=f"yields:{venue.name}")
                if row is None or tvl is None:
                    raise YieldFetchError(f"{venue.name}: stored read is incomplete")
                stamp_row = (row["time"], float(row["value"]), float(tvl["value"]))
        except YieldFetchError as exc:
            issues.append(str(exc))
            continue

        reads[venue.name] = YieldRead(
            name=venue.name,
            apy=stamp_row[1],
            tvl_usd=stamp_row[2],
            observed_at=stamp_row[0],
            stable=venue.stable,
            held=venue.held,
        )

    if cfg.yield_venues and not reads:
        raise YieldFetchError("; ".join(issues) or "no venue could be read")
    return reads, issues


TBILL_FALLBACK_URL = "https://yieldwatch.io/api/rates/latest.json"


def _tbill_rows_fred(cfg: Config) -> list[tuple[str, float]]:
    """The DTB3 series as (date, fraction), oldest first, only days with a value."""
    resp = _get(cfg, cfg.tbill_url)
    lines = resp.text.splitlines()
    if not lines or "," not in lines[0]:
        raise YieldFetchError("t-bill response is not a csv")

    rows: list[tuple[str, float]] = []
    for line in lines[1:]:
        parts = line.split(",")
        if len(parts) < 2:
            continue
        try:
            rows.append((parts[0].strip(), float(parts[1]) / 100))
        except ValueError:
            continue        # FRED writes "." for a market holiday
    if not rows:
        raise YieldFetchError("t-bill response has no numeric row")
    return rows


def _tbill_rows_yieldwatch(cfg: Config) -> list[tuple[str, float]]:
    """Fallback: latest 3-month bill rate from yieldwatch.io (percent -> fraction)."""
    resp = _get(cfg, TBILL_FALLBACK_URL)
    try:
        payload = resp.json()
    except ValueError as exc:
        raise YieldFetchError(f"t-bill fallback response is not json ({exc})") from None
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise YieldFetchError("t-bill fallback response has no data object")
    date = data.get("date")
    rates = data.get("rates")
    if not date or not isinstance(rates, list):
        raise YieldFetchError("t-bill fallback response has no date/rates")
    for entry in rates:
        if isinstance(entry, dict) and entry.get("maturity") == "3MO":
            try:
                return [(str(date), float(entry["rate"]) / 100)]
            except (TypeError, ValueError) as exc:
                raise YieldFetchError(f"t-bill fallback rate is not numeric ({exc})") from None
    raise YieldFetchError("t-bill fallback response has no 3MO rate")


def _tbill_rows(cfg: Config) -> list[tuple[str, float]]:
    """The 3-month bill as (date, fraction) rows, oldest first.

    The sources are tried in the order `yields.tbill_sources` names, so the one
    that answers from this network is asked first. FRED answers from a home
    connection and returns nothing from a GitHub runner, where asking it first
    cost every refresh its full timeout before the fallback ran.
    """
    reasons: list[str] = []
    for name in cfg.tbill_sources:
        read = _tbill_rows_fred if name == "fred" else _tbill_rows_yieldwatch
        try:
            return read(cfg)
        except YieldFetchError as exc:
            reasons.append(f"{name}: {exc}")
    raise YieldFetchError("; ".join(reasons) or "no t-bill source is configured")


def latest_tbill(cfg: Config) -> tuple[str, str, float]:
    """Read the newest 3-month bill value. Returns (source, date, fraction).

    Reads only: no store is opened or written. The live check asks this
    question so a source that changes its reply is seen before a poll needs it.
    """
    reasons: list[str] = []
    for name in cfg.tbill_sources:
        read = _tbill_rows_fred if name == "fred" else _tbill_rows_yieldwatch
        try:
            rows = read(cfg)
        except YieldFetchError as exc:
            reasons.append(f"{name}: {exc}")
            continue
        day, rate = rows[-1]
        return name, day, rate
    raise YieldFetchError("; ".join(reasons) or "no t-bill source is configured")


def _tbill_last_success(store: Store) -> datetime | None:
    """When FRED was last read, or None if it never was.

    The age is taken from the read, not from the date inside the series: DTB3 is
    daily and lags a business day, so on a Monday the newest value is Friday's
    and a value-based age would call it stale all weekend.
    """
    for row in store.fetch_status():
        if row["source"] == f"{TB_SOURCE}:DTB3" and row["last_success"]:
            return parse_iso(row["last_success"])
    return None


def fetch_tbill(
    store: Store, cfg: Config, force: bool = False
) -> tuple[tuple[float, str] | None, str | None]:
    """The latest 3-month bill yield as (fraction, date), or (None, why not).

    A successful read is reused for TBILL_REFRESH_HOURS. The poll runs every 15
    minutes, so without the gate it asked FRED 96 times a day for a daily
    series, and a slow FRED cost every one of those polls its timeout.
    """
    source = f"{TB_SOURCE}:DTB3"
    last = _tbill_last_success(store)
    fresh = last is not None and (
        datetime.now(timezone.utc) - last
    ).total_seconds() / 3600 < TBILL_REFRESH_HOURS

    if force or not fresh:
        try:
            rows = _tbill_rows(cfg)
        except YieldFetchError as exc:
            return None, str(exc)
        for day, rate in rows[-5:]:
            # The series is daily; a date at midnight UTC is the read's own stamp.
            store.record_snapshot(source, "tbill_3m", rate, "RATIO", f"{day}T00:00:00Z")
        store.mark_success(source)

    row = store.latest_snapshot("tbill_3m", source=source)
    if row is None:
        return None, "no t-bill value stored"
    return float(row["value"]), row["time"]


def stored_reads(cfg: Config, store: Store) -> dict[str, YieldRead]:
    """The latest stored rate per configured venue, for status and rule state."""
    reads: dict[str, YieldRead] = {}
    for venue in cfg.yield_venues:
        row = store.latest_snapshot("apy", source=f"yields:{venue.name}")
        if row is None:
            continue
        tvl = store.latest_snapshot("tvl_usd", source=f"yields:{venue.name}")
        reads[venue.name] = YieldRead(
            name=venue.name,
            apy=float(row["value"]),
            tvl_usd=float(tvl["value"]) if tvl else 0.0,
            observed_at=row["time"],
            stable=venue.stable,
            held=venue.held,
        )
    return reads


def stored_tbill(store: Store) -> tuple[float, str] | None:
    row = store.latest_snapshot("tbill_3m", source=f"{TB_SOURCE}:DTB3")
    return (float(row["value"]), row["time"]) if row else None


def backfill(cfg: Config, days: int = 90) -> tuple[int, int, list[str]]:
    """Write each venue's daily rate history, and the bill's, into the store.

    This is what makes the averages and trends meaningful on the first run
    instead of after a month of polling.
    """
    with Store(cfg.db_path) as store:
        issues: list[str] = []
        written = 0
        cutoff = iso(parse_iso(utc_now()) - timedelta(days=days))
        for venue in cfg.yield_venues:
            try:
                series = _chart(cfg, venue.pool_id, venue.name)
            except YieldFetchError as exc:
                issues.append(str(exc))
                continue
            chosen = [row for row in series if row[0] >= cutoff] or series[-1:]
            _insert(store, venue.name, chosen)
            written += len(chosen)

        bills = 0
        try:
            rows = _tbill_rows(cfg)
        except YieldFetchError as exc:
            issues.append(str(exc))
            rows = []
        cutoff_day = cutoff[:10]
        for day, rate in rows:
            if day >= cutoff_day:
                store.record_snapshot(
                    f"{TB_SOURCE}:DTB3", "tbill_3m", rate, "RATIO", f"{day}T00:00:00Z"
                )
                bills += 1
        return written, bills, issues
