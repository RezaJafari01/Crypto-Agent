"""Gas: one transaction's cost against the amount a routine action would involve.

No network: the price the node would answer with is handed in, as `monitor once`
does after its own read.
"""

from __future__ import annotations

import pytest

from monitor.fetch.gas import GasFetchError, GasRead, gas_read, settings
from monitor.rules import RULE_GAS, evaluate
from monitor.store import utc_now


def make(cfg, gwei=0.05, price=600.0) -> GasRead:
    return gas_read(cfg, gwei, utc_now(), price)


def gas_event_list(cfg, store, read):
    events, armed = evaluate(cfg, store, [], None, gas=read)
    return [e for e in events if e.rule == RULE_GAS], armed


def test_one_transaction_cost_is_gas_units_times_gwei_times_token_price(cfg):
    read = make(cfg, gwei=1.0, price=600.0)          # 150,000 gas at 1 gwei
    assert read.cost_usd == pytest.approx(150_000 * 1e-9 * 600)
    assert read.share == pytest.approx(read.cost_usd / 100)   # default amount is $100


def test_a_small_fee_is_not_named_quiet(cfg, store):
    # BSC's real gas price today: the rule stays silent, which is the expected case.
    cfg.thresholds.gas_cost_share = 0.005
    read = make(cfg)
    events, armed = gas_event_list(cfg, store, read)
    assert events == []
    assert armed[-1].armed is True


def test_cost_above_the_share_line_speaks_with_both_figures(cfg, store):
    cfg.gas = {"chain": "bsc", "gas_units": 150_000, "amount_usd": 20.0}
    # 150,000 gas at 1,000 gwei ≈ 0.15 BNB ≈ $90 at $600: four and a half times $20.
    read = make(cfg, gwei=1_000.0)
    events, _ = gas_event_list(cfg, store, read)
    assert len(events) == 1
    assert events[0].severity == "digest"
    assert "would cost $90.00" in events[0].message
    assert "450.00% of the $20.00" in events[0].message
    assert "config.yaml" in events[0].message


def test_the_same_cost_does_not_repeat_inside_the_cooldown(cfg, store):
    cfg.gas = {"amount_usd": 20.0}
    read = make(cfg, gwei=1_000.0)
    first, _ = gas_event_list(cfg, store, read)
    assert len(first) == 1
    store.record_alert(first[0].rule, first[0].severity, first[0].message, first[0].fingerprint)
    again, _ = gas_event_list(cfg, store, read)
    assert again == []


def test_a_missing_gas_token_price_is_unavailable_not_a_cost(cfg):
    with pytest.raises(GasFetchError):
        gas_read(cfg, 0.05, utc_now(), None)


def test_no_gas_read_disarms_the_rule(cfg, store):
    events, armed = gas_event_list(cfg, store, None)
    assert events == []
    assert armed[-1].armed is False
    assert "no gas price" in armed[-1].reason


def test_config_overrides_both_settings(cfg):
    cfg.gas = {"chain": "bsc", "gas_units": 21000, "amount_usd": 50}
    assert settings(cfg) == ("bsc", 21000, 50.0)
