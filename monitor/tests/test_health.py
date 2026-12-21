"""Pool health and watchlist: crossing levels, a pool losing a quarter of its
size in a day, and a pool's own price drifting from the market spot price.

Same rules as the acceptance suite: no network, no real Telegram, and every
figure comes from a snapshot the test wrote itself.
"""

from __future__ import annotations

from datetime import timedelta

from monitor.config import Token
from monitor.fetch.poolstats import PoolStats
from monitor.fetch.prices import Quote
from monitor.notify import Notifier
from monitor.rules import (
    RULE_LP_VALUE_DROP,
    RULE_POOL_PRICE,
    RULE_TVL,
    RULE_WALLET_BALANCE_DROP,
    RULE_WATCHLIST,
    evaluate,
)
from monitor.store import iso, parse_iso, utc_now


def minutes_ago(minutes: int) -> str:
    return iso(parse_iso(utc_now()) - timedelta(minutes=minutes))


def watch_events(cfg, store, price: float, minutes: int) -> list:
    """Record one BTC read and evaluate it, as `monitor once` would."""
    when = minutes_ago(minutes)
    store.record_snapshot("defillama", "BTC", price, "USD", when)
    events, _ = evaluate(
        cfg, store, [Quote(symbol="BTC", price=price, observed_at=when)], portfolio=None
    )
    return [e for e in events if e.rule == RULE_WATCHLIST]


# ---------------------------------------------------------- watchlist levels
def test_first_read_seeds_the_level_and_says_nothing(cfg, store):
    cfg.watchlist = [{"symbol": "BTC", "above": 120_000.0, "below": 85_000.0}]
    assert watch_events(cfg, store, 119_000, 45) == []


def test_crossing_speaks_once_per_crossing(cfg, store):
    cfg.watchlist = [{"symbol": "BTC", "above": 120_000.0, "below": 85_000.0}]
    watch_events(cfg, store, 119_000, 45)                      # seed only

    above = watch_events(cfg, store, 121_500, 30)
    assert [e.severity for e in above] == ["digest"]
    assert "crossed above $120,000.00" in above[0].message
    assert "$118,900" not in above[0].message

    # Still above: a level is a crossing, not a level test on every poll.
    assert watch_events(cfg, store, 122_000, 15) == []

    below = watch_events(cfg, store, 80_000, 5)
    assert len(below) == 1 and "crossed below" in below[0].message


def test_same_crossing_inside_the_cooldown_is_silent(cfg, store, monkeypatch):
    cfg.watchlist = [{"symbol": "BTC", "above": 120_000.0}]
    sent: list[str] = []
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:TEST-TOKEN")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "76474111")
    monkeypatch.setattr(Notifier, "send_text", lambda self, text: sent.append(text))

    def deliver(price: float, minutes: int) -> list[str]:
        events = watch_events(cfg, store, price, minutes)
        return [d for _, d, _ in Notifier(cfg, store).deliver(events)]

    deliver(119_000, 60)
    assert deliver(121_000, 45) == ["ok"]
    deliver(119_500, 30)
    assert deliver(121_200, 15) == []      # same level, still inside 60 minutes
    assert len(sent) == 1


# --------------------------------------------------------------- tvl drop
def tvl_events(cfg, store, pos, tvl: float) -> list:
    events, _ = evaluate(
        cfg,
        store,
        [],
        portfolio=None,
        positions=[pos],
        pool_stats={pos.pool: PoolStats(tvl_usd=tvl, volume_usd_24h=5_000, fee_apr=0.10)},
    )
    return [e for e in events if e.rule == RULE_TVL]


def test_tvl_drop_fires_at_a_quarter(cfg, store, position):
    pos = position()
    store.record_snapshot(f"pools:{pos.pool}", "tvl_usd", 100_000, "USD", minutes_ago(24 * 60))

    assert tvl_events(cfg, store, pos, 76_000) == []       # 24% down: under the line
    fired = tvl_events(cfg, store, pos, 70_000)
    assert [e.severity for e in fired] == ["critical"]
    assert "30.0%" in fired[0].message
    assert "LP #4391533" in fired[0].message


def test_tvl_drop_needs_a_yesterday_read(cfg, store, position):
    pos = position()
    _, armed = evaluate(
        cfg,
        store,
        [],
        portfolio=None,
        positions=[pos],
        pool_stats={pos.pool: PoolStats(tvl_usd=1.0, volume_usd_24h=1.0, fee_apr=0.1)},
    )
    state = next(a for a in armed if a.rule == RULE_TVL)
    assert not state.armed
    assert "24h" in state.reason


# ------------------------------------------------- pool price versus spot
def pool_price_events(cfg, store, pos, spot: float) -> list:
    when = utc_now()
    events, _ = evaluate(
        cfg,
        store,
        [Quote(symbol="CAKE", price=spot, observed_at=when),
         Quote(symbol="USDT", price=1.0, observed_at=when)],
        portfolio=None,
        positions=[pos],
        pool_stats={},
    )
    return [e for e in events if e.rule == RULE_POOL_PRICE]


def test_an_lp_value_drop_beyond_its_fee_income_is_digest(cfg, store, position):
    pos = position(value_usd=75.0, fees_usd=1.0)
    source = f"lp:{pos.pool}:{pos.token_id}"
    old = minutes_ago(24 * 60)
    store.record_snapshot(source, "value_usd", 100.0, "USD", old)
    store.record_snapshot(source, "fees_usd", 0.5, "USD", old)
    events, _ = evaluate(cfg, store, [], None, positions=[pos], pool_stats={})
    fired = [e for e in events if e.rule == RULE_LP_VALUE_DROP]
    assert [e.severity for e in fired] == ["digest"]
    assert "25.0%" in fired[0].message
    assert "fees grew by $0.50" in fired[0].message


def test_a_small_lp_value_drop_stays_silent(cfg, store, position):
    pos = position(value_usd=90.0, fees_usd=1.0)
    source = f"lp:{pos.pool}:{pos.token_id}"
    old = minutes_ago(24 * 60)
    store.record_snapshot(source, "value_usd", 100.0, "USD", old)
    store.record_snapshot(source, "fees_usd", 0.5, "USD", old)
    events, _ = evaluate(cfg, store, [], None, positions=[pos], pool_stats={})
    assert [e for e in events if e.rule == RULE_LP_VALUE_DROP] == []


def test_a_wallet_token_balance_drop_is_critical(cfg, store):
    events, _ = evaluate(
        cfg, store, [], None,
        balances={"USDT": 5.0},
        previous_balances={"USDT": (10.0, minutes_ago(60))},
    )
    fired = [e for e in events if e.rule == RULE_WALLET_BALANCE_DROP]
    assert [e.severity for e in fired] == ["critical"]
    assert "USDT balance fell 50.0%" in fired[0].message


def test_pool_price_away_from_spot_is_critical(cfg, store, position):
    cfg.tokens.append(Token(symbol="CAKE", price_id="test:cake", decimals=18))
    # In range: an out-of-range pool has stopped tracking spot by definition.
    pos = position(tick=8000)
    implied = 1.0001 ** pos.tick        # pool mid price in USDT, decimals equal

    assert pool_price_events(cfg, store, pos, implied * 0.999) == []
    fired = pool_price_events(cfg, store, pos, implied * 0.95)
    assert [e.severity for e in fired] == ["critical"]
    assert "away from the market spot" in fired[0].message

    out = position(tick=4391)           # below its band: no comparison, no alert
    assert pool_price_events(cfg, store, out, 1.0001 ** out.tick * 0.95) == []
