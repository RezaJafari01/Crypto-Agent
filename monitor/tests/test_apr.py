"""The pool fee-apr collapse rule: its line, its hold, and its silence.

Run from the repo root:  monitor/.venv/bin/python -m pytest monitor/tests -q
pytest is in monitor/requirements-dev.txt, not the runtime venv: install it once
with  monitor/.venv/bin/python -m pip install -r monitor/requirements-dev.txt
No network: the reads below are stored straight into the database, which is the
same place the rule reads them from after a real poll.
"""

from __future__ import annotations

from datetime import timedelta

from monitor.fetch.poolstats import PoolStats
from monitor.rules import RULE_APR, apr_status, evaluate
from monitor.store import iso, parse_iso, utc_now

POOL = "0x7f51c8aaa6b0599abd16674e2b17fec7a9f674a1"


def seed(store, values, key="fee_apr", unit="RATIO", end_minutes_ago=0, gap_minutes=15):
    """Store reads oldest first, one poll apart, ending `end_minutes_ago` ago."""
    base = parse_iso(utc_now()) - timedelta(minutes=end_minutes_ago)
    start = base - timedelta(minutes=gap_minutes * (len(values) - 1))
    for i, value in enumerate(values):
        when = iso(start + timedelta(minutes=gap_minutes * i))
        store.record_snapshot(f"pools:{POOL}", key, value, unit, when)


def apr_events(cfg, store, pos, fee_apr, tvl_usd=4_600_000.0):
    """One poll: this run's fresh figures for the pool the position sits in."""
    events, armed = evaluate(
        cfg, store, [], None, [pos],
        {POOL: PoolStats(tvl_usd=tvl_usd, volume_usd_24h=50_000.0, fee_apr=fee_apr)},
    )
    return [e for e in events if e.rule == RULE_APR], armed


def test_a_held_collapse_speaks_once_and_says_only_what_is_stored(cfg, store, position):
    # 25 reads at 1.56%, then four at 0.40%: half the median would be 0.78%, so
    # the run is well under the line.
    seed(store, [0.0156] * 25 + [0.004] * 4, end_minutes_ago=15)
    seed(store, [4_400_000.0] * 29, end_minutes_ago=15, key="tvl_usd", unit="USD")

    events, armed = apr_events(cfg, store, position(), 0.004)
    assert len(events) == 1
    event = events[0]
    assert event.severity == "digest", "a slow pool change is not a 3am page"
    assert event.fingerprint == f"lp_apr:{POOL}"

    assert "CAKE/USDT pool fee apr collapsed to 0.40%" in event.message
    assert "7-day median of 1.56%" in event.message
    assert POOL in event.message
    assert "4 consecutive reads" in event.message
    assert "$4.40M median" in event.message
    assert "fees paid in" in event.message, "tvl flat, so it names the right cause"
    # Explanatory only: no instruction and no prediction.
    for advice in ("consider", "should", "exit", "move", "recommend"):
        assert advice not in event.message.lower()

    assert any(a.rule == RULE_APR and a.armed for a in armed)

    # Still collapsed on the next poll: the crossing already spoke, and a level
    # that has not changed is not news.
    seed(store, [0.004])
    events, _ = apr_events(cfg, store, position(), 0.004)
    assert events == [], "a level is reported once, not every poll"


def test_the_hold_must_complete_before_the_rule_speaks(cfg, store, position):
    # Three low reads stored, the newest being this poll's figure: one short.
    seed(store, [0.0156] * 25 + [0.004] * 3, end_minutes_ago=15)
    events, _ = apr_events(cfg, store, position(), 0.004)
    assert events == [], "three reads is not the four it takes"

    seed(store, [0.004])           # the fourth low read, one poll later
    events, _ = apr_events(cfg, store, position(), 0.004)
    assert [e.severity for e in events] == ["digest"]


def test_a_pool_that_was_always_this_slow_is_not_a_collapse(cfg, store, position):
    # No read above the line before the run, so nothing collapsed.
    seed(store, [0.0156] + [0.004] * 28)
    events, _ = apr_events(cfg, store, position(), 0.004)
    assert events == [], "a level is only news when it was crossed"


def test_a_small_pool_cannot_halve_its_way_over_the_line(cfg, store, position):
    # 0.04% down to 0.02% is a 50% fall but only 0.02 points: under the floor.
    seed(store, [0.0004] * 25 + [0.0002] * 4)
    events, _ = apr_events(cfg, store, position(), 0.0002)
    assert events == []


def test_the_baseline_needs_real_history(cfg, store, position):
    # Eight reads is less than the 24 that make a median worth comparing to.
    seed(store, [0.0156] * 4 + [0.004] * 4)
    events, armed = apr_events(cfg, store, position(), 0.004)
    assert events == []
    state = [a for a in armed if a.rule == RULE_APR][0]
    assert not state.armed and "needs 24" in state.reason


def test_this_polls_figure_is_the_newest_read_whatever_the_store_holds(cfg, store, position):
    # Stored history ends at 0.40%, but this poll read 1.56%: the recovered
    # figure is the newest read, so there is no collapse to report.
    seed(store, [0.0156] * 25 + [0.004] * 4)
    events, _ = apr_events(cfg, store, position(), 0.0156)
    assert events == []


def test_no_pool_figures_this_run_disarms_the_rule(cfg, store, position):
    seed(store, [0.0156] * 25 + [0.004] * 4)
    events, armed = evaluate(cfg, store, [], None, [position()], {})
    assert [e for e in events if e.rule == RULE_APR] == []
    state = [a for a in armed if a.rule == RULE_APR][0]
    assert not state.armed and "unavailable" in state.reason


def test_status_waits_on_the_same_warm_up_as_the_rule(cfg, store):
    seed(store, [0.0156] * 3)
    state = apr_status(cfg, store)
    assert not state.armed and "needs 24" in state.reason

    seed(store, [0.0156] * 25)
    assert apr_status(cfg, store).armed
