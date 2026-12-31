"""Eight rules, no more: stablecoin off-peg, 24h portfolio move, failing balance
fetch, an LP position approaching or crossing its range boundary, a pool's fee apr collapsing
under a position, a pool's tvl dropping, a pool's own price drifting from the
market spot price, and a watchlist price level crossing.

Each event explains what changed, the number with its source and timestamp, and
what it might mean. No advice, no predictions.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from .config import Config
from .fetch.gas import SOURCE as GAS_SOURCE, GasRead
from .fetch.lp import Position, band_distance, band_zone
from .fetch.poolstats import SOURCE as POOL_SOURCE, PoolStats
from .fetch.prices import Quote
from .fetch.wallet_events import (
    SOURCE as WALLET_EVENTS_SOURCE,
    Approval,
    PositionApproval,
    PositionMove,
    TokenTransfer,
)
from .fetch.yields import TB_SOURCE, YieldRead
from .store import Store, iso, parse_iso, utc_now

RULE_DEPEG = "stablecoin_depeg"
RULE_PORTFOLIO = "portfolio_move_24h"
RULE_BALANCE = "balance_fetch_failed"
RULE_RANGE = "lp_range"
RULE_RANGE_NEAR = "lp_range_near"
RULE_APR = "lp_fee_apr_collapse"
RULE_TVL = "pool_tvl_drop_24h"
RULE_POOL_PRICE = "pool_price_deviation"
RULE_WATCHLIST = "watchlist_level"
RULE_YIELD_DROP = "yield_drop_30d"
RULE_YIELD_SUSPICIOUS = "yield_suspicious_apy"
RULE_BETTER_VENUE = "better_venue_7d"
RULE_BELOW_TBILL = "yield_below_tbill"
RULE_GAS = "gas_cost_share"
RULE_APPROVAL = "new_token_approval"
RULE_POSITION_MOVED = "lp_position_moved"
RULE_LP_APPROVAL = "lp_position_approval"
RULE_LP_VALUE_DROP = "lp_value_drop_24h"
RULE_WALLET_BALANCE_DROP = "wallet_balance_drop"
RULE_TOKEN_TRANSFER = "wallet_token_transfer"
RULE_DEGRADED = "monitor_degraded"
# The poll's own markers live under this source; the digest's staleness check
# skips it, so a marker here is never mistaken for a fetched reading.
POLL_MARKER_SOURCE = "poll"

YIELD_AVG_DAYS = 30          # the window a venue's own average comes from
YIELD_AVG_MIN_DAYS = 20      # daily reads before that average means anything
YIELD_TREND_DAYS = 7         # "for seven straight days"
SUSPICIOUS_BUCKET = 0.05     # re-alert on a stablecoin rate only on a 5-point step

GAS_BUCKET = 0.001      # re-alert only when the cost share steps by 0.1 point
PEG_BUCKET = 0.005      # re-alert only when the deviation worsens by 0.5%
PORTFOLIO_TOLERANCE = timedelta(hours=2)   # how far the "24h ago" sample may drift
TVL_TOLERANCE = timedelta(hours=2)         # same, for a pool's 24h-ago tvl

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


def _cost(value: float) -> str:
    """A fee: never rounded into a false zero just because it is below a cent."""
    return f"${value:,.4f}" if 0 < value < 0.01 else _money(value)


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


def _clock(timestamp: str) -> str:
    """The time of day from a stored ISO timestamp, for a one-line message."""
    return f"{timestamp[11:16]}Z" if len(timestamp) >= 16 else timestamp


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
    # One message per whole-percent bucket per cooldown, like every other rule here.
    # Without this a portfolio sitting past the threshold re-alerts on every poll
    # for as long as the 24h comparison keeps saying the same thing.
    if _seen_recently(store, fingerprint, cfg.thresholds.cooldown_minutes):
        return [], Armed(rule, True)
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


def _range_events(
    cfg: Config, store: Store, positions: list[Position]
) -> tuple[list[Event], Armed]:
    """Speak only when a position changes state, not on every poll.

    The previous read is the state, so a position that has been out of range for
    a week stays quiet. Re-entry has to clear the band edge by lp_range_margin_ticks
    so a price oscillating on the boundary cannot produce a stream of alerts.

    The near-edge warning is state-driven too: it speaks on the poll that carries
    the price into the lp_range_warn_fraction window of either edge, and stays
    silent while it sits there. Inside the band is the only place it makes sense;
    once a position is outside, the crossing rule is the one with something to say.
    Unlike a crossing, it also speaks on a first read that already finds the price
    in the window: there is history missing, not a fact missing, and the position
    is near an edge right now.
    """
    margin = cfg.thresholds.lp_range_margin_ticks
    warn = cfg.thresholds.lp_range_warn_fraction
    events: list[Event] = []

    for pos in positions:
        crossed = False
        if pos.was_in_range is not None:
            if pos.was_in_range:
                now_in = pos.in_range
            else:
                inner_low, inner_high = pos.tick_lower + margin, pos.tick_upper - margin
                if inner_low < inner_high:
                    now_in = pos.in_range and inner_low < pos.tick < inner_high
                else:
                    now_in = pos.in_range

            if now_in != pos.was_in_range:
                crossed = True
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

        # A crossing already says the important thing, so a position that has
        # just re-entered near an edge does not get a second message for it.
        if crossed:
            continue
        zone = band_zone(pos.tick, pos.tick_lower, pos.tick_upper, warn)
        if zone == 0 or zone == pos.prior_edge_zone:
            continue

        lower, upper = band_distance(pos.tick, pos.tick_lower, pos.tick_upper)
        if zone < 0:
            distance = lower
            where = "above its lower edge"
            fingerprint = f"lp_near:{pos.token_id}:low"
        else:
            distance = upper
            where = "below its upper edge"
            fingerprint = f"lp_near:{pos.token_id}:high"
        if _seen_recently(store, fingerprint, cfg.thresholds.cooldown_minutes):
            continue  # the price came back into the window inside the cooldown

        value = f" · {_money(pos.value_usd)}" if pos.value_usd is not None else ""
        events.append(
            Event(
                rule=RULE_RANGE_NEAR,
                severity="warn",
                fingerprint=fingerprint,
                message=(
                    f"LP #{pos.token_id} {pos.pair} is {_pct(distance)} {where}\n"
                    f"tick {pos.tick} · band {pos.tick_lower}…{pos.tick_upper}"
                    f"{value} · read {_clock(pos.observed_at)}\n"
                    f"Still in range and earning fees; past the edge it holds one token."
                ),
            )
        )

    if positions:
        state = Armed(RULE_RANGE_NEAR, True)
    else:
        state = Armed(RULE_RANGE_NEAR, False, "no lp position state this run")
    return events, state


def _pool_health_events(
    cfg: Config,
    store: Store,
    quotes: list[Quote],
    positions: list[Position],
    pool_stats: dict[str, PoolStats] | None,
) -> tuple[list[Event], list[Armed]]:
    """Two pool-health rules, both judged from fresh figures against stored history.

    tvl: a pool one of the positions sits in losing a quarter of its size in a
    day. `pool_price`: the pool's own price (its tick, i.e. what the position's
    tokens are actually worth while they sit in it) against the market spot
    price this run quotes. That is the on-chain price side of the spec's
    "oracle versus spot" check for a venue that publishes no oracle feed; a
    lending venue, once configured, would have its protocol oracle read instead.
    Compared only while the position is in range: an out-of-range pool has
    stopped tracking spot by definition, so a gap there says nothing.
    """
    rule_tvl, rule_price = RULE_TVL, RULE_POOL_PRICE
    if not positions:
        reason = "no lp position state this run"
        return [], [Armed(rule_tvl, False, reason), Armed(rule_price, False, reason)]

    th = cfg.thresholds
    at_now = utc_now()
    by_pool: dict[str, Position] = {}
    for pos in positions:
        by_pool.setdefault(pos.pool.lower(), pos)

    events: list[Event] = []

    # -- tvl drop ---------------------------------------------------------
    cutoff = iso(parse_iso(at_now) - timedelta(hours=24))
    compared = 0
    waiting: list[str] = []
    for pool, pos in by_pool.items():
        fresh = (pool_stats or {}).get(pool)
        if fresh is None:
            waiting.append(f"{pos.pair}: no fresh tvl")
            continue
        row = store.snapshot_at_or_before("tvl_usd", cutoff, source=f"pools:{pool}")
        if row is None:
            waiting.append(f"{pos.pair}: needs 24h of pool tvl history")
            continue
        drift = parse_iso(at_now) - parse_iso(row["time"])
        if drift > timedelta(hours=24) + TVL_TOLERANCE:
            waiting.append(
                f"{pos.pair}: nearest older tvl is {drift.total_seconds() / 3600:.1f}h old"
            )
            continue
        then = float(row["value"])
        if then <= 0:
            waiting.append(f"{pos.pair}: the 24h-ago tvl is zero")
            continue
        compared += 1
        drop = (then - fresh.tvl_usd) / then
        if drop < th.tvl_drop_24h:
            continue
        fingerprint = f"pool_tvl:{pool}:{int(drop / 0.05)}"
        if _seen_recently(store, fingerprint, th.cooldown_minutes):
            continue
        events.append(
            Event(
                rule=rule_tvl,
                severity="critical",
                fingerprint=fingerprint,
                message=(
                    f"{pos.pair} pool tvl fell {drop * 100:,.1f}% in 24h\n"
                    f"{compact_usd(then)} -> {compact_usd(fresh.tvl_usd)} "
                    f"(pool {pool}, read {at_now}; the older read is {row['time']})\n"
                    f"The pool holds LP #{pos.token_id}. Liquidity leaves when holders "
                    f"exit, but also when one token's price falls, and this number looks "
                    f"the same either way. Check the pool before reading it as an exit."
                ),
            )
        )
    tvl_state = Armed(rule_tvl, bool(compared), "; ".join(waiting) if not compared else "")

    # -- pool price versus market spot -----------------------------------
    by_symbol = {q.symbol: q for q in quotes}
    checked = 0
    unvalued: list[str] = []
    for pool, pos in by_pool.items():
        # An out-of-range pool stops attracting arbitrage at its band edge, so its
        # price lagging spot is the expected state, not a finding.
        if not pos.in_range:
            unvalued.append(f"{pos.pair}: out of range, so its price is not tracking spot")
            continue
        token0 = cfg.token(pos.symbol0 or "")
        token1 = cfg.token(pos.symbol1 or "")
        quote0 = by_symbol.get(pos.symbol0 or "")
        quote1 = by_symbol.get(pos.symbol1 or "")
        if not (token0 and token1 and quote0 and quote1) or quote0.price <= 0:
            unvalued.append(f"{pos.pair}: needs both token prices")
            continue
        # token1 units for one token0, decimals included; the pool's mid price.
        implied = (1.0001 ** pos.tick) * 10 ** (token0.decimals - token1.decimals)
        implied_usd = implied * quote1.price
        checked += 1
        deviation = (implied_usd - quote0.price) / quote0.price
        if abs(deviation) < th.oracle_deviation:
            continue
        fingerprint = f"pool_price:{pool}:{int(abs(deviation) / th.oracle_deviation)}"
        if _seen_recently(store, fingerprint, th.cooldown_minutes):
            continue
        events.append(
            Event(
                rule=rule_price,
                severity="critical",
                fingerprint=fingerprint,
                message=(
                    f"{pos.pair} pool price is {abs(deviation) * 100:,.1f}% away from the"
                    f" market spot\n"
                    f"Pool implies {_money(implied_usd)} per {pos.symbol0} at tick {pos.tick};"
                    f" spot is {_money(quote0.price)} ({quote0.source}, "
                    f"{quote0.observed_at}), read {at_now}.\n"
                    f"The pool price is what the position's tokens are worth while they sit "
                    f"in it. A gap this size usually means thin liquidity or a price that "
                    f"has not caught up, not free money."
                ),
            )
        )
    price_state = Armed(rule_price, bool(checked), "; ".join(unvalued) if not checked else "")
    return events, [tvl_state, price_state]


def _watchlist_events(
    cfg: Config, store: Store, quotes: list[Quote]
) -> tuple[list[Event], Armed]:
    """A user-set level, crossed since the previous price read.

    The previous stored price is the state, so the first read after a level is
    added only seeds it: nothing has crossed yet. A price that jumped over the
    level while the monitor was not running still counts, which is the point of
    a level rather than a threshold on the current value.
    """
    rule = RULE_WATCHLIST
    if not cfg.watchlist:
        return [], Armed(rule, False, "no watchlist entry in config.yaml")
    if not quotes:
        return [], Armed(rule, False, "no price source this run")

    by_symbol = {q.symbol: q for q in quotes}
    source = str(cfg.price_source.get("name") or "defillama")
    events: list[Event] = []
    checked = 0
    waiting: list[str] = []
    for entry in cfg.watchlist:
        symbol = str(entry["symbol"]).upper()
        quote = by_symbol.get(symbol)
        if quote is None:
            waiting.append(f"{symbol}: no price this run")
            continue
        prev = store.conn.execute(
            "SELECT time, value FROM snapshots"
            " WHERE source=? AND key=? AND time<? ORDER BY time DESC LIMIT 1",
            (source, symbol, quote.observed_at),
        ).fetchone()
        if prev is None:
            waiting.append(f"{symbol}: needs a previous price read")
            continue
        checked += 1
        for direction in ("above", "below"):
            level = entry.get(direction)
            if level is None:
                continue
            crossed = (
                prev["value"] < level <= quote.price if direction == "above"
                else prev["value"] > level >= quote.price
            )
            if not crossed:
                continue
            fingerprint = f"watchlist:{symbol}:{direction}:{level:g}"
            if _seen_recently(store, fingerprint, cfg.thresholds.cooldown_minutes):
                continue
            events.append(
                Event(
                    rule=rule,
                    severity="digest",
                    fingerprint=fingerprint,
                    message=(
                        f"{symbol} crossed {direction} ${level:,.2f}\n"
                        f"${quote.price:,.2f} at {quote.observed_at} ({quote.source}),"
                        f" from ${prev['value']:,.2f} at {prev['time']}\n"
                        f"This is a level you set yourself. Nothing about the wallet or the "
                        f"lp positions changed with it."
                    ),
                )
            )
    return events, Armed(rule, bool(checked), "; ".join(waiting) if not checked else "")


def _lp_value_events(
    cfg: Config, store: Store, positions: list[Position]
) -> tuple[list[Event], Armed]:
    """Alert when a position loses value faster than its fee income explains.

    The comparison is against the position's own value 24h ago. Fee income is
    the growth in uncollected fees over the same window. A price move can still
    cause this; the message says so and names the pool and position to inspect.
    """
    rule = RULE_LP_VALUE_DROP
    if not positions:
        return [], Armed(rule, False, "no lp position state this run")
    th = cfg.thresholds
    at_now = utc_now()
    cutoff = iso(parse_iso(at_now) - timedelta(hours=24))
    events: list[Event] = []
    waiting: list[str] = []
    compared = 0
    for pos in positions:
        if pos.value_usd is None:
            waiting.append(f"#{pos.token_id}: no current value")
            continue
        source = f"lp:{pos.pool.lower()}:{pos.token_id}"
        old = store.snapshot_at_or_before("value_usd", cutoff, source=source)
        if old is None:
            waiting.append(f"#{pos.token_id}: needs 24h of position value history")
            continue
        drift = parse_iso(at_now) - parse_iso(old["time"])
        if drift > timedelta(hours=24) + TVL_TOLERANCE:
            waiting.append(
                f"#{pos.token_id}: nearest older value is {drift.total_seconds() / 3600:.1f}h old"
            )
            continue
        old_value = float(old["value"])
        if old_value <= 0:
            waiting.append(f"#{pos.token_id}: the 24h-ago value is zero")
            continue
        compared += 1
        drop = (old_value - pos.value_usd) / old_value
        if drop < th.lp_value_drop_24h:
            continue
        old_fees = store.snapshot_at_or_before("fees_usd", cutoff, source=source)
        fee_income = None
        if old_fees is not None and pos.fees_usd is not None:
            fee_income = max(0.0, pos.fees_usd - float(old_fees["value"]))
        if fee_income is not None and (old_value - pos.value_usd) <= fee_income:
            continue
        fingerprint = f"lp_value:{pos.token_id}:{int(drop / 0.05)}"
        if _seen_recently(store, fingerprint, th.cooldown_minutes):
            continue
        fee_text = (
            f", while uncollected fees grew by {_money(fee_income)}"
            if fee_income is not None
            else ", and no 24h-ago fee read is stored"
        )
        events.append(
            Event(
                rule=rule,
                severity="digest",
                fingerprint=fingerprint,
                message=(
                    f"LP #{pos.token_id} {pos.pair} fell {drop * 100:,.1f}% in 24h\n"
                    f"{_money(old_value)} to {_money(pos.value_usd)} between {old['time']} "
                    f"and {at_now}{fee_text}; pool {pos.pool}.\n"
                    f"The fall is larger than fee income explains. A token price move can "
                    f"do this, so check the pool and both token prices before treating it "
                    f"as a loss from the pool itself."
                ),
            )
        )
    return events, Armed(rule, bool(compared), "; ".join(waiting) if not compared else "")


def _wallet_balance_events(
    cfg: Config,
    store: Store,
    balances: dict[str, float] | None,
    previous: dict[str, tuple[float, str]] | None,
    explained: set[str] | frozenset[str] = frozenset(),
) -> tuple[list[Event], Armed]:
    """Speak when a tracked token balance falls between two reads.

    The monitor cannot see whether you signed the transfer, so the message says
    that plainly. A balance that only moved because the wallet was empty before
    is not a drop. A symbol whose outgoing transfer is already reported this run
    is skipped: the transfer message says the same thing with the detail.
    """
    rule = RULE_WALLET_BALANCE_DROP
    if balances is None:
        return [], Armed(rule, False, "balances unavailable this run")
    if not previous:
        return [], Armed(rule, False, "no earlier balance read to compare")
    th = cfg.thresholds
    events: list[Event] = []
    for symbol, current in sorted(balances.items()):
        if symbol in explained:
            continue
        old = previous.get(symbol)
        if old is None:
            continue
        old_value, old_time = old
        if old_value <= 0 or current >= old_value:
            continue
        drop = (old_value - current) / old_value
        if drop < th.wallet_balance_drop_fraction:
            continue
        fingerprint = f"wallet_drop:{symbol}:{int(drop / 0.05)}"
        if _seen_recently(store, fingerprint, th.cooldown_minutes):
            continue
        events.append(
            Event(
                rule=rule,
                severity="critical",
                fingerprint=fingerprint,
                message=(
                    f"Wallet {symbol} balance fell {drop * 100:,.1f}%\n"
                    f"{old_value:,.6g} at {old_time} to {current:,.6g} at {utc_now()}\n"
                    f"A token balance can fall only when tokens leave the address or the "
                    f"token is rebased. The monitor cannot tell whether this was your "
                    f"transaction; check the wallet history if you did not move it."
                ),
            )
        )
    return events, Armed(rule, True)


def watchlist_status(cfg: Config, store: Store) -> Armed:
    """Whether a watchlist rule has a stored price to compare against, for status."""
    rule = RULE_WATCHLIST
    if not cfg.watchlist:
        return Armed(rule, False, "no watchlist entry in config.yaml")
    source = str(cfg.price_source.get("name") or "defillama")
    missing = [
        str(entry["symbol"])
        for entry in cfg.watchlist
        if store.latest_snapshot(str(entry["symbol"]), source=source) is None
    ]
    if missing:
        return Armed(rule, False, f"no stored price yet for {', '.join(missing)}")
    return Armed(rule, True)


def tvl_status(cfg: Config, store: Store) -> Armed:
    """Whether any pool has a 24h-old tvl to compare this run's figure with."""
    rule = RULE_TVL
    if not [v for v in cfg.venues if str(v.get("kind", "")).lower() == "lp"]:
        return Armed(rule, False, "no lp venue in config.yaml")
    at_now = utc_now()
    cutoff = iso(parse_iso(at_now) - timedelta(hours=24))
    sources = [
        row["source"]
        for row in store.conn.execute(
            "SELECT DISTINCT source FROM snapshots"
            " WHERE source LIKE 'pools:%' AND key='tvl_usd'"
        )
    ]
    if not sources:
        return Armed(rule, False, "no pool tvl stored yet")
    for source in sources:
        row = store.snapshot_at_or_before("tvl_usd", cutoff, source=source)
        if row is None:
            continue
        if parse_iso(at_now) - parse_iso(row["time"]) <= timedelta(hours=24) + TVL_TOLERANCE:
            return Armed(rule, True)
    return Armed(rule, False, "needs 24h of pool tvl history to compare")


def pool_price_status(cfg: Config, store: Store) -> Armed:
    """Whether the pieces a pool-price comparison needs have ever been stored."""
    rule = RULE_POOL_PRICE
    if not [v for v in cfg.venues if str(v.get("kind", "")).lower() == "lp"]:
        return Armed(rule, False, "no lp venue in config.yaml")
    tick = store.conn.execute(
        "SELECT 1 FROM snapshots WHERE source LIKE 'lp:%' AND key='tick' LIMIT 1"
    ).fetchone()
    if tick is None:
        return Armed(rule, False, "no lp position read yet")
    source = str(cfg.price_source.get("name") or "defillama")
    price = store.conn.execute(
        "SELECT 1 FROM snapshots WHERE source=? LIMIT 1", (source,)
    ).fetchone()
    if price is None:
        return Armed(rule, False, "no price stored yet")
    return Armed(rule, True)


def daily_series(store: Store, source: str, key: str, days: int, at_now: str) -> dict[str, float]:
    """One value per calendar day, latest row winning, oldest day first by key."""
    since = iso(parse_iso(at_now) - timedelta(days=days))
    rows = store.conn.execute(
        "SELECT time, value FROM snapshots WHERE source=? AND key=? AND time>=? ORDER BY time",
        (source, key, since),
    )
    by_day: dict[str, float] = {}
    for row in rows:
        by_day[row["time"][:10]] = float(row["value"])
    return by_day


def _mean(values: list[float]) -> float:
    return sum(values) / len(values)


def yield_events(
    cfg: Config,
    store: Store,
    reads: dict[str, YieldRead],
    tbill: tuple[float, str] | None,
) -> tuple[list[Event], list[Armed]]:
    """Four yield rules, all digest tier, all judged from stored daily series.

    A rate is only compared with a history that exists: no read is judged
    against a month the program did not see, and no rate is compared with a
    venue the config does not name.
    """
    th = cfg.thresholds
    at_now = utc_now()
    events: list[Event] = []
    if not reads:
        # Nothing stored, or nothing configured: say which, and arm none of them.
        reason = (
            "no yield venue in config.yaml" if not cfg.yield_venues
            else "no venue rate read yet"
        )
        return [], [
            Armed(rule, False, reason)
            for rule in (
                RULE_YIELD_DROP, RULE_YIELD_SUSPICIOUS, RULE_BETTER_VENUE, RULE_BELOW_TBILL
            )
        ]
    drop_waiting: list[str] = []
    dropped = 0
    # The collapse rule is about a rate being paid on money that is actually
    # there; a benchmark moving is what the panel is for, not an alert.
    if not any(read.held for read in reads.values()):
        drop_waiting.append("no yield venue marked as held in config.yaml")

    for read in reads.values():
        series = daily_series(store, f"yields:{read.name}", "apy", YIELD_AVG_DAYS, at_now)
        if len(series) < YIELD_AVG_MIN_DAYS:
            if read.held:
                drop_waiting.append(
                    f"{read.name}: {len(series)} day(s) stored, needs {YIELD_AVG_MIN_DAYS}"
                )
        else:
            if read.held:
                dropped += 1
            average = _mean(list(series.values()))
            gap = average - read.apy
            if read.held and gap >= th.yield_drop_points:
                fingerprint = f"yield_drop:{read.name}:{int(gap / th.yield_drop_points)}"
                if not _seen_recently(store, fingerprint, th.cooldown_minutes):
                    events.append(
                        Event(
                            rule=RULE_YIELD_DROP,
                            severity="digest",
                            fingerprint=fingerprint,
                            message=(
                                f"{read.name} apy fell to {_pct(read.apy)} from its 30-day"
                                f" average of {_pct(average)}\n"
                                f"Read {read.observed_at} from DefiLlama; {len(series)} daily"
                                f" reads compared, tvl {compact_usd(read.tvl_usd)}.\n"
                                f"A supply rate this far below its own month is usually the"
                                f" market repricing, not a one-day print. The rate is paid on"
                                f" what is deposited, so it says nothing about the token's price."
                            ),
                        )
                    )

        # Independent of history: a stablecoin rate this high is a risk signal.
        if read.stable and read.apy >= th.yield_suspicious_apy:
            fingerprint = f"suspicious:{read.name}:{int(read.apy / SUSPICIOUS_BUCKET)}"
            if not _seen_recently(store, fingerprint, th.cooldown_minutes):
                events.append(
                    Event(
                        rule=RULE_YIELD_SUSPICIOUS,
                        severity="digest",
                        fingerprint=fingerprint,
                        message=(
                            f"{read.name} quotes {_pct(read.apy)} on a stablecoin\n"
                            f"Read {read.observed_at} from DefiLlama, tvl"
                            f" {compact_usd(read.tvl_usd)}. That is above the"
                            f" {_pct(th.yield_suspicious_apy, 0)} line where a stablecoin"
                            f" rate stops looking like ordinary yield.\n"
                            f"A yield this high on something meant to be worth $1 is a risk"
                            f" signal: what the venue does with the deposit is the thing to"
                            f" read, not the size of the number."
                        ),
                    )
                )

    # -- a benchmark beating a venue you are in ---------------------------
    held = [read for read in reads.values() if read.held]
    alternatives = [read for read in reads.values() if not read.held]
    better_waiting: list[str] = []
    compared_pairs = 0
    if not held:
        better_waiting.append("no yield venue marked as held in config.yaml")
    elif not alternatives:
        better_waiting.append("no watch-only venue to compare against")
    else:
        for mine in held:
            mine_daily = daily_series(
                store, f"yields:{mine.name}", "apy", YIELD_TREND_DAYS + 2, at_now
            )
            for alt in alternatives:
                alt_daily = daily_series(
                    store, f"yields:{alt.name}", "apy", YIELD_TREND_DAYS + 2, at_now
                )
                common = sorted(set(mine_daily) & set(alt_daily))[-YIELD_TREND_DAYS:]
                if len(common) < YIELD_TREND_DAYS:
                    better_waiting.append(f"{mine.name} vs {alt.name}: {len(common)} common day(s)")
                    continue
                compared_pairs += 1
                if not all(
                    alt_daily[day] - mine_daily[day] > th.better_venue_points for day in common
                ):
                    continue
                fingerprint = f"better_venue:{alt.name}:{mine.name}"
                if _seen_recently(store, fingerprint, th.cooldown_minutes):
                    continue
                gap_points = _mean(
                    [alt_daily[day] - mine_daily[day] for day in common]
                ) * 100
                events.append(
                    Event(
                        rule=RULE_BETTER_VENUE,
                        severity="digest",
                        fingerprint=fingerprint,
                        message=(
                            f"{alt.name} has paid more than {mine.name} for"
                            f" {YIELD_TREND_DAYS} days running\n"
                            f"{_pct(alt.apy)} against {_pct(mine.apy)}, a mean gap of"
                            f" {gap_points:,.2f} points over those days (DefiLlama, read"
                            f" {alt.observed_at}).\n"
                            f"Seven straight days is where a gap is a rate difference"
                            f" rather than one print. Neither figure is adjusted for what"
                            f" the venue does with the deposit."
                        ),
                    )
                )

    # -- a stablecoin venue paying less than the bill ----------------------
    bill_waiting: list[str] = []
    held_stable = [read for read in held if read.stable]
    bill_checked = 0
    if not held_stable:
        bill_waiting.append("no stablecoin venue marked as held")
    elif tbill is None:
        bill_waiting.append("t-bill unavailable this run")
    else:
        series = {
            read.name: daily_series(
                store, f"yields:{read.name}", "apy", th.tbill_days + 2, at_now
            )
            for read in held_stable
        }
        bill = daily_series(
            store, f"{TB_SOURCE}:DTB3", "tbill_3m", th.tbill_days + 2, at_now
        )
        common = sorted(
            set(bill).intersection(*[set(days) for days in series.values()])
        )[-th.tbill_days:]
        if len(common) < th.tbill_days:
            bill_waiting.append(
                f"needs {th.tbill_days} days of both series, has {len(common)}"
            )
        else:
            bill_checked = 1
            blended = {day: _mean([days[day] for days in series.values()]) for day in common}
            if all(blended[day] < bill[day] for day in common):
                fingerprint = "below_tbill"
                if not _seen_recently(store, fingerprint, th.cooldown_minutes):
                    names = ", ".join(sorted(series))
                    events.append(
                        Event(
                            rule=RULE_BELOW_TBILL,
                            severity="digest",
                            fingerprint=fingerprint,
                            message=(
                                f"{names} averaged {_pct(_mean(list(blended.values())))} for"
                                f" {th.tbill_days} days; the 3-month bill paid"
                                f" {_pct(_mean([bill[day] for day in common]))}\n"
                                f"Equal-weight mean of the venues you marked as held, daily"
                                f" reads from DefiLlama; the bill is FRED DTB3, last read"
                                f" {tbill[1]}.\n"
                                f"The bill is the reference with no protocol exposure, so"
                                f" this gap is what the extra exposure has been paying."
                            ),
                        )
                    )

    return events, [
        Armed(RULE_YIELD_DROP, bool(dropped), "; ".join(drop_waiting) if not dropped else ""),
        Armed(
            RULE_YIELD_SUSPICIOUS,
            bool(reads),
            "" if reads else "no venue rate stored yet",
        ),
        Armed(
            RULE_BETTER_VENUE,
            bool(compared_pairs),
            "; ".join(better_waiting) if not compared_pairs else "",
        ),
        Armed(
            RULE_BELOW_TBILL,
            bool(bill_checked),
            "; ".join(bill_waiting),
        ),
    ]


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


def gas_events(cfg: Config, store: Store, read: GasRead | None) -> tuple[list[Event], Armed]:
    """Whether one routine transaction has become expensive relative to the money moved.

    Read-only program: this is not a warning about a trade it wants made, it is
    the market-context line from the spec — the cost of one transaction next to
    the amount that transaction would involve. Both figures come from this run.
    """
    rule = RULE_GAS
    if read is None:
        return [], Armed(rule, False, "no gas price this run")

    share = read.share
    if share < cfg.thresholds.gas_cost_share:
        return [], Armed(rule, True)

    fingerprint = f"gas:{read.chain}:{int(share / GAS_BUCKET)}"
    if _seen_recently(store, fingerprint, cfg.thresholds.cooldown_minutes):
        return [], Armed(rule, True)

    return [
        Event(
            rule=rule,
            severity="digest",
            fingerprint=fingerprint,
            message=(
                f"One routine {read.chain} transaction would cost {_cost(read.cost_usd)},"
                f" {_pct(share)} of the {_money(read.amount_usd)} it would involve\n"
                f"{read.gas_units:,} gas at {read.gwei:,.4f} gwei, {read.token_symbol}"
                f" {_money(read.token_price)} ({read.price_source}, {read.observed_at})."
                f" The amount is the"
                f" `gas.amount_usd` figure in config.yaml, not a position size.\n"
                f"Above {_pct(cfg.thresholds.gas_cost_share)} the fee is a visible part of"
                f" what the transaction is worth doing for. It is the network's price for"
                f" block space at this moment, and it moves within minutes."
            ),
        )
    ], Armed(rule, True)


def gas_status(store: Store) -> Armed:
    """Whether a gas cost has ever been stored, for `monitor status`."""
    row = store.latest_snapshot("cost_usd", source=GAS_SOURCE)
    if row is None:
        return Armed(RULE_GAS, False, "no gas price read yet")
    return Armed(RULE_GAS, True)


def _short(address: str) -> str:
    return f"{address[:6]}…{address[-4:]}" if len(address) >= 10 else address


def wallet_event_events(
    cfg: Config,
    store: Store,
    approvals: list[Approval],
    moves: list[PositionMove],
    position_approvals: list[PositionApproval] = (),
) -> list[Event]:
    """Speak once for each new approval and each ownership change.

    An unlimited token approval, an approval over an LP NFT, an operator
    approval for every LP NFT, and an ownership change are critical: each one
    can hand control of an asset to another address before the next digest. A
    bounded token approval and a revoked operator permission stay digest tier.
    """
    events: list[Event] = []
    cooldown = cfg.thresholds.cooldown_minutes

    for approval in approvals:
        fingerprint = (
            f"approval:{approval.symbol}:{approval.spender.lower()}:{approval.tx.lower()}"
        )
        if _seen_recently(store, fingerprint, cooldown):
            continue
        if approval.unlimited:
            amount = "an unlimited amount"
        elif approval.amount is None:
            amount = "an amount that could not be decoded"
        else:
            amount = f"{approval.amount:,.6g} {approval.symbol}"
        events.append(
            Event(
                rule=RULE_APPROVAL,
                severity="critical" if approval.unlimited else "digest",
                fingerprint=fingerprint,
                message=(
                    f"New approval: {approval.symbol} spendable by {_short(approval.spender)}\n"
                    f"{amount} allowed to {approval.spender}, tx {approval.tx},"
                    f" block {approval.block}, read {approval.observed_at}\n"
                    f"An approval is a standing permission, not a transfer: it lets that"
                    f" address move the token until the allowance is used or changed."
                    f" Only the token contracts listed in config.yaml are watched."
                ),
            )
        )

    for move in moves:
        fingerprint = (
            f"lp_moved:{move.token_id}:{move.tx.lower()}:{move.block}:{move.to_addr.lower()}"
        )
        if _seen_recently(store, fingerprint, cooldown):
            continue
        events.append(
            Event(
                rule=RULE_POSITION_MOVED,
                severity="critical",
                fingerprint=fingerprint,
                message=(
                    f"LP #{move.token_id} changed owner\n"
                    f"from {_short(move.from_addr)} to {_short(move.to_addr)}, tx {move.tx},"
                    f" block {move.block}, read {move.observed_at}\n"
                    f"The position is no longer held by the address it was last seen"
                    f" under. The program cannot tell whether this was your transaction;"
                    f" it can only report that the owner changed."
                ),
            )
        )

    for position_approval in position_approvals:
        fingerprint = (
            f"lp_approval:{position_approval.kind}:{position_approval.token_id}:"
            f"{position_approval.operator.lower()}:{position_approval.tx.lower()}"
        )
        if _seen_recently(store, fingerprint, cooldown):
            continue
        short = _short(position_approval.operator)
        if position_approval.kind == "token":
            severity = "critical"
            headline = f"LP #{position_approval.token_id} approved for {short}"
            meaning = (
                "An approval lets that address transfer this position NFT. It is a "
                "permission, not a transfer, but an unexpected approval can move the "
                "position before you see it."
            )
        elif position_approval.approved:
            severity = "critical"
            headline = f"LP operator approval: {short} may move all your LP positions"
            meaning = (
                "This operator permission covers every position NFT the wallet owns. "
                "Revoke it if you did not set it yourself."
            )
        else:
            severity = "digest"
            headline = f"LP operator approval revoked for {short}"
            meaning = "That address can no longer move your LP position NFTs."
        events.append(
            Event(
                rule=RULE_LP_APPROVAL,
                severity=severity,
                fingerprint=fingerprint,
                message=(
                    f"{headline}\n"
                    f"operator {position_approval.operator}, tx {position_approval.tx},"
                    f" block {position_approval.block}, read {position_approval.observed_at}\n"
                    f"{meaning}"
                ),
            )
        )

    return events


def _token_transfer_events(
    cfg: Config,
    store: Store,
    transfers: list[TokenTransfer],
    quotes: list[Quote],
) -> tuple[list[Event], set[str]]:
    """Speak for each tracked-token transfer the wallet sent or received.

    Outgoing transfers are critical: a balance can leave the address without
    any rule having seen it. Incoming transfers stay digest tier. Transfers
    below `wallet_transfer_min_usd` are dust and stay quiet; when no price is
    available the transfer is not dropped just because it cannot be valued.

    Returns the events and the symbols with an outgoing event, so the balance
    drop rule does not say the same thing a second time in the same run.
    """
    th = cfg.thresholds
    by_symbol = {q.symbol: q for q in quotes}
    events: list[Event] = []
    sent_symbols: set[str] = set()
    for transfer in transfers:
        if transfer.amount <= 0:
            continue
        quote = by_symbol.get(transfer.symbol)
        usd = transfer.amount * quote.price if quote and quote.price > 0 else None
        if usd is not None and usd < th.wallet_transfer_min_usd:
            continue
        fingerprint = (
            f"token_transfer:{transfer.direction}:{transfer.symbol}:"
            f"{transfer.tx.lower()}:{transfer.log_index}"
        )
        if _seen_recently(store, fingerprint, th.cooldown_minutes):
            continue
        amount = f"{transfer.amount:,.6g} {transfer.symbol}"
        if usd is not None:
            amount += f" ({_money(usd)})"
        if transfer.direction == "out":
            sent_symbols.add(transfer.symbol)
            severity = "critical"
            headline = f"Wallet sent {amount}"
            peer = f"to {_short(transfer.to_addr)}"
            meaning = (
                "A token balance falls only when tokens leave the address or the "
                "token is rebased. The monitor cannot tell whether this was your "
                "transaction; check the wallet history if you did not move it."
            )
        else:
            severity = "digest"
            headline = f"Wallet received {amount}"
            peer = f"from {_short(transfer.from_addr)}"
            meaning = (
                "Tokens entered the address. The monitor cannot tell who sent them "
                "or why; treat an unexpected transfer with care."
            )
        events.append(
            Event(
                rule=RULE_TOKEN_TRANSFER,
                severity=severity,
                fingerprint=fingerprint,
                message=(
                    f"{headline}\n"
                    f"{peer}, tx {transfer.tx}, block {transfer.block},"
                    f" read {transfer.observed_at}\n"
                    f"{meaning} Only token contracts listed in config.yaml are watched."
                ),
            )
        )
    return events, sent_symbols


def _degraded_events(
    store: Store, sources: dict[str, bool] | None
) -> tuple[list[Event], Armed]:
    """One alert when more than half of this run's sources failed.

    The spec asks for one message that the monitor is degraded and then quiet.
    An episode is tracked through the alert log itself: the alert is recorded
    when it is raised, so a crash before delivery cannot silence the retry. A
    healthy run after that alert writes `sources_recovered_at`; the next
    degraded stretch then speaks once more.
    """
    rule = RULE_DEGRADED
    if not sources:
        return [], Armed(rule, False, "source health not reported this run")
    total = len(sources)
    failed = sorted(name for name, ok in sources.items() if not ok)
    degraded = len(failed) * 2 > total
    latest = store.conn.execute(
        "SELECT time FROM alerts WHERE rule=? ORDER BY time DESC, id DESC LIMIT 1",
        (rule,),
    ).fetchone()
    recovered = store.latest_snapshot(
        "sources_recovered_at", source=POLL_MARKER_SOURCE
    )
    spoke_this_episode = latest is not None and (
        recovered is None or recovered["time"] < latest["time"]
    )
    if not degraded:
        if spoke_this_episode:
            store.replace_snapshot(
                POLL_MARKER_SOURCE, "sources_recovered_at", 1, "STAMP", utc_now()
            )
        return [], Armed(rule, True)
    if spoke_this_episode:
        return [], Armed(rule, True)
    names = ", ".join(failed)
    meaning = (
        "More than half of what this monitor reads is unavailable, so most rules "
        "are not being checked right now. The poll keeps trying every run; check "
        "`monitor status` or the run log for the cause. This message repeats only "
        "after a run reads everything again."
    )
    return [
        Event(
            rule=rule,
            severity="critical",
            fingerprint="monitor_degraded",
            message=(
                f"Monitor degraded: {len(failed)} of {total} sources failed this run\n"
                f"Unavailable: {names}. Read at {utc_now()}.\n"
                f"{meaning}"
            ),
        )
    ], Armed(rule, True)


def wallet_events_status(cfg: Config, store: Store) -> list[Armed]:
    """Whether the wallet-history rules have what they need, from stored state."""
    rules = (
        RULE_APPROVAL,
        RULE_POSITION_MOVED,
        RULE_LP_APPROVAL,
        RULE_TOKEN_TRANSFER,
    )
    if not cfg.wallet_events.enabled:
        reason = "wallet_events is disabled in config.yaml"
        return [Armed(rule, False, reason) for rule in rules]
    if not [t for t in cfg.tokens if t.contract]:
        reason = "no token contract in config.yaml"
        return [Armed(rule, False, reason) for rule in rules]
    failures = store.failures(WALLET_EVENTS_SOURCE)
    if failures:
        reason = f"log scan failed {failures}x in a row"
        return [Armed(rule, False, reason) for rule in rules]
    if store.latest_snapshot("scan_block", source=WALLET_EVENTS_SOURCE) is None:
        reason = "no log scan yet"
        return [Armed(rule, False, reason) for rule in rules]
    return [Armed(rule, True) for rule in rules]


def evaluate(
    cfg: Config,
    store: Store,
    quotes: list[Quote],
    portfolio: tuple[float, str] | None,
    positions: list[Position] | tuple[()] = (),
    pool_stats: dict[str, PoolStats] | None = None,
    yield_reads: dict[str, YieldRead] | None = None,
    tbill: tuple[float, str] | None = None,
    gas: GasRead | None = None,
    approvals: list[Approval] | tuple[()] = (),
    position_moves: list[PositionMove] | tuple[()] = (),
    position_approvals: list[PositionApproval] | tuple[()] = (),
    wallet_scan: tuple[bool, str] | None = None,
    balances: dict[str, float] | None = None,
    previous_balances: dict[str, tuple[float, str]] | None = None,
    transfers: list[TokenTransfer] | tuple[()] = (),
    sources: dict[str, bool] | None = None,
) -> tuple[list[Event], list[Armed]]:
    events: list[Event] = []

    if quotes:
        events.extend(_depeg_events(cfg, store, quotes))
    depeg_state = Armed(RULE_DEPEG, bool(quotes), "" if quotes else "no price source this run")

    portfolio_events, portfolio_state = _portfolio_events(cfg, store, portfolio)
    events.extend(portfolio_events)

    balance_events, balance_state = _balance_events(cfg, store)
    events.extend(balance_events)

    range_events, near_state = _range_events(cfg, store, list(positions))
    events.extend(range_events)
    range_state = (
        Armed(RULE_RANGE, True) if positions
        else Armed(RULE_RANGE, False, "no lp position state this run")
    )

    apr_events, apr_state = _apr_events(cfg, store, list(positions), pool_stats)
    events.extend(apr_events)

    health_events, health_states = _pool_health_events(
        cfg, store, quotes, list(positions), pool_stats
    )
    events.extend(health_events)

    value_events, value_state = _lp_value_events(cfg, store, list(positions))
    events.extend(value_events)

    transfer_events, explained_symbols = _token_transfer_events(
        cfg, store, list(transfers), quotes
    )
    events.extend(transfer_events)
    balance_drop_events, balance_drop_state = _wallet_balance_events(
        cfg, store, balances, previous_balances, explained_symbols
    )
    events.extend(balance_drop_events)

    watch_events, watch_state = _watchlist_events(cfg, store, quotes)
    events.extend(watch_events)

    rate_events, rate_states = yield_events(cfg, store, yield_reads or {}, tbill)
    events.extend(rate_events)

    gas_event_list, gas_state = gas_events(cfg, store, gas)
    events.extend(gas_event_list)

    events.extend(
        wallet_event_events(
            cfg,
            store,
            list(approvals),
            list(position_moves),
            list(position_approvals),
        )
    )
    scan_ok, scan_reason = wallet_scan or (
        False,
        "no wallet log scan this run",
    )
    wallet_states = [
        Armed(rule, scan_ok, "" if scan_ok else scan_reason)
        for rule in (
            RULE_APPROVAL, RULE_POSITION_MOVED, RULE_LP_APPROVAL, RULE_TOKEN_TRANSFER
        )
    ]
    degraded_events, degraded_state = _degraded_events(store, sources)
    events.extend(degraded_events)

    return events, [
        depeg_state, portfolio_state, balance_state, range_state, near_state,
        apr_state, *health_states, value_state, balance_drop_state, watch_state,
        *rate_states, *wallet_states, degraded_state, gas_state,
    ]


def range_events_for(cfg: Config, store: Store, pos: Position) -> list[Event]:
    """The crossing and near-edge events for a single position read.

    The poll hands `_range_events` every position at once; the websocket fast
    lane gets one fresh tick at a time and must produce exactly what the poll
    would have produced. Both go through this, so the message, the comparison
    against the stored state and the cooldown cannot drift apart.
    """
    return _range_events(cfg, store, [pos])[0]
