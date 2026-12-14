"""When a scheduled digest is due: the local clock decides, not the cron hour.

The cron is hourly and in UTC. `digest_at` is a wall-clock time in a zone that
moves with daylight saving, so `--if-due` has to read that zone's clock and stop
at one digest a day. These tests pass the clock in, so they do not depend on when
they run.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from monitor.cli import DIGEST_MIN_HOURS, digest_due
from monitor.store import Store, iso, utc_now


def _sent(cfg, hours_ago: float) -> None:
    """A digest that Telegram accepted this long ago."""
    stamp = iso(datetime.now(timezone.utc) - timedelta(hours=hours_ago))
    with Store(cfg.db_path) as store:
        store.record_snapshot("digest", "sent", 1, "COUNT", stamp)


def test_before_digest_at_nothing_is_sent(cfg, store):
    cfg.schedule.digest_at = "08:00"
    due, why = digest_due(cfg, store, now=datetime(2026, 12, 14, 7, 59))
    assert due is False
    assert "08:00" in why


def test_the_first_run_after_digest_at_sends(cfg, store):
    cfg.schedule.digest_at = "08:00"
    due, why = digest_due(cfg, store, now=datetime(2026, 12, 14, 8, 0))
    assert due is True
    assert why == ""


def test_a_second_run_an_hour_later_does_not_send_again(cfg, store):
    """The job starts hourly, so this is the ordinary case, not the odd one."""
    cfg.schedule.digest_at = "08:00"
    _sent(cfg, hours_ago=1)
    due, why = digest_due(cfg, store, now=datetime(2026, 12, 14, 9, 0))
    assert due is False
    assert "already sent" in why


def test_a_missed_day_is_still_sent_late(cfg, store):
    """A dropped 08:00 slot must cost an hour, not the digest."""
    cfg.schedule.digest_at = "08:00"
    _sent(cfg, hours_ago=DIGEST_MIN_HOURS + 1)
    due, _ = digest_due(cfg, store, now=datetime(2026, 12, 15, 9, 0))
    assert due is True


def test_the_timezone_moves_the_hour(cfg, store):
    """08:00 London is 07:00 UTC in July, and 08:00 UTC in December."""
    cfg.schedule.digest_at = "08:00"
    cfg.schedule.digest_timezone = "Europe/London"
    summer = datetime(2026, 7, 14, 8, 5, tzinfo=timezone.utc)     # 09:05 BST
    winter = datetime(2026, 12, 14, 7, 30, tzinfo=timezone.utc)   # 07:30 GMT
    assert digest_due(cfg, store, now=summer)[0] is True
    assert digest_due(cfg, store, now=winter)[0] is False


def test_an_unreadable_digest_at_does_not_swallow_the_digest(cfg, store):
    cfg.schedule.digest_at = "8am"
    due, _ = digest_due(cfg, store, now=datetime(2026, 12, 14, 0, 1))
    assert due is True
