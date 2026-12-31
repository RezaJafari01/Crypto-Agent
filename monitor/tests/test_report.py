"""The 7-day dry-run report (spec 5.10): coverage, gaps, rules, read-only."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from monitor import cli
from monitor.report import (
    BOOKKEEPING_KEYS,
    RULE_CONDITIONS,
    build_report,
    parse_end,
)
from monitor.rules import RULE_DEPEG
from monitor.store import Store, iso, parse_iso, utc_now

END = datetime(2026, 12, 20, 0, 0, 0, tzinfo=timezone.utc)
START = END - timedelta(days=7)


def add_reading(store: Store, when: datetime, source="defillama", key="USDT", value=1.0):
    """A fetched row whose recorded_at is when the run stored it."""
    stamp = iso(when)
    store.record_snapshot(source, key, value, "USD", stamp)
    store.conn.execute(
        "UPDATE snapshots SET recorded_at=? WHERE source=? AND key=? AND time=?",
        (stamp, source, key, stamp),
    )
    store.conn.commit()


def seed_hourly(store: Store, skip_hours=(), end=END, start=START):
    """One reading an hour at :17, plus one just before the window opens."""
    add_reading(store, start - timedelta(minutes=43))
    hours = int((end - start).total_seconds() // 3600)
    for hour in range(hours):
        if hour in skip_hours:
            continue
        add_reading(store, start + timedelta(hours=hour, minutes=17), value=0.999)


def test_parse_end_accepts_a_date_an_iso_time_or_nothing():
    assert parse_end("2026-12-20") == END
    assert parse_end("2026-12-20T00:00:00Z") == END
    assert isinstance(parse_end(None), datetime)


def test_a_full_hourly_window_passes_coverage_and_has_no_gap(cfg):
    with Store(cfg.db_path) as store:
        seed_hourly(store)
        report = build_report(cfg, store, days=7, end=END)

    assert "1. Observed coverage: PASS" in report.text
    assert "168 of 168 hours observed (floor 140" in report.text
    assert "no unobserved stretch longer than one hour" in report.text
    assert report.passed, report.text
    assert "VERDICT: PASS" in report.text


def test_unobserved_stretches_are_listed_with_cause_and_bucket_counts(cfg):
    with Store(cfg.db_path) as store:
        # Hours 50-51 empty with no poll run; hours 100-102 empty with a poll
        # marker inside, which means the poll ran and every read failed.
        seed_hourly(store, skip_hours={50, 51, 100, 101, 102})
        gap_marker = START + timedelta(hours=100, minutes=30)
        store.conn.execute(
            "INSERT INTO snapshots (time, source, key, value, unit, recorded_at)"
            " VALUES (?, 'poll', 'last_run', 1, 'STAMP', ?)",
            (iso(gap_marker), iso(gap_marker)),
        )
        store.conn.commit()
        report = build_report(cfg, store, days=7, end=END)

    # The first reading after a gap is also outside the spacing rule, so the
    # stretch is measured from the last good read to the first good read after.
    assert "161 of 168 hours observed" in report.text
    assert "3.0h — inferred cause: no poll ran inside the gap" in report.text
    assert "4.0h — inferred cause: poll ran 1 time(s) inside the gap but no source returned data" in report.text
    assert report.passed, report.text


def test_gap_ledger_prints_causes_as_an_attestation_not_a_check(cfg):
    with Store(cfg.db_path) as store:
        seed_hourly(store, skip_hours={50, 51})
        report = build_report(cfg, store, days=7, end=END)
    assert "2. Gap ledger: ATTEST" in report.text
    assert "ATTESTATION ONLY — not machine-checked: the database stores no cause" in report.text
    assert "inferred from poll last_run markers, not recorded causes" in report.text
    assert "inferred cause: no poll ran inside the gap" in report.text
    assert "a stretch with no cause fails" not in report.text
    assert report.passed, report.text


def test_coverage_below_140_hours_fails_the_report(cfg):
    with Store(cfg.db_path) as store:
        seed_hourly(store, skip_hours=set(range(40, 70)))   # 30 hours missing
        report = build_report(cfg, store, days=7, end=END)

    assert "137 of 168 hours observed (floor 140" in report.text
    assert "1. Observed coverage: FAIL" in report.text
    assert not report.passed
    assert "VERDICT: FAIL" in report.text


def test_every_rule_is_accounted_for_with_evidence(cfg):
    with Store(cfg.db_path) as store:
        seed_hourly(store)
        store.record_alert(
            RULE_DEPEG, "critical", "USDT is off peg", "depeg:USDT:critical:0"
        )
        store.conn.execute(
            "UPDATE alerts SET time=? WHERE id=1", (iso(END - timedelta(hours=2)),)
        )
        store.conn.commit()
        store.set_delivery(1, True, "ok")
        report = build_report(cfg, store, days=7, end=END)

    assert "4. Rules accounted for: PASS" in report.text
    for rule, _ in RULE_CONDITIONS:
        assert f"{rule}:" in report.text, rule
    assert f"{RULE_DEPEG}: fired 1, delivered 1" in report.text
    # A rule that never fired names its condition and the closest it came.
    assert "lp_range_near: never triggered" in report.text
    assert "closest:" in report.text
    assert "5. Read-only proven: PASS" in report.text
    assert "signing or key libraries imported in source: none" in report.text


def test_a_failed_delivery_fails_the_rules_criterion(cfg):
    with Store(cfg.db_path) as store:
        seed_hourly(store, skip_hours={50, 51})
    with Store(cfg.db_path) as store:
        store.record_alert(RULE_DEPEG, "critical", "x", "fp")
        store.conn.execute(
            "UPDATE alerts SET time=? WHERE id=1", (iso(END - timedelta(hours=2)),)
        )
        store.conn.commit()
        store.set_delivery(1, False, "failed")
        report = build_report(cfg, store, days=7, end=END)
    assert f"{RULE_DEPEG}: fired 1, delivered 0, failed 1" in report.text
    assert "fired but never delivered in the window: stablecoin_depeg" in report.text
    assert "4. Rules accounted for: FAIL" in report.text
    assert not report.passed
    assert "VERDICT: FAIL" in report.text


def test_a_fired_rule_with_no_delivery_at_all_fails_the_report(cfg):
    with Store(cfg.db_path) as store:
        seed_hourly(store)
        store.record_alert(RULE_DEPEG, "critical", "x", "fp")
        store.conn.execute(
            "UPDATE alerts SET time=? WHERE id=1", (iso(END - timedelta(hours=2)),)
        )
        store.conn.commit()
        report = build_report(cfg, store, days=7, end=END)
    assert f"{RULE_DEPEG}: fired 1, delivered 0" in report.text
    assert "4. Rules accounted for: FAIL" in report.text
    assert not report.passed


def test_continuity_is_printed_as_an_attestation_not_a_check(cfg):
    with Store(cfg.db_path) as store:
        seed_hourly(store)
        report = build_report(cfg, store, days=7, end=END)
    assert "3. No invented continuity: ATTEST" in report.text
    assert "ATTESTATION ONLY — not machine-checked" in report.text
    assert "sent digest and handover texts" in report.text
    assert "168 of 168 hours observed" in report.text
    assert "an ATTEST line is stated by this report, not machine-checked" in report.text
    assert report.passed, report.text


def test_a_digest_sent_marker_does_not_count_as_an_observed_hour(cfg):
    with Store(cfg.db_path) as store:
        seed_hourly(store, skip_hours={50})
        stamp = iso(START + timedelta(hours=50, minutes=17))
        store.record_snapshot("digest", "sent", 1, "COUNT", stamp)
        store.conn.execute(
            "UPDATE snapshots SET recorded_at=? WHERE source='digest' AND key='sent'",
            (stamp,),
        )
        store.conn.commit()
        report = build_report(cfg, store, days=7, end=END)
    # Without the exclusion the marker would fill hour 50 and make hour 51
    # look spaced, reading as 168 of 168.
    assert "166 of 168 hours observed" in report.text


def test_the_cli_reports_the_window_and_exits_by_the_verdict(cfg, capsys):
    with Store(cfg.db_path) as store:
        seed_hourly(store)
    assert cli.cmd_report(cfg, 7, "2026-12-20T00:00:00Z") == 0
    out = capsys.readouterr().out
    assert "Crypto monitor dry-run report" in out
    assert "VERDICT: PASS" in out

    assert cli.cmd_report(cfg, 7, "not-a-date") == 1
    assert "report --end" in capsys.readouterr().err

    assert cli.cmd_report(cfg, 0, None) == 1
    assert "at least 1" in capsys.readouterr().err


def test_the_report_fails_when_the_database_is_missing(cfg, capsys):
    assert not cfg.db_path.exists()
    assert cli.cmd_report(cfg, 7, "2026-12-20T00:00:00Z") == 1
    err = capsys.readouterr().err
    assert "report: state database not found" in err
    assert str(cfg.db_path) in err
    assert not cfg.db_path.exists()


def test_bookkeeping_rows_do_not_count_as_observations():
    assert {"last_run", "scan_block", "positions_complete"} <= BOOKKEEPING_KEYS
