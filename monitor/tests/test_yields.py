"""The four yield rules: a venue's own drop, a suspicious stablecoin rate, a
benchmark beating a held venue, and a stablecoin venue paying under the bill.

Every series here is written by the test; nothing reads the network.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from monitor.config import YieldVenue
from monitor.fetch.yields import YieldFetchError, YieldRead, fetch_tbill, latest_tbill
from monitor.rules import (
    RULE_BELOW_TBILL,
    RULE_BETTER_VENUE,
    RULE_YIELD_DROP,
    RULE_YIELD_SUSPICIOUS,
    yield_events,
)
from monitor.store import iso, parse_iso, utc_now


def days_ago(days: int) -> str:
    return iso(parse_iso(utc_now()) - timedelta(days=days))


def record_series(store, name: str, values: list[float]) -> None:
    """One read a day, oldest first, the last one landing today."""
    for index, value in enumerate(values):
        store.record_snapshot(
            f"yields:{name}", "apy", value, "RATIO", days_ago(len(values) - 1 - index)
        )


def record_bill(store, values: list[float]) -> None:
    for index, value in enumerate(values):
        stamp = days_ago(len(values) - 1 - index)[:10]
        store.record_snapshot("fred:DTB3", "tbill_3m", value, "RATIO", f"{stamp}T00:00:00Z")


def venue(name: str, stable: bool = False, held: bool = False) -> YieldVenue:
    return YieldVenue(name=name, pool_id="test-pool", stable=stable, held=held)


def read(name: str, apy: float, stable: bool = False, held: bool = False) -> YieldRead:
    return YieldRead(
        name=name,
        apy=apy,
        tvl_usd=1_000_000,
        observed_at=days_ago(0),
        stable=stable,
        held=held,
    )


def events_for(cfg, store, reads, tbill=None) -> dict[str, list]:
    events, _ = yield_events(cfg, store, {r.name: r for r in reads}, tbill)
    by_rule: dict[str, list] = {}
    for event in events:
        by_rule.setdefault(event.rule, []).append(event)
    return by_rule


# ------------------------------------------------------------ own-average drop
def test_rate_below_its_own_month_speaks(cfg, store):
    cfg.yield_venues = [venue("aave_v3_usdc", stable=True, held=True)]
    record_series(store, "aave_v3_usdc", [0.05] * 29 + [0.03])

    fired = events_for(cfg, store, [read("aave_v3_usdc", 0.03, stable=True, held=True)])
    assert [e.severity for e in fired[RULE_YIELD_DROP]] == ["digest"]
    assert "30-day average" in fired[RULE_YIELD_DROP][0].message


def test_rate_inside_a_point_of_its_month_is_silent(cfg, store):
    cfg.yield_venues = [venue("aave_v3_usdc", stable=True, held=True)]
    record_series(store, "aave_v3_usdc", [0.05] * 29 + [0.045])

    fired = events_for(cfg, store, [read("aave_v3_usdc", 0.045, stable=True, held=True)])
    assert RULE_YIELD_DROP not in fired


def test_benchmark_drop_is_not_an_alert(cfg, store):
    cfg.yield_venues = [venue("aave_v3_usdc", stable=True)]
    record_series(store, "aave_v3_usdc", [0.05] * 29 + [0.03])

    events, armed = yield_events(
        cfg, store, {"aave_v3_usdc": read("aave_v3_usdc", 0.03, stable=True)}, None
    )
    assert [e for e in events if e.rule == RULE_YIELD_DROP] == []
    assert "marked as held" in next(a for a in armed if a.rule == RULE_YIELD_DROP).reason


def test_drop_needs_twenty_days_of_history(cfg, store):
    cfg.yield_venues = [venue("susds", stable=True, held=True)]
    record_series(store, "susds", [0.05] * 3 + [0.01])

    events, armed = yield_events(
        cfg, store, {"susds": read("susds", 0.01, stable=True, held=True)}, None
    )
    assert [e for e in events if e.rule == RULE_YIELD_DROP] == []
    state = next(a for a in armed if a.rule == RULE_YIELD_DROP)
    assert not state.armed and "needs 20" in state.reason


# --------------------------------------------------------- suspicious stablecoin
def test_high_stablecoin_rate_is_a_risk_signal(cfg, store):
    cfg.yield_venues = [venue("susds", stable=True)]
    fired = events_for(cfg, store, [read("susds", 0.20, stable=True)])
    assert [e.severity for e in fired[RULE_YIELD_SUSPICIOUS]] == ["digest"]
    assert "risk" in fired[RULE_YIELD_SUSPICIOUS][0].message


def test_high_rate_on_a_volatile_asset_is_not_flagged(cfg, store):
    cfg.yield_venues = [venue("steth")]
    fired = events_for(cfg, store, [read("steth", 0.20)])
    assert RULE_YIELD_SUSPICIOUS not in fired


# ------------------------------------------------------------- better benchmark
def test_benchmark_ahead_for_seven_days_speaks(cfg, store):
    cfg.yield_venues = [
        venue("susds", stable=True, held=True),
        venue("aave_v3_usdc", stable=True),
    ]
    record_series(store, "susds", [0.04] * 9)
    record_series(store, "aave_v3_usdc", [0.06] * 9)

    fired = events_for(
        cfg,
        store,
        [read("susds", 0.04, stable=True, held=True), read("aave_v3_usdc", 0.06, stable=True)],
    )
    assert [e.severity for e in fired[RULE_BETTER_VENUE]] == ["digest"]
    assert "7 days running" in fired[RULE_BETTER_VENUE][0].message


def test_gap_that_opens_on_one_day_does_not_speak(cfg, store):
    cfg.yield_venues = [venue("susds", stable=True, held=True), venue("aave_v3_usdc", stable=True)]
    record_series(store, "susds", [0.04] * 9)
    record_series(store, "aave_v3_usdc", [0.04] * 8 + [0.06])

    fired = events_for(
        cfg,
        store,
        [read("susds", 0.04, stable=True, held=True), read("aave_v3_usdc", 0.06, stable=True)],
    )
    assert RULE_BETTER_VENUE not in fired


# ------------------------------------------------------------------ below bill
def test_stablecoin_venue_under_the_bill_for_two_weeks_speaks(cfg, store):
    cfg.yield_venues = [venue("susds", stable=True, held=True)]
    record_series(store, "susds", [0.02] * 16)
    record_bill(store, [0.04] * 16)

    fired = events_for(
        cfg, store, [read("susds", 0.02, stable=True, held=True)], tbill=(0.04, days_ago(0))
    )
    assert [e.severity for e in fired[RULE_BELOW_TBILL]] == ["digest"]
    assert "3-month bill" in fired[RULE_BELOW_TBILL][0].message


def test_one_day_above_the_bill_resets_the_run(cfg, store):
    cfg.yield_venues = [venue("susds", stable=True, held=True)]
    record_series(store, "susds", [0.02] * 15 + [0.05])
    record_bill(store, [0.04] * 16)

    fired = events_for(
        cfg, store, [read("susds", 0.05, stable=True, held=True)], tbill=(0.04, days_ago(0))
    )
    assert RULE_BELOW_TBILL not in fired


# --------------------------------------------------------------------- no data
def test_no_venue_configured_disarms_all_four(cfg, store):
    events, armed = yield_events(cfg, store, {}, None)
    assert events == []
    assert {a.rule for a in armed} == {
        RULE_YIELD_DROP, RULE_YIELD_SUSPICIOUS, RULE_BETTER_VENUE, RULE_BELOW_TBILL
    }
    assert all(not a.armed and "no yield venue" in a.reason for a in armed)


# ------------------------------------------------------- when the bill is read
# DTB3 is a daily series and the poll runs every 15 minutes. The read is gated
# on when FRED was last asked, not on the date of the value: a Monday value is
# Friday's, so a value-based age would refetch all weekend.
def test_a_fresh_bill_read_is_reused_without_asking_again(cfg, store, monkeypatch):
    def asked(_cfg):
        raise AssertionError("FRED was asked again while a fresh read was stored")

    monkeypatch.setattr("monitor.fetch.yields._tbill_rows", asked)
    record_bill(store, [0.0422])
    store.mark_success("fred:DTB3")

    rate, stamp = fetch_tbill(store, cfg)

    assert rate == 0.0422
    assert stamp.startswith(days_ago(0)[:10])


def test_an_old_read_is_fetched_again(cfg, store, monkeypatch):
    monkeypatch.setattr("monitor.fetch.yields.TBILL_REFRESH_HOURS", 0)
    monkeypatch.setattr(
        "monitor.fetch.yields._tbill_rows",
        lambda _cfg: [(days_ago(2)[:10], 0.0400), (days_ago(1)[:10], 0.0411)],
    )
    store.mark_success("fred:DTB3")

    rate, stamp = fetch_tbill(store, cfg)

    assert rate == 0.0411
    assert stamp.startswith(days_ago(1)[:10])


def test_the_configured_source_is_asked_first(cfg, store, monkeypatch):
    """On the runner FRED answers nothing, so asking it first costs the timeout."""
    cfg.tbill_sources = ["yieldwatch", "fred"]
    monkeypatch.setattr("monitor.fetch.yields.TBILL_REFRESH_HOURS", 0)
    asked: list[str] = []

    def yieldwatch(_cfg):
        asked.append("yieldwatch")
        return [(days_ago(1)[:10], 0.0411)]

    def fred(_cfg):
        asked.append("fred")
        raise YieldFetchError("fredgraph.csv?id=DTB3 unreachable")

    monkeypatch.setattr("monitor.fetch.yields._tbill_rows_yieldwatch", yieldwatch)
    monkeypatch.setattr("monitor.fetch.yields._tbill_rows_fred", fred)

    rate, _ = fetch_tbill(store, cfg)

    assert rate == 0.0411
    assert asked == ["yieldwatch"], "the second source must not be asked after a good read"


def test_a_dead_first_source_falls_through_to_the_second(cfg, store, monkeypatch):
    cfg.tbill_sources = ["yieldwatch", "fred"]
    monkeypatch.setattr("monitor.fetch.yields.TBILL_REFRESH_HOURS", 0)

    def down(_cfg):
        raise YieldFetchError("yieldwatch answered 503")

    monkeypatch.setattr("monitor.fetch.yields._tbill_rows_yieldwatch", down)
    monkeypatch.setattr(
        "monitor.fetch.yields._tbill_rows_fred",
        lambda _cfg: [(days_ago(1)[:10], 0.0400)],
    )

    rate, _ = fetch_tbill(store, cfg)

    assert rate == 0.0400


def test_both_sources_down_names_both(cfg, store, monkeypatch):
    cfg.tbill_sources = ["yieldwatch", "fred"]
    monkeypatch.setattr("monitor.fetch.yields.TBILL_REFRESH_HOURS", 0)

    def down(_cfg):
        raise YieldFetchError("timed out")

    monkeypatch.setattr("monitor.fetch.yields._tbill_rows_yieldwatch", down)
    monkeypatch.setattr("monitor.fetch.yields._tbill_rows_fred", down)

    rate, why = fetch_tbill(store, cfg)

    assert rate is None
    assert "yieldwatch" in why and "fred" in why


def test_a_failing_fetch_with_nothing_stored_says_why(cfg, store, monkeypatch):
    def unreachable(_cfg):
        raise YieldFetchError("fredgraph.csv?id=DTB3 unreachable after 3 attempts")

    monkeypatch.setattr("monitor.fetch.yields._tbill_rows", unreachable)

    rate, why = fetch_tbill(store, cfg)

    assert rate is None
    assert "unreachable" in why


# ------------------------------------------------- the live check's read
def test_latest_tbill_names_the_first_source_that_answers(cfg, monkeypatch):
    cfg.tbill_sources = ["yieldwatch", "fred"]
    asked: list[str] = []

    def down(_cfg):
        asked.append("yieldwatch")
        raise YieldFetchError("503")

    def ok(_cfg):
        asked.append("fred")
        return [("2026-12-11", 0.038), ("2026-12-12", 0.0385)]

    monkeypatch.setattr("monitor.fetch.yields._tbill_rows_yieldwatch", down)
    monkeypatch.setattr("monitor.fetch.yields._tbill_rows_fred", ok)

    source, day, rate = latest_tbill(cfg)

    assert asked == ["yieldwatch", "fred"]
    assert (source, day, rate) == ("fred", "2026-12-12", 0.0385)


def test_latest_tbill_reports_every_source_when_all_fail(cfg, monkeypatch):
    cfg.tbill_sources = ["yieldwatch", "fred"]

    def down(_cfg):
        raise YieldFetchError("timed out")

    monkeypatch.setattr("monitor.fetch.yields._tbill_rows_yieldwatch", down)
    monkeypatch.setattr("monitor.fetch.yields._tbill_rows_fred", down)

    with pytest.raises(YieldFetchError) as exc:
        latest_tbill(cfg)

    assert "yieldwatch: timed out" in str(exc.value)
    assert "fred: timed out" in str(exc.value)
