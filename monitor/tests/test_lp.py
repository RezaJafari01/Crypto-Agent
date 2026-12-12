"""Phase 2 checks: lp amounts, fee-growth accrual and the range rule.

Run from the repo root:  monitor/.venv/bin/python -m pytest monitor/tests -q
pytest is in monitor/requirements-dev.txt, not the runtime venv: install it once
with  monitor/.venv/bin/python -m pip install -r monitor/requirements-dev.txt
No network: the values below are what the chain returned for the real positions
on 28 Nov 2026, kept here so the maths is pinned to something it did not invent.
"""

from __future__ import annotations

from datetime import timedelta

from monitor.fetch.lp import (
    amounts_from_liquidity,
    fee_growth_inside,
    fees_owed,
)
from monitor.rules import RULE_RANGE, RULE_RANGE_NEAR, evaluate
from monitor.store import iso, parse_iso, utc_now


# ------------------------------------------------------------- amounts
def test_amounts_are_symmetric_when_price_is_at_the_middle():
    # A band either side of tick 0 read at tick 0 must hold equal value in both
    # tokens, whatever the liquidity is.
    amount0, amount1 = amounts_from_liquidity(10**18, 0, -1000, 1000)
    assert amount0 > 0 and amount1 > 0
    assert amount0 == amount1


def test_amounts_use_the_pool_price_inside_the_band():
    # Liquidity, tick and band of position 4392016 as read from the chain.
    raw0, raw1 = amounts_from_liquidity(425864300236025461047, 4391, 2250, 13250)
    value = raw0 / 10**18 * 1.5478 + raw1 / 10**18 * 0.99943   # DefiLlama, same read
    assert abs(value - 243.89) / 243.89 < 0.01, value
    assert raw0 > 0 and raw1 > 0


def test_amounts_are_one_sided_outside_the_band():
    assert amounts_from_liquidity(10**18, 500, 6900, 10950)[1] == 0.0     # below
    assert amounts_from_liquidity(10**18, 20000, 6900, 10950)[0] == 0.0   # above


# ---------------------------------------------------------- fee growth
def test_fee_growth_inside_removes_both_outside_accumulators():
    inside = fee_growth_inside(1000, 400, 300, tick=5000, tick_lower=4000, tick_upper=6000)
    assert inside == 300


def test_fee_growth_inside_wraps_when_the_tick_is_below_the_band():
    # Below the band the "below" accumulator wraps: global - outside, mod 2**256.
    inside = fee_growth_inside(10, 20, 5, tick=1, tick_lower=4000, tick_upper=6000)
    assert inside == ((10 - (10 - 20)) - 5) % (1 << 256)


def test_fees_owed_handles_a_wrapped_delta():
    # One full unit of liquidity, so the delta comes back as whole tokens.
    assert fees_owed(1 << 128, 1000, 900) == 100
    assert fees_owed(1 << 128, 5, (1 << 256) - 5) == 10


def test_fees_owed_ignores_a_negative_delta():
    assert fees_owed(10**18, 0, 1) == 0.0


# ------------------------------------------------------------ range rule
def range_events(cfg, store, *positions):
    events, _ = evaluate(cfg, store, [], None, list(positions))
    return [e for e in events if e.rule == RULE_RANGE]


def near_events(cfg, store, *positions):
    events, _ = evaluate(cfg, store, [], None, list(positions))
    return [e for e in events if e.rule == RULE_RANGE_NEAR]


def test_near_edge_warns_while_the_position_is_still_earning(cfg, store, position):
    # Band 6900…10950. Tick 7205 sits 3.0% above the lower edge: inside the
    # band, and well past the 100-tick re-entry margin, so only the new rule speaks.
    pos = position(tick=7205, was_in_range=True, prior_edge_zone=0)
    events = near_events(cfg, store, pos)

    assert [(e.severity, e.fingerprint) for e in events] == [
        ("warn", "lp_near:4391533:low")
    ]
    assert "3.00%" in events[0].message
    assert "6900" in events[0].message
    # Short enough to read on a phone in one glance: three lines, no pool address.
    assert len(events[0].message.splitlines()) == 3
    assert len(events[0].message) <= 200
    assert "0x" not in events[0].message
    assert range_events(cfg, store, pos) == []


def test_a_position_parked_in_the_window_speaks_once(cfg, store, position):
    pos = position(tick=7205, was_in_range=True, prior_edge_zone=-1)
    assert near_events(cfg, store, pos) == []

    # Back out of the window: also silence. Only the entry is worth a message.
    clear = position(tick=8900, was_in_range=True, prior_edge_zone=-1)
    assert near_events(cfg, store, clear) == []


def test_upper_edge_has_its_own_window(cfg, store, position):
    # 2.0% below tick 10950, the upper edge of the same band.
    pos = position(tick=10752, was_in_range=True, prior_edge_zone=0)
    events = near_events(cfg, store, pos)
    assert [e.fingerprint for e in events] == ["lp_near:4391533:high"]
    assert "10950" in events[0].message
    assert "below its upper edge" in events[0].message


def test_first_read_warns_if_the_price_is_already_in_the_window(cfg, store, position):
    # No stored state, but the position is 3% from an edge as of this read.
    events = near_events(cfg, store, position(tick=7205, was_in_range=None))
    assert [e.fingerprint for e in events] == ["lp_near:4391533:low"]


def test_out_of_range_positions_do_not_get_a_near_edge_warning(cfg, store, position):
    # Leaving the band is the crossing rule's message, not a second one here.
    out = position(tick=6800, was_in_range=True, prior_edge_zone=-1)
    assert near_events(cfg, store, out) == []
    assert [e.fingerprint for e in range_events(cfg, store, out)] == [
        "lp_range:4391533:out"
    ]


def test_reentering_near_an_edge_says_it_once(cfg, store, position):
    # Re-entry past the 100-tick margin but inside the 5% window: the crossing
    # message covers it, and the near-edge rule stays quiet for that poll.
    back = position(tick=7050, was_in_range=False, prior_edge_zone=0)
    assert [e.fingerprint for e in range_events(cfg, store, back)] == [
        "lp_range:4391533:in"
    ]
    assert near_events(cfg, store, back) == []


def test_first_read_seeds_the_state_silently(cfg, store, position):
    assert range_events(cfg, store, position(was_in_range=None)) == []


def test_leaving_the_band_speaks_once_with_the_band(cfg, store, position):
    out = position(tick=4391, was_in_range=True)
    events = range_events(cfg, store, out)

    assert [(e.severity, e.fingerprint) for e in events] == [
        ("digest", "lp_range:4391533:out")
    ]
    assert "6900" in events[0].message and "10950" in events[0].message
    assert "below" in events[0].message

    # Still out on the next read: the state already says so, so silence.
    assert range_events(cfg, store, position(tick=4300, was_in_range=False)) == []


def test_reentry_needs_to_clear_the_band_edge(cfg, store, position):
    # Inside the band but within the 100-tick margin: not a transition yet.
    near_edge = position(tick=6900 + 50, was_in_range=False)
    assert range_events(cfg, store, near_edge) == []

    back = position(tick=7500, was_in_range=False)
    events = range_events(cfg, store, back)
    assert [e.fingerprint for e in events] == ["lp_range:4391533:in"]
    assert "back inside" in events[0].message


# ----------------------------------------------------- portfolio basis
def test_portfolio_ignores_history_from_before_the_lp_baseline(cfg, store):
    store.record_snapshot(
        "portfolio", "total_value_usd", 600.0, "USD",
        iso(parse_iso(utc_now()) - timedelta(hours=25)),
    )
    store.record_snapshot(
        "portfolio", "basis_version", 2, "VERSION",
        iso(parse_iso(utc_now()) - timedelta(hours=24, minutes=30)),
    )

    events, armed = evaluate(cfg, store, [], (900.0, utc_now()))
    portfolio = [a for a in armed if a.rule == "portfolio_move_24h"][0]
    assert events == []
    assert not portfolio.armed


def test_portfolio_fires_once_the_baseline_is_a_day_old(cfg, store):
    marker = iso(parse_iso(utc_now()) - timedelta(hours=26))
    store.record_snapshot("portfolio", "basis_version", 2, "VERSION", marker)
    store.record_snapshot(
        "portfolio", "total_value_usd", 600.0, "USD",
        iso(parse_iso(utc_now()) - timedelta(hours=25)),
    )

    events, armed = evaluate(cfg, store, [], (700.0, utc_now()))
    assert [(e.rule, e.severity) for e in events] == [("portfolio_move_24h", "critical")]
    assert any(a.rule == "portfolio_move_24h" and a.armed for a in armed)


def test_portfolio_repeat_inside_the_cooldown_stays_silent(cfg, store):
    marker = iso(parse_iso(utc_now()) - timedelta(hours=26))
    store.record_snapshot("portfolio", "basis_version", 2, "VERSION", marker)
    store.record_snapshot(
        "portfolio", "total_value_usd", 600.0, "USD",
        iso(parse_iso(utc_now()) - timedelta(hours=25)),
    )

    events, _ = evaluate(cfg, store, [], (500.0, utc_now()))
    assert [e.fingerprint for e in events] == ["portfolio:down:16"]
    store.record_alert(
        "portfolio_move_24h", "critical", events[0].message, events[0].fingerprint
    )

    # Same bucket one poll later: the reader already has this news.
    again, armed = evaluate(cfg, store, [], (499.0, utc_now()))
    assert again == []
    assert any(a.rule == "portfolio_move_24h" and a.armed for a in armed)
