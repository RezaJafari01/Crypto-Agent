"""The poll log goes into a public Actions run, so it never shows a full id."""

import dataclasses

import pytest

from monitor import cli
from monitor.fetch import lp
from monitor.fetch import wallet_events as lp_wallet_events
from monitor.fetch.lp import Position, short_id
from monitor.store import Store, utc_now


def test_position_line_hides_the_full_token_id(position):
    pos = position(
        token_id=4391533,
        pair="CAKE/USDT",
        tick_lower=6900,
        tick_upper=10950,
        tick=4391,
        value_usd=83.63,
        fees_usd=1.47,
        held_by="0x556bc1e8d4f0a2ae2f5f6f4c4b2f3f7f5e86d59e",
    )
    line = cli._position_line(pos)

    assert "4391533" not in line
    assert line.startswith("#…1533")
    assert "CAKE/USDT" in line
    assert "out of range" in line
    assert "$83.63" in line
    assert "fees $1.47" in line
    assert "tick 4391 · band 6900…10950" in line
    assert "held by 0x556b…d59e" in line


def test_short_id_keeps_four_digits_for_short_ids():
    assert short_id(42) == "…0042"
    assert short_id(4392016) == "…2016"


def test_an_unreadable_position_is_named_without_its_full_id(cfg, monkeypatch):
    # Two venues, one fails: the poll prints the issue beside the good position.
    venues = [
        {"kind": "lp", "token_id": 4392016},
        {"kind": "lp", "token_id": 4391533},
    ]
    cfg = dataclasses.replace(cfg, venues=venues)
    monkeypatch.setattr(lp.rpc, "endpoints", lambda _cfg=None: ["http://rpc.test"])

    def read(_cfg, venue, _symbols, _url, _timeout, _retries):
        if venue["token_id"] == 4392016:
            raise lp.rpc.RpcError("rpc timeout")
        return Position(
            token_id=4391533, pair="CAKE/USDT", pool="0x" + "1" * 40, fee=2500,
            symbol0="CAKE", symbol1="USDT", tick_lower=6900, tick_upper=10950,
            tick=4391, liquidity=1, amount0=0.0, amount1=0.0, fees0=0.0, fees1=0.0,
            observed_at="2026-12-15T00:00:00Z",
        )

    monkeypatch.setattr(lp, "_read_position", read)
    positions, issues = lp.fetch_positions(cfg)

    assert [p.token_id for p in positions] == [4391533]
    assert len(issues) == 1
    assert issues[0].startswith("#…2016 unavailable as of ")
    assert "4392016" not in issues[0]


def test_an_unvalued_position_is_named_without_its_full_id(position):
    # No quote for CAKE: apply_prices leaves the value unset and reports why.
    pos = position(token_id=4392016, symbol0="CAKE", symbol1="USDT")
    issues = lp.apply_prices([pos], [])

    assert len(issues) == 1
    assert issues[0] == "#…2016 not valued: no USD price for CAKE, no USD price for USDT"
    assert "4392016" not in issues[0]


def test_the_poll_log_names_the_age_of_the_restored_database(cfg, store, capsys):
    cli._report_state_age(cfg, store)
    assert "state       empty database" in capsys.readouterr().out

    store.mark_success("defillama")
    store.conn.execute(
        "UPDATE fetch_status SET updated_at='2026-01-01T00:00:00Z'"
    )
    store.conn.commit()
    cli._report_state_age(cfg, store)
    line = capsys.readouterr().out
    assert "state       restored database last written" in line
    assert "2026-01-01T00:00:00Z" in line
    assert "h ago" in line

    # A newer write in another state table wins over the old fetch_status row.
    store.record_snapshot("portfolio", "total_value_usd", 615.36, "USD", utc_now())
    cli._report_state_age(cfg, store)
    line = capsys.readouterr().out
    assert "2026-01-01T00:00:00Z" not in line
    assert "0.0h ago" in line


def test_a_stale_state_in_actions_is_a_gap(cfg, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    with Store(cfg.db_path) as store:
        store.mark_success("defillama")
        store.conn.execute(
            "UPDATE fetch_status SET updated_at='2026-01-01T00:00:00Z'"
        )
        store.conn.commit()
        problem = cli._report_state_age(cfg, store)
    assert problem is not None
    assert problem.startswith("state (") and problem.endswith("h old)")


def test_an_empty_state_in_actions_is_a_gap(cfg, monkeypatch, capsys):
    # A missed cache restore leaves an empty database, so the database itself
    # is the evidence; no file check is needed.
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    with Store(cfg.db_path) as store:
        problem = cli._report_state_age(cfg, store)
    assert problem == "state (empty database)"
    assert "state cache restore missed" in capsys.readouterr().out


def test_a_local_empty_database_is_not_a_state_gap(cfg, monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    with Store(cfg.db_path) as store:
        assert cli._report_state_age(cfg, store) is None


def test_a_wallet_log_failure_names_the_position_without_its_full_id(cfg, monkeypatch):
    # A position whose transfer log fails lands in the poll's "wallet logs
    # unavailable" line: same public log, so the id is masked there too.
    def out_of_range(*_args, **_kwargs):
        raise lp.rpc.RpcError("pruned history unavailable")

    monkeypatch.setattr("monitor.fetch.wallet_events.rpc.logs", out_of_range)

    with pytest.raises(lp_wallet_events.WalletEventsError) as exc:
        lp_wallet_events.scan(cfg, [4392016], 10, 20)

    message = str(exc.value)
    assert "#…2016: pruned history unavailable" in message
    assert "4392016" not in message
