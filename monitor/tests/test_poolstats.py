"""Per-pool figures from PancakeSwap's pools API: matching, gaps and failures.

No network: the JSON below is that API's own shape for these pools, kept here so
the parsing and the pool matching are pinned to what the source actually returns.
"""

from __future__ import annotations

import pytest

from monitor.config import Token
from monitor.fetch import poolstats
from monitor.fetch.lp import Position
from monitor.fetch.poolstats import PoolStatsError, fetch_pool_stats
from monitor.store import utc_now

POOL = "0x7f51c8aaa6b0599abd16674e2b17fec7a9f674a1"
OTHER_POOL = "0x8ec186cd1ad51c380bd23fde29f852226647616c"


def position(pool: str = POOL) -> Position:
    return Position(
        token_id=5392016,
        pair="CAKE/USDT",
        pool=pool,
        fee=2500,
        symbol0="CAKE",
        symbol1="USDT",
        tick_lower=2250,
        tick_upper=13250,
        tick=4391,
        liquidity=425864300236025461047,
        amount0=0.0,
        amount1=0.0,
        fees0=0.0,
        fees1=0.0,
        observed_at=utc_now(),
    )


def cake_in(cfg):
    """The fixture keeps BNB and USDT only; this pair needs CAKE's contract too."""
    cfg.tokens.append(
        Token(
            symbol="CAKE",
            price_id="bsc:0x0E09FaBB73Bd3Ade0a17ECC321fD13a19e81cE82",
            decimals=18,
            contract="0x0E09FaBB73Bd3Ade0a17ECC321fD13a19e81cE82",
        )
    )
    return cfg


class FakeResponse:
    def __init__(self, rows):
        self._rows = rows

    def raise_for_status(self) -> None:
        pass

    def json(self) -> dict:
        return {"rows": self._rows}


def row(pool: str, tvl: str = "4623590.423503345",
        volume: str = "116013.417268172894151", apr: str = "0.015568884094291759") -> dict:
    return {"id": pool, "tvlUSD": tvl, "volumeUSD24h": volume, "apr24h": apr}


def test_figures_come_from_the_row_for_this_pool(monkeypatch, cfg):
    # Two v3 pools on the same pair: only the position's own pool may be used.
    calls: list[dict] = []

    def fake_get(url, params=None, timeout=None, headers=None):
        calls.append(params)
        return FakeResponse([row(OTHER_POOL, tvl="182741.97"), row(POOL)])

    monkeypatch.setattr(poolstats.requests, "get", fake_get)
    stats, issues = fetch_pool_stats(cake_in(cfg), [position()])

    assert issues == []
    assert calls[0]["protocols"] == "v3" and calls[0]["chains"] == "bsc"
    assert stats[POOL].tvl_usd == pytest.approx(4623590.4235)
    assert stats[POOL].volume_usd_24h == pytest.approx(116013.4173)
    assert stats[POOL].fee_apr == pytest.approx(0.0155688841)


def test_one_missing_pool_is_an_issue_and_the_others_are_kept(monkeypatch, cfg):
    monkeypatch.setattr(
        poolstats.requests, "get", lambda *a, **k: FakeResponse([row(POOL)])
    )
    stats, issues = fetch_pool_stats(cake_in(cfg), [position(), position(OTHER_POOL)])

    assert set(stats) == {POOL}
    assert len(issues) == 1 and OTHER_POOL in issues[0]


def test_a_dead_api_raises_and_never_invents_a_figure(monkeypatch, cfg):
    monkeypatch.setattr(poolstats.time, "sleep", lambda _seconds: None)

    def dead(*args, **kwargs):
        raise ConnectionError("name resolution failed")

    monkeypatch.setattr(poolstats.requests, "get", dead)

    with pytest.raises(PoolStatsError) as exc:
        fetch_pool_stats(cake_in(cfg), [position()])

    assert "CAKE/USDT unreachable" in str(exc.value)
    assert "ConnectionError" in str(exc.value)


def test_a_malformed_row_is_an_issue_not_a_zero(monkeypatch, cfg):
    monkeypatch.setattr(
        poolstats.requests,
        "get",
        lambda *a, **k: FakeResponse([row(POOL, apr="-1")]),
    )

    with pytest.raises(PoolStatsError) as exc:
        fetch_pool_stats(cake_in(cfg), [position()])

    assert "malformed row" in str(exc.value) and "apr24h" in str(exc.value)


def test_a_pair_with_no_contract_in_config_is_an_issue(cfg):
    # No CAKE token configured, so the pair cannot even be addressed.
    with pytest.raises(PoolStatsError) as exc:
        fetch_pool_stats(cfg, [position()])

    assert "no contract in config tokens for CAKE" in str(exc.value)
