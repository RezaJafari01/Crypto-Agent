"""Shared fixtures: no network, no real config.yaml, no real Telegram."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from monitor.config import Config, Schedule, Thresholds, Token, Wallet  # noqa: E402
from monitor.fetch.lp import Position  # noqa: E402
from monitor.store import Store, utc_now  # noqa: E402


@pytest.fixture
def cfg(tmp_path) -> Config:
    """monitor/config.yaml's phase 1 settings, assembled without reading the file."""
    return Config(
        path=tmp_path / "config.yaml",
        base_currency="USD",
        wallets=[
            Wallet(
                chain="bsc",
                address="0xc412556E132418aE4b50071e4C9752068A7Ef3Ab",
                label="trust_wallet",
                configured=True,
            )
        ],
        venues=[],
        tokens=[
            Token(symbol="BNB", price_id="coingecko:binancecoin", decimals=18),
            Token(
                symbol="USDT",
                price_id="bsc:0x55d398326f99059fF775485246999027B3197955",
                contract="0x55d398326f99059fF775485246999027B3197955",
                decimals=18,
                stable=True,
            ),
        ],
        thresholds=Thresholds(
            peg_warn=0.005,
            peg_critical=0.02,
            portfolio_move_24h=0.10,
            balance_failures_to_alert=2,
            max_alerts_per_hour=10,
            cooldown_minutes=60,
            lp_range_margin_ticks=100,
            lp_apr_drop_fraction=0.5,
            lp_apr_drop_points=0.005,
            lp_apr_hold_reads=4,
        ),
        schedule=Schedule(
            poll_minutes=15,
            digest_at="08:00",
            digest_timezone="UTC",
            quiet_hours="",
        ),
        price_source={
            "name": "defillama",
            "url": "https://coins.llama.fi/prices/current",
            "timeout_seconds": 10,
            "retries": 2,
        },
        db_path=tmp_path / "monitor.db",
    )


@pytest.fixture
def position():
    """A Position factory seeded with a real CAKE/USDT position read from the chain."""

    def make(**overrides) -> Position:
        values = dict(
            token_id=5391533,
            pair="CAKE/USDT",
            pool="0x7f51c8aaa6b0599abd16674e2b17fec7a9f674a1",
            fee=2500,
            symbol0="CAKE",
            symbol1="USDT",
            tick_lower=6900,
            tick_upper=10950,
            tick=4391,
            liquidity=476211057591968836033,
            amount0=0.0,
            amount1=0.0,
            fees0=0.0,
            fees1=0.0,
            observed_at=utc_now(),
        )
        values.update(overrides)
        return Position(**values)

    return make


@pytest.fixture
def store(cfg) -> Store:
    with Store(cfg.db_path) as opened:
        yield opened
