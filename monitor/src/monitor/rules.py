"""Five rules, no more: stablecoin off-peg, 24h portfolio move, failing balance
fetch, an LP position crossing its range boundary, and a pool's fee apr
collapsing under a position.

Each event explains what changed, the number with its source and timestamp, and
what it might mean. No advice, no predictions.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from .config import Config
from .fetch.lp import Position
from .fetch.poolstats import SOURCE as POOL_SOURCE, PoolStats
from .fetch.prices import Quote
from .store import Store, iso, parse_iso, utc_now

RULE_DEPEG = "stablecoin_depeg"
RULE_PORTFOLIO = "portfolio_move_24h"
RULE_BALANCE = "balance_fetch_failed"
RULE_RANGE = "lp_range"
RULE_APR = "lp_fee_apr_collapse"

PEG_BUCKET = 0.005      # re-alert only when the deviation worsens by 0.5%
PORTFOLIO_TOLERANCE = timedelta(hours=2)   # how far the "24h ago" sample may drift

APR_BASELINE_DAYS = 7          # window the pool's own fee apr baseline comes from
APR_MIN_BASELINE_READS = 24    # ~6h at 15-min polling before the baseline means anything
APR_TVL_STABLE = 0.05          # tvl move under this is "barely moved" in the message


@dataclass
class Event:
    rule: str
    severity: str            # critical | warn | digest
    fingerprint: str
    message: str


@dataclass
class Armed:
    rule: str
    armed: bool
    reason: str = ""


def _money(value: float) -> str:
    return f"${value:,.2f}"


def compact_usd(value: float) -> str:
    """A dollar figure short enough for one line, never rounded to a false zero."""
    if value >= 1_000_000:
        return f"${value / 1_000_000:,.2f}M"
    if value >= 1_000:
        return f"${value / 1_000:,.1f}K"
    return _money(value)


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    mid = len(ordered) // 2
    return ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2


def _pct(fraction: float, places: int = 2) -> str:
    return f"{fraction * 100:,.{places}f}%"


def _seen_recently(store: Store, fingerprint: str, cooldown_minutes: int) -> bool:
    """True if this exact condition was already recorded inside the cooldown.

    Keyed on the fingerprint, not the rule, so a worsening deviation (a new
    bucket) still gets through immediately while a repeat stays silent.
    """
    since = iso(parse_iso(utc_now()) - timedelta(minutes=cooldown_minutes))
    return any(row["fingerprint"] == fingerprint for row in store.alerts_since(since))


def _depeg_events(cfg: Config, store: Store, quotes: list[Quote]) -> list[Event]:
    th = cfg.thresholds
    events: list[Event] = []
    for quote in quotes:
        token = cfg.token(quote.symbol)
        if not token or not token.stable:
            continue

        deviation = quote.price - 1.0
        magnitude = abs(deviation)
        if magnitude < th.peg_warn:
            continue

        severe = magnitude >= th.peg_critical
        severity = "critical" if severe else "warn"
        bucket = int(magnitude / PEG_BUCKET)
        fingerprint = f"depeg:{quote.symbol}:{'critical' if severe else 'warn'}:{bucket}"

        # A severe print is never held back by the cooldown; an identical print
        # is never repeated inside it. Escalation changes the bucket, so it speaks.
        if _seen_recently(store, fingerprint, th.cooldown_minutes):
            continue

        label = "off peg" if severe else "drifting off peg"
        meaning = (
            "A stablecoin you hold, or price against, is trading away from $1.00. "
            "Check that redemptions and pool exits still work before moving anything."
            if severe
            else "A small move off $1.00. Most of these revert; a second, larger print is the thing to watch."
        )
        events.append(
            Event(
                rule=RULE_DEPEG,
                severity=severity,
                fingerprint=fingerprint,
                message=(
                    f"{quote.symbol} is {label}: ${quote.price:.4f}"
                    f"\nSource: {quote.source}, {quote.observed_at} "
                    f"({deviation * 100:+.2f}% from $1.00)"
                    f"\n{meaning}"
                ),
            )
        )
    return events


def portfolio_baseline(store: Store, at_now: str) -> tuple[Any | None, str]:
    """The 24h-ago total under the current basis, or (None, why there is none).

    The basis marker matters because the total changed meaning when LP value was
    added: an old wallet-only snapshot would look like a large jump, so history
    from before the marker is not comparable and is skipped until a day passes.
    """
    marker = store.latest_snapshot("basis_version", source="portfolio")
    cutoff = iso(parse_iso(at_now) - timedelta(hours=24))
    row = store.snapshot_at_or_before("total_value_usd", cutoff, source="portfolio")

    if row is None:
        return None, "needs 24h of stored portfolio history; none yet"
    if marker is not None and row["time"] < marker["time"]:
        return None, (
            "portfolio history restarted when lp value was added "
            f"({marker['time']}); needs 24h of new history"
        )

    # The comparison must be close enough to 24h to be worth calling a 24h move.
    drift = parse_iso(at_now) - parse_iso(row["time"])
    if drift > timedelta(hours=24) + PORTFOLIO_TOLERANCE:
        hours = drift.total_seconds() / 3600
        return None, f"the nearest older total is {hours:.1f}h old, too far from 24h"
    return row, ""


def _portfolio_events(
    cfg: Config, store: Store, current: tuple[float, str] | None
) -> tuple[list[Event], Armed]:
    rule = RULE_PORTFOLIO
    if current is None:
        return [], Armed(
            rule, False, "no complete portfolio total this run (wallet or lp was unavailable)"
        )

    value_now, at_now = current
    row, reason = portfolio_baseline(store, at_now)
    if row is None:
        return [], Armed(rule, False, reason)

    value_then = float(row["value"])
    if value_then <= 0:
        return [], Armed(rule, False, "the 24h-ago value is zero or missing")

    change = (value_now - value_then) / value_then
    if abs(change) < cfg.thresholds.portfolio_move_24h:
        return [], Armed(rule, True)

    direction = "up" if change > 0 else "down"
    fingerprint = f"portfolio:{direction}:{int(abs(change) * 100)}"
    return [
        Event(
            rule=rule,
            severity="critical",
            fingerprint=fingerprint,
            message=(
                f"Portfolio moved {change * 100:+.1f}% in 24h"
                f"\n{_money(value_then)} -> {_money(value_now)} "
                f"(wallet values at {row['time']} and {at_now})"
                f"\nA move this size is usually price, not a balance change. "
                f"Compare the per-token rows in `monitor status` before reading anything into it."
            ),
        )
    ], Armed(rule, True)


def _balance_events(cfg: Config, store: Store) -> tuple[list[Event], Armed]:
    rule = RULE_BALANCE
    source = f"wallet:{cfg.wallet.label}"
    failures = store.failures(source)
    needed = cfg.thresholds.balance_failures_to_alert
    if failures < needed:
        return [], Armed(rule, True)

    row = store.conn.execute(
        "SELECT last_error, updated_at FROM fetch_status WHERE source=?", (source,)
    ).fetchone()
    error = row["last_error"] if row else "unknown error"
    when = row["updated_at"] if row else utc_now()
    return [
        Event(
            rule=rule,
            severity="critical",
            fingerprint=f"balance_failed:{failures}",
            message=(
                f"Balance fetch failed {failures} times in a row"
                f"\nLast error at {when}: {error} (source: {source})"
                f"\nBalances are unknown right now, so anything that depends on them is not being checked."
            ),
        )
    ], Armed(rule, True)


def _range_events(cfg: Config, positions: list[Position]) -> list[Event]:
    """Speak only when a position crosses a boundary, not on every poll.

    The previous read is the state, so a position that has been out of range for
    a week stays quiet. Re-entry has to clear the band edge by lp_range_margin_ticks
    so a price oscillating on the boundary cannot produce a stream of alerts.
    """
    margin = cfg.thresholds.lp_range_margin_ticks
    events: list[Event] = []

    for pos in positions:
        if pos.was_in_range is None:
            continue  # first read only seeds the state: nothing has changed yet

        if pos.was_in_range:
            now_in = pos.in_range
        else:
            inner_low, inner_high = pos.tick_lower + margin, pos.tick_upper - margin
            if inner_low < inner_high:
                now_in = pos.in_range and inner_low < pos.tick < inner_high
            else:
                now_in = pos.in_range

        if now_in == pos.was_in_range:
            continue

        band = f"{pos.tick_lower}…{pos.tick_upper}"
        value = f", value {_money(pos.value_usd)}" if pos.value_usd is not None else ""
        if now_in:
            headline = f"LP #{pos.token_id} {pos.pair} is back inside its range"
            detail = f"tick {pos.tick} is inside the band {band} again (pool {pos.pool})"
            meaning = "The position earns fees again while the price stays in this band."
        else:
            side = "below" if pos.tick < pos.tick_lower else "above"
            headline = f"LP #{pos.token_id} {pos.pair} left its range"
            detail = f"tick {pos.tick} is {side} the band {band} (pool {pos.pool})"
            meaning = (
                "Outside its band the position stops earning fees and holds one of the "
                "two tokens instead of both. Worth checking whether the price moved for "
                "a reason before deciding anything."
            )

        events.append(
            Event(
                rule=RULE_RANGE,
                severity="digest",
                fingerprint=f"lp_range:{pos.token_id}:{'in' if now_in else 'out'}",
                message=(
                    f"{headline}\n{detail}, read {pos.observed_at}{value}\n{meaning}"
                ),
            )
        )
    return events


def _pool_history(store: Store, pool: str, key: str, at_now: str) -> list[float]:
    """A pool's stored reads for one figure, oldest first, inside the baseline window."""
    since = iso(parse_iso(at_now) - timedelta(days=APR_BASELINE_DAYS))
    rows = store.conn.execute(
        "SELECT value FROM snapshots WHERE source=? AND key=? AND time>=? ORDER BY time",
        (f"pools:{pool}", key, since),
    )
    return [float(row["value"]) for row in rows]


def apr_warmup_reads(cfg: Config) -> int:
    """Stored reads a pool needs before its median and its hold can both be met."""
    hold = max(1, cfg.thresholds.lp_apr_hold_reads)
    return max(APR_MIN_BASELINE_READS, hold + 1)


def apr_status(cfg: Config, store: Store) -> Armed:
    """Whether the apr rule has what it needs, judged from stored data alone.

    `monitor status` has no fresh figure to compare, so it reports the same
    warm-up the rule waits on instead of calling itself armed off any row.
    """
    rule = RULE_APR
    failures = store.failures(POOL_SOURCE)
    if failures:
        return Armed(rule, False, f"pool figures failed {failures}x in a row")

    since = iso(parse_iso(utc_now()) - timedelta(days=APR_BASELINE_DAYS))
    rows = store.conn.execute(
        "SELECT source, COUNT(*) AS n FROM snapshots"
        " WHERE source LIKE 'pools:%' AND key='fee_apr' AND time>=?"
        " GROUP BY source ORDER BY n",
        (since,),
    ).fetchall()
    if not rows:
        return Armed(rule, False, "no pool figures stored yet")

    need = apr_warmup_reads(cfg)
    short = next((row for row in rows if row["n"] < need), None)
    if short is not None:
        return Armed(
            rule, False, f"{short['source']}: {short['n']} read(s) stored, needs {need}"
        )
    return Armed(rule, True)


def _apr_events(
    cfg: Config,
    store: Store,
    positions: list[Position],
    pool_stats: dict[str, PoolStats] | None,
) -> tuple[list[Event], Armed]:
    """Speak when a pool's fee apr has fallen and stayed fallen.

    Two stored figures decide it: `fee_apr`, against the pool's own 7-day median,
    and `tvl_usd`, which says whether the drop is fee income leaving or liquidity
    arriving. Both the relative and the absolute condition must hold, so the line
    is the lower of "half the median" and "half a point below it": a pool with a
    tiny apr cannot shout over a rounding step, and a large one still needs a
    real loss rather than a tenth of a point.

    A collapse is a crossing, not a level: the read before the held run has to
    have been above the line. A pool that stays slow for a week says so once.
    """
    rule = RULE_APR
    if not positions:
        return [], Armed(rule, False, "no lp position state this run")
    if not pool_stats:
        return [], Armed(rule, False, "pool figures unavailable this run")

    th = cfg.thresholds
    hold = max(1, th.lp_apr_hold_reads)
    need = apr_warmup_reads(cfg)
    at_now = utc_now()
    by_pool: dict[str, Position] = {}
    for pos in positions:
        by_pool.setdefault(pos.pool.lower(), pos)

    events: list[Event] = []
    waiting: list[str] = []
    compared = 0
    for pool, pos in by_pool.items():
        fresh = pool_stats.get(pool)
        if fresh is None:
            waiting.append(f"{pos.pair}: no fresh figure")
            continue

        # This poll's figure is the newest read, whatever the store happens to
        # hold, so a stored value is never judged against a different fresh one.
        reads = _pool_history(store, pool, "fee_apr", at_now)
        series = reads[:-1] + [fresh.fee_apr]
        if len(series) < need:
            waiting.append(f"{pos.pair}: {len(reads)} pool read(s) stored, needs {need}")
            continue

        baseline = _median(series)
        # Both conditions must hold, so the line is the lower of the two.
        line = min(baseline * (1 - th.lp_apr_drop_fraction), baseline - th.lp_apr_drop_points)

        compared += 1
        held = series[-hold:]
        if series[-hold - 1] < line or any(value >= line for value in held):
            continue

        tvls = _pool_history(store, pool, "tvl_usd", at_now)
        tvl_then = _median(tvls) if tvls else None
        tvl_now = fresh.tvl_usd
        income_gap = max(0.0, tvl_now * (baseline - fresh.fee_apr))
        if tvl_then and abs(tvl_now - tvl_then) / tvl_then <= APR_TVL_STABLE:
            pooled = (
                f"Liquidity in the pool is about where it was "
                f"({compact_usd(tvl_then)} median), so the drop comes from fees paid in, "
                f"not from the pool changing size."
            )
        elif tvl_then and tvl_now > tvl_then:
            pooled = (
                f"Liquidity grew from {compact_usd(tvl_then)} while the fee apr fell: "
                f"fees are being spread over more capital."
            )
        elif tvl_then:
            pooled = (
                f"Liquidity also fell, from {compact_usd(tvl_then)}, so part of the drop "
                f"is the pool getting smaller."
            )
        else:
            pooled = "No tvl history is stored, so this run cannot say which side moved."

        events.append(
            Event(
                rule=rule,
                severity="digest",
                fingerprint=f"lp_apr:{pool}",
                message=(
                    f"{pos.pair} pool fee apr collapsed to {_pct(fresh.fee_apr)}"
                    f" from a 7-day median of {_pct(baseline)}\n"
                    f"Pool {pool}, tvl {compact_usd(tvl_now)}"
                    + (f" against a 7-day median of {compact_usd(tvl_then)}" if tvl_then else "")
                    + f", read {at_now}. Below {_pct(line)} on {hold} consecutive reads.\n"
                    f"At the current tvl that is about {compact_usd(income_gap)} a year of"
                    f" fee income less than the median rate implied (tvl × fee apr). {pooled}\n"
                    f"The fee apr is the pool's own 24h figure and says nothing about the"
                    f" price of either token; the position keeps earning at whatever rate"
                    f" the pool charges while the price stays in its band."
                ),
            )
        )

    reason = "; ".join(waiting)
    if not compared:
        return events, Armed(rule, False, reason or "no pool figure to compare this run")
    return events, Armed(rule, True, reason)


def evaluate(
    cfg: Config,
    store: Store,
    quotes: list[Quote],
    portfolio: tuple[float, str] | None,
    positions: list[Position] | tuple[()] = (),
    pool_stats: dict[str, PoolStats] | None = None,
) -> tuple[list[Event], list[Armed]]:
    events: list[Event] = []

    if quotes:
        events.extend(_depeg_events(cfg, store, quotes))
    depeg_state = Armed(RULE_DEPEG, bool(quotes), "" if quotes else "no price source this run")

    portfolio_events, portfolio_state = _portfolio_events(cfg, store, portfolio)
    events.extend(portfolio_events)

    balance_events, balance_state = _balance_events(cfg, store)
    events.extend(balance_events)

    events.extend(_range_events(cfg, list(positions)))
    range_state = (
        Armed(RULE_RANGE, True) if positions
        else Armed(RULE_RANGE, False, "no lp position state this run")
    )

    apr_events, apr_state = _apr_events(cfg, store, list(positions), pool_stats)
    events.extend(apr_events)

    return events, [depeg_state, portfolio_state, balance_state, range_state, apr_state]
