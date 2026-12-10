"""Phase 1 acceptance checks, one per promise the spec makes.

Run from the repo root:  monitor/.venv/bin/python -m pytest monitor/tests -q
pytest is in monitor/requirements-dev.txt, not the runtime venv: install it once
with  monitor/.venv/bin/python -m pip install -r monitor/requirements-dev.txt
No network and no real Telegram: every fetch and send is replaced here.

Rule events go through Notifier.deliver, not just evaluate(), because that is
the real loop: the alert is recorded first, so the cooldown and the hourly cap
see it exactly as they would in `monitor once`.
"""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from monitor import cli
from monitor.fetch.balances import BalanceFetchError
from monitor.fetch.lp import Position
from monitor.fetch.poolstats import SOURCE as POOL_SOURCE
from monitor.fetch.poolstats import PoolStats, PoolStatsError
from monitor.fetch.prices import PriceFetchError, Quote
from monitor.notify import Notifier
from monitor.rules import RULE_DEPEG, Event, evaluate
from monitor.store import SCHEMA_VERSION, Store, iso, parse_iso, utc_now


@pytest.fixture
def sender(monkeypatch) -> list[str]:
    """Capture outgoing messages instead of calling api.telegram.org."""
    sent: list[str] = []
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:TEST-TOKEN")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "76474111")
    monkeypatch.setattr(Notifier, "send_text", lambda self, text: sent.append(text))
    return sent


def quote(price: float, symbol: str = "USDT") -> Quote:
    return Quote(symbol=symbol, price=price, observed_at=utc_now())


def depeg_events(cfg, store, price: float) -> list[Event]:
    events, _ = evaluate(cfg, store, [quote(price)], portfolio=None)
    return [e for e in events if e.rule == RULE_DEPEG]


def deliver_depeg(cfg, store, price: float) -> list[str]:
    """Evaluate and deliver one price print; return the delivery outcomes."""
    return [d for _, d, _ in Notifier(cfg, store).deliver(depeg_events(cfg, store, price))]


# ------------------------------------------------------------ peg thresholds
@pytest.mark.parametrize(
    ("price", "expected"),
    [
        (0.996, []),             # 0.4% off peg: below the 0.5% warn line
        (0.994, ["warn"]),       # 0.6% off peg
        (1.006, ["warn"]),       # 0.6% above peg, same line in both directions
        (0.975, ["critical"]),   # 2.5% off peg: past the 2% critical line
    ],
)
def test_peg_thresholds(cfg, store, price, expected):
    assert [e.severity for e in depeg_events(cfg, store, price)] == expected


def test_peg_ignores_non_stable_tokens(cfg, store):
    events, _ = evaluate(cfg, store, [quote(0.90, symbol="BNB")], portfolio=None)
    assert events == []


# ---------------------------------------------------------- cooldown dedupe
def test_cooldown_dedupe_repeat_is_silent(sender, cfg, store):
    assert deliver_depeg(cfg, store, 0.994) == ["ok"]

    # The same print again, and another price in the same 0.5% bucket: silent.
    assert deliver_depeg(cfg, store, 0.994) == []
    assert deliver_depeg(cfg, store, 0.9935) == []
    assert len(sender) == 1


def test_worsening_deviation_speaks_inside_cooldown(sender, cfg, store):
    assert deliver_depeg(cfg, store, 0.994) == ["ok"]
    assert deliver_depeg(cfg, store, 0.988) == ["ok"]     # new bucket, same tier
    assert deliver_depeg(cfg, store, 0.970) == ["ok"]     # escalated to critical
    assert len(sender) == 3


# ------------------------------------------------------------- hourly cap
def test_hourly_cap_holds_the_overflow(sender, cfg, store):
    events = [
        Event(
            rule=RULE_DEPEG,
            severity="critical",
            fingerprint=f"depeg:TEST:{i}",
            message=f"event {i}",
        )
        for i in range(12)
    ]
    results = Notifier(cfg, store).deliver(events)

    assert len(sender) == 10
    assert [delivery for _, delivery, _ in results].count("capped") == 2
    assert store.sent_since("1970-01-01T00:00:00Z") == 10


# -------------------------------------------------- quiet hours / immediacy
def test_warn_peg_alert_is_not_held_in_quiet_hours(sender, cfg, store, monkeypatch):
    monkeypatch.setattr(Notifier, "in_quiet_hours", lambda self: True)
    # 0.994 is the warn tier; holding it would mean missing it, with no digest
    # to hold it for yet.
    assert deliver_depeg(cfg, store, 0.994) == ["ok"]
    assert len(sender) == 1


# --------------------------------------------------------- source-down path
def test_source_down_says_unavailable_and_arms_nothing(monkeypatch, capsys, cfg):
    def prices_down(_cfg):
        raise PriceFetchError("defillama unreachable after 3 attempts: ConnectionError")

    def balances_down(_cfg):
        raise BalanceFetchError("bsc rpc unreachable")

    monkeypatch.setattr(cli, "fetch_prices", prices_down)
    monkeypatch.setattr(cli, "fetch_balances", balances_down)

    assert cli.cmd_once(cfg) == 0
    out = capsys.readouterr().out

    assert "unavailable as of" in out
    assert "disarmed  stablecoin_depeg" in out
    assert "$0.00" not in out, "a failed fetch must not be shown as a zero"
    assert "balances    unavailable as of" in out

    with Store(cfg.db_path) as store:
        # Only this program's own markers: the portfolio basis and the block the
        # wallet-log watch starts from. A first scan skips nothing, so no gap row
        # is written. None of these is a fetched price or balance. No lp venue is
        # configured, so no lp marker is written either.
        assert store.snapshot_count() == 2
        assert store.latest_snapshot("scan_block", source="wallet_events") is not None
        assert store.latest_snapshot("scan_gap", source="wallet_events") is None
        assert store.latest_snapshot("total_value_usd", source="portfolio") is None
        assert store.failures("defillama") == 1
        assert store.failures("wallet:trust_wallet") == 1


# ------------------------------------------------------ incomplete lp reads
def lp_position(token_id: int, value: float | None) -> Position:
    return Position(
        token_id=token_id,
        pair="CAKE/USDT",
        pool=POOL,
        fee=2500,
        symbol0="CAKE",
        symbol1="USDT",
        tick_lower=6900,
        tick_upper=10950,
        tick=4391,
        liquidity=10**18,
        amount0=1.0,
        amount1=1.0,
        fees0=0.0,
        fees1=0.0,
        observed_at=utc_now(),
        value_usd=value,
        fees_usd=0.0 if value is not None else None,   # valued reads set both
    )


def four_positions(cfg):
    """The four configured positions, named so a short read is visible."""
    cfg.venues.extend(
        {"kind": "lp", "name": "pancake_v3", "pair": "CAKE/USDT", "token_id": tid}
        for tid in (1, 2, 3, 4)
    )
    return cfg


POOL = "0x7f51c8aaa6b0599abd16674e2b17fec7a9f674a1"


def priced_wallet(monkeypatch):
    monkeypatch.setattr(cli, "fetch_prices", lambda _cfg: ([quote(1.0)], []))
    monkeypatch.setattr(cli, "fetch_balances", lambda _cfg: {"USDT": 10.0})
    figures = PoolStats(tvl_usd=4_623_590.42, volume_usd_24h=116_013.42, fee_apr=0.015569)
    monkeypatch.setattr(cli, "fetch_pool_stats", lambda _cfg, _positions: ({POOL: figures}, []))


@pytest.mark.parametrize(
    ("positions", "read_issues", "value_issues", "partial_sum", "read_line", "detail"),
    [
        (
            [lp_position(i, 100.0) for i in (1, 2, 3)],
            ["#4 unavailable as of now: rpc timeout"],
            [],
            "$300.00",
            "3 of 4 position(s) read",
            "1 position(s) could not be read and 0 could not be priced",
        ),
        (
            [lp_position(i, 100.0 if i < 4 else None) for i in (1, 2, 3, 4)],
            [],
            ["#4 not valued: no USD price for CAKE"],
            "$400.00",
            "4 of 4 position(s) read",
            "0 position(s) could not be read and 1 could not be priced",
        ),
    ],
)
def test_an_incomplete_lp_read_reports_no_total(
    monkeypatch, capsys, cfg, positions, read_issues, value_issues, partial_sum,
    read_line, detail,
):
    cfg = four_positions(cfg)
    priced_wallet(monkeypatch)
    monkeypatch.setattr(cli, "fetch_positions", lambda _cfg: (positions, read_issues))
    monkeypatch.setattr(cli, "apply_prices", lambda read, quotes: value_issues)

    assert cli.cmd_once(cfg) == 0
    out = capsys.readouterr().out

    assert read_line in out
    assert detail in out
    assert partial_sum not in out, "a partial lp value must not be summed"
    assert "portfolio   wallet only this run; lp value is unavailable, so no total" in out

    with Store(cfg.db_path) as store:
        assert store.latest_snapshot("total_value_usd", source="portfolio") is None
        marker = store.latest_snapshot("positions_complete", source="pancake_v3")
        assert marker is not None and not int(marker["value"])

    # status must not present an older total as current either.
    assert cli.cmd_status(cfg) == 0
    assert "the last lp read was incomplete" in capsys.readouterr().out


def test_complete_lp_read_records_wallet_plus_lp_total(monkeypatch, capsys, cfg):
    cfg = four_positions(cfg)
    priced_wallet(monkeypatch)
    monkeypatch.setattr(
        cli, "fetch_positions",
        lambda _cfg: ([lp_position(i, 100.0) for i in (1, 2, 3, 4)], []),
    )
    monkeypatch.setattr(cli, "apply_prices", lambda positions, quotes: [])

    assert cli.cmd_once(cfg) == 0
    out = capsys.readouterr().out
    assert "4 of 4 position(s) read" in out
    assert "$10.00 wallet + $400.00 lp = $410.00" in out
    assert "24h vol $116.0K · tvl $4.62M · fee apr 1.56%" in out

    with Store(cfg.db_path) as store:
        total = store.latest_snapshot("total_value_usd", source="portfolio")
        assert total is not None and float(total["value"]) == pytest.approx(410.0)
        # Four positions, one pool: the figures are stored once, not per position.
        stored = store.conn.execute(
            "SELECT COUNT(*) AS n FROM snapshots"
            " WHERE key IN ('volume_usd_24h','tvl_usd','fee_apr')"
        ).fetchone()["n"]
        assert stored == 3, "one set of figures per pool"
        assert store.snapshot_count(f"pools:{POOL}") == 3
        assert store.has_snapshot("in_range", "lp:%:1"), "position rows name their pool"

    # status shows the same figures beside every position in that pool.
    assert cli.cmd_status(cfg) == 0
    assert "24h vol $116.0K · tvl $4.62M · fee apr 1.56%" in capsys.readouterr().out


def test_a_read_that_finds_no_position_clears_the_last_total(monkeypatch, capsys, cfg):
    cfg = four_positions(cfg)
    priced_wallet(monkeypatch)
    monkeypatch.setattr(cli, "apply_prices", lambda read, quotes: [])

    # One poll every 15 minutes, so each run's rows have their own timestamp.
    ticks = {"n": 0}
    base = parse_iso(utc_now())

    def now():
        ticks["n"] += 1
        return iso(base + timedelta(minutes=15 * ticks["n"]))

    monkeypatch.setattr(cli, "utc_now", now)
    held = lambda _cfg: ([lp_position(i, 100.0) for i in (1, 2, 3, 4)], [])  # noqa: E731
    monkeypatch.setattr(cli, "fetch_positions", held)

    assert cli.cmd_once(cfg) == 0
    with Store(cfg.db_path) as store:
        marker = store.latest_snapshot("positions_complete", source="pancake_v3")
        assert marker is not None and int(marker["value"]) == 1

    # The next fetch succeeds but the wallet holds nothing: not a complete read.
    monkeypatch.setattr(cli, "fetch_positions", lambda _cfg: ([], []))
    assert cli.cmd_once(cfg) == 0
    assert "no lp position is held in the configured venues" in capsys.readouterr().out

    with Store(cfg.db_path) as store:
        marker = store.latest_snapshot("positions_complete", source="pancake_v3")
        assert marker is not None and int(marker["value"]) == 0

    assert cli.cmd_status(cfg) == 0
    status = capsys.readouterr().out
    assert "the last lp read was incomplete" in status
    assert "$410.00" not in status, "an old total must not read as current"

    # A later complete read clears it and stores a total again.
    monkeypatch.setattr(cli, "fetch_positions", held)
    assert cli.cmd_once(cfg) == 0
    with Store(cfg.db_path) as store:
        marker = store.latest_snapshot("positions_complete", source="pancake_v3")
        assert marker is not None and int(marker["value"]) == 1

    assert cli.cmd_status(cfg) == 0
    restored = capsys.readouterr().out
    assert "the last lp read was incomplete" not in restored
    assert "$410.00" in restored


def test_a_wallet_only_config_totals_the_wallet_and_keeps_no_lp_marker(
    monkeypatch, capsys, cfg
):
    priced_wallet(monkeypatch)
    monkeypatch.setattr(cli, "fetch_positions", lambda _cfg: ([], []))
    # A marker an older version wrote; this config must not inherit its verdict.
    with Store(cfg.db_path) as store:
        store.record_snapshot(
            "pancake_v3", "positions_complete", 0, "BOOL", "2026-11-01T00:00:00Z"
        )

    # No lp venue exists, so the lp half is a real zero, not a gap.
    assert cli.cmd_once(cfg) == 0
    out = capsys.readouterr().out
    assert "no lp venue in config.yaml" in out
    assert "$10.00 wallet only (no lp venue configured) = $10.00" in out

    with Store(cfg.db_path) as store:
        total = store.latest_snapshot("total_value_usd", source="portfolio")
        assert total is not None and float(total["value"]) == pytest.approx(10.0)
        stored = store.conn.execute(
            "SELECT COUNT(*) AS n FROM snapshots WHERE key = 'positions_complete'"
        ).fetchone()["n"]
        assert stored == 1, "no new lp marker on top of the old one"

    assert cli.cmd_status(cfg) == 0
    status = capsys.readouterr().out
    assert "$10.00" in status and "(wallet only, no lp venue configured)" in status
    assert "the last lp read was incomplete" not in status
    # Line-anchored: the rules section names the same gap, as a disarm reason.
    assert "\n  no lp venue in config.yaml" in status


def test_a_pool_stats_outage_never_shows_the_old_figures(monkeypatch, capsys, cfg):
    cfg = four_positions(cfg)
    priced_wallet(monkeypatch)
    monkeypatch.setattr(
        cli, "fetch_positions", lambda _cfg: ([lp_position(i, 100.0) for i in (1, 2, 3, 4)], [])
    )
    monkeypatch.setattr(cli, "apply_prices", lambda read, quotes: [])

    # A previous run stored figures; this run's api call fails.
    with Store(cfg.db_path) as store:
        old = iso(parse_iso(utc_now()) - timedelta(hours=1))
        for key, value in (("volume_usd_24h", 123456.0), ("tvl_usd", 654321.0),
                           ("fee_apr", 0.42)):
            store.record_snapshot(f"pools:{POOL}", key, value, "USD", old)

    def api_down(_cfg, _positions):
        raise PoolStatsError("CAKE/USDT unreachable after 3 attempts: ConnectionError: dns")

    monkeypatch.setattr(cli, "fetch_pool_stats", api_down)

    assert cli.cmd_once(cfg) == 0
    out = capsys.readouterr().out
    assert "pool stats  unavailable as of" in out
    assert "unreachable after 3 attempts" in out
    assert "24h vol, tvl and fee apr unavailable as of" in out
    for stale in ("$123.5K", "$654.3K", "42.00%"):
        assert stale not in out, f"an old figure ({stale}) was carried forward"

    assert cli.cmd_status(cfg) == 0
    status = capsys.readouterr().out
    assert "24h vol, tvl and fee apr unavailable as of" in status
    assert "pancakeswap_pools" in status and "FAIL 1x" in status
    for stale in ("$123.5K", "$654.3K", "42.00%"):
        assert stale not in status, f"an old figure ({stale}) was carried forward"

    with Store(cfg.db_path) as store:
        assert store.failures(POOL_SOURCE) == 1


def test_a_database_from_before_pool_named_sources_is_migrated_once(cfg):
    now = utc_now()
    with Store(cfg.db_path) as store:
        # Left by a version whose position sources were `lp:<token_id>`.
        store.record_snapshot("lp:4392016", "tick", 100, "TICK", now)
        store.record_snapshot("lp:4392016", "in_range", 1, "BOOL", now)
        store.record_snapshot(f"lp:{POOL}:7", "tick", 100, "TICK", now)
        store.conn.execute("PRAGMA user_version=0")
        store.conn.commit()

    with Store(cfg.db_path) as store:
        assert store.snapshot_count("lp:4392016") == 0, "the old naming is dropped"
        assert store.snapshot_count(f"lp:{POOL}:7") == 1, "current rows are kept"
        assert store.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_a_database_several_versions_behind_runs_every_migration_step(cfg):
    """A jump from version 0 must run both steps, not stop after the first.

    Each step writes its own number, so the next one still finds the database
    behind it. Built by hand, because Store would create `sent_at` itself and
    hide whether the second step ran.
    """
    now = utc_now()
    raised = iso(parse_iso(now) - timedelta(hours=3))
    Path(cfg.db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(cfg.db_path)
    conn.executescript(
        """
        CREATE TABLE snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT, time TEXT NOT NULL,
            source TEXT NOT NULL, key TEXT NOT NULL, value REAL NOT NULL,
            unit TEXT NOT NULL, recorded_at TEXT NOT NULL,
            UNIQUE (source, key, time)
        );
        CREATE TABLE alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT, time TEXT NOT NULL,
            rule TEXT NOT NULL, severity TEXT NOT NULL, message TEXT NOT NULL,
            fingerprint TEXT NOT NULL, delivered INTEGER NOT NULL DEFAULT 0,
            delivery TEXT
        );
        """
    )
    conn.execute(
        "INSERT INTO snapshots (time, source, key, value, unit, recorded_at)"
        " VALUES (?, 'lp:4392016', 'tick', 100, 'TICK', ?)",
        (now, now),
    )
    conn.execute(
        "INSERT INTO alerts"
        " (time, rule, severity, message, fingerprint, delivered, delivery)"
        " VALUES (?, 'peg_depeg', 'critical', 'USDT slipped', 'fp:old', 1, 'ok')",
        (raised,),
    )
    conn.commit()
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
    conn.close()

    with Store(cfg.db_path) as store:
        assert store.snapshot_count("lp:4392016") == 0, "step 1 ran"
        columns = {row["name"] for row in store.conn.execute("PRAGMA table_info(alerts)")}
        assert "sent_at" in columns, "step 2 ran"
        sent_at = store.conn.execute(
            "SELECT sent_at FROM alerts WHERE fingerprint='fp:old'"
        ).fetchone()["sent_at"]
        assert sent_at == raised, "step 2 backfilled the raise time"
        assert store.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_status_prints_only_sources_that_name_a_position(cfg, capsys):
    now = utc_now()
    cfg.venues.append(
        {"kind": "lp", "name": "pancake_v3", "pair": "CAKE/USDT", "token_id": 7}
    )
    with Store(cfg.db_path) as store:
        for key, value in (("tick", 100), ("in_range", 1)):
            store.record_snapshot(f"lp:{POOL}:7", key, value, "TICK", now)
        # Each of these reaches the printer but is not a source this version writes.
        for source in ("lp:0xdeadbeef:7", "lp:0xdeadbeef", "lp:0xdeadbeef:notanumber"):
            store.record_snapshot(source, "tick", 1, "TICK", now)

    assert cli.cmd_status(cfg) == 0
    out = capsys.readouterr().out
    assert out.count("\n  #") == 1, out
    assert "CAKE/USDT" in out
    assert "no lp position has been read yet" not in out


def test_status_says_unavailable_when_no_stored_source_is_a_position(cfg, capsys):
    four_positions(cfg)
    with Store(cfg.db_path) as store:
        store.conn.execute(
            "INSERT INTO snapshots (time, source, key, value, unit, recorded_at)"
            " VALUES (?, 'lp:4392016', 'tick', 100, 'TICK', ?)",
            (utc_now(), utc_now()),
        )
        store.conn.commit()

    assert cli.cmd_status(cfg) == 0
    out = capsys.readouterr().out
    assert "no lp position has been read yet" in out
    assert "\n  #" not in out


def test_balance_rule_fires_on_second_failure(cfg, store):
    store.mark_failure("wallet:trust_wallet", "rpc timeout")
    first, _ = evaluate(cfg, store, [], None)
    assert [e.rule for e in first] == [], "one failure must stay silent"

    store.mark_failure("wallet:trust_wallet", "rpc timeout")
    second, _ = evaluate(cfg, store, [], None)
    assert [(e.rule, e.severity) for e in second] == [("balance_fetch_failed", "critical")]
