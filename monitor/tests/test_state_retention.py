"""Snapshot retention keeps the state database under the backup size limit."""

from datetime import datetime, timedelta, timezone

from monitor.store import DAILY_DAYS, HOURLY_DAYS, Store, iso


def test_prune_keeps_recent_hours_one_row_a_day_then_drops(tmp_path):
    now = datetime(2026, 12, 31, 20, 0, 0, tzinfo=timezone.utc)
    store = Store(tmp_path / "monitor.db")
    try:
        # Inside the hourly window: enough rows stay hourly.
        for hours in (3, 2, 1):
            store.record_snapshot(
                "defillama", "BTC", float(hours), "USD", iso(now - timedelta(hours=hours))
            )
        # Inside the daily window: three rows on one day become the last one.
        old_day = (now - timedelta(days=HOURLY_DAYS + 5)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        for hours, value in ((1, 10.0), (2, 20.0), (3, 30.0)):
            store.record_snapshot(
                "defillama", "BTC", value, "USD", iso(old_day + timedelta(hours=hours))
            )
        # Another key on the same day keeps its own row.
        store.record_snapshot(
            "defillama", "ETH", 1.0, "USD", iso(old_day + timedelta(hours=1))
        )
        # Past the daily window: dropped.
        store.record_snapshot(
            "defillama", "BTC", 99.0, "USD",
            iso(now - timedelta(days=DAILY_DAYS + 1)),
        )

        removed = store.prune_snapshots(now)

        rows = store.conn.execute(
            "SELECT source, key, time, value FROM snapshots ORDER BY time, id"
        ).fetchall()
    finally:
        store.close()

    recent = [r for r in rows if r["time"] >= iso(now - timedelta(days=1))]
    old = [r for r in rows if r["time"] < iso(now - timedelta(days=1))]
    assert [r["value"] for r in recent] == [3.0, 2.0, 1.0]
    assert [(r["key"], r["time"], r["value"]) for r in old] == [
        ("ETH", iso(old_day + timedelta(hours=1)), 1.0),
        ("BTC", iso(old_day + timedelta(hours=3)), 30.0),
    ]
    assert removed == 3


def test_prune_is_quiet_when_nothing_is_old(tmp_path):
    store = Store(tmp_path / "monitor.db")
    try:
        store.record_snapshot("defillama", "BTC", 1.0, "USD", iso(datetime.now(timezone.utc)))
        assert store.prune_snapshots() == 0
        assert store.conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 1
    finally:
        store.close()
