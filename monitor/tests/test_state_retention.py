"""Snapshot retention keeps the state database under the backup size limit."""

from datetime import datetime, timedelta, timezone

from monitor.store import DAILY_DAYS, FULL_DAYS, HOURLY_DAYS, Store, iso


def test_prune_keeps_a_week_full_then_hourly_daily_and_drops(tmp_path):
    now = datetime(2026, 12, 31, 20, 0, 0, tzinfo=timezone.utc)
    store = Store(tmp_path / "monitor.db")
    try:
        # Inside FULL_DAYS: every poll row stays.
        for hours in (3, 2, 1):
            store.record_snapshot(
                "defillama", "BTC", float(hours), "USD", iso(now - timedelta(hours=hours))
            )
        # Inside the hourly tier (FULL_DAYS to HOURLY_DAYS): the last row of
        # each hour per source and key stays, other rows in that hour go.
        store.record_snapshot(
            "defillama", "BTC", 10.0, "USD", "2026-12-24T19:10:00Z"
        )
        store.record_snapshot(
            "defillama", "BTC", 20.0, "USD", "2026-12-24T19:40:00Z"
        )
        store.record_snapshot(
            "defillama", "BTC", 30.0, "USD", "2026-12-24T18:10:00Z"
        )
        store.record_snapshot(
            "defillama", "ETH", 1.0, "USD", "2026-12-24T19:10:00Z"
        )
        # Inside the daily tier (HOURLY_DAYS to DAILY_DAYS): one row per day.
        old_day = (now - timedelta(days=HOURLY_DAYS + 5)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        for hours, value in ((1, 10.0), (2, 20.0), (3, 30.0)):
            store.record_snapshot(
                "defillama", "BTC", value, "USD", iso(old_day + timedelta(hours=hours))
            )
        # Past DAILY_DAYS: dropped.
        store.record_snapshot(
            "defillama", "BTC", 99.0, "USD",
            iso(now - timedelta(days=DAILY_DAYS + 1)),
        )
        # Old run rows and digest texts go too; recent ones stay.
        old_at = iso(now - timedelta(days=DAILY_DAYS + 1))
        recent_at = iso(now - timedelta(days=1))
        store.conn.execute(
            "INSERT INTO runs (started_at, finished_at, ok, failed_sources)"
            " VALUES (?, ?, 1, ''), (?, ?, 1, '')",
            (old_at, old_at, recent_at, recent_at),
        )
        store.conn.execute(
            "INSERT INTO digests (sent_at, body) VALUES (?, 'old'), (?, 'new')",
            (old_at, recent_at),
        )
        store.conn.commit()

        removed = store.prune_snapshots(now)

        rows = store.conn.execute(
            "SELECT source, key, time, value FROM snapshots ORDER BY time, id"
        ).fetchall()
        run_times = [
            r["started_at"] for r in store.conn.execute("SELECT started_at FROM runs")
        ]
        digest_bodies = [
            r["body"] for r in store.conn.execute("SELECT body FROM digests")
        ]
    finally:
        store.close()

    full_start = iso(now - timedelta(days=FULL_DAYS))
    hourly_start = iso(now - timedelta(days=HOURLY_DAYS))
    recent = [r for r in rows if r["time"] >= "2026-12-31T00:00:00Z"]
    hourly_tier = [r for r in rows if hourly_start <= r["time"] < full_start]
    daily_tier = [r for r in rows if r["time"] < hourly_start]

    assert [r["value"] for r in recent] == [3.0, 2.0, 1.0]
    assert [(r["key"], r["time"], r["value"]) for r in hourly_tier] == [
        ("BTC", "2026-12-24T18:10:00Z", 30.0),
        ("ETH", "2026-12-24T19:10:00Z", 1.0),
        ("BTC", "2026-12-24T19:40:00Z", 20.0),
    ]
    assert [(r["key"], r["time"], r["value"]) for r in daily_tier] == [
        ("BTC", iso(old_day + timedelta(hours=3)), 30.0),
    ]
    assert run_times == [recent_at]
    assert digest_bodies == ["new"]
    # 1 rolled up in the hourly tier, 2 in the daily tier, 1 past DAILY_DAYS,
    # 1 old run, 1 old digest.
    assert removed == 6


def test_prune_is_quiet_when_nothing_is_old(tmp_path):
    store = Store(tmp_path / "monitor.db")
    try:
        store.record_snapshot("defillama", "BTC", 1.0, "USD", iso(datetime.now(timezone.utc)))
        assert store.prune_snapshots() == 0
        assert store.conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 1
    finally:
        store.close()
