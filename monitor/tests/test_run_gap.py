"""Gap detection between poll runs: last_run, the log line, and the digest."""

from __future__ import annotations

from datetime import timedelta

from monitor import cli
from monitor.digest import (
    POLL_SOURCE,
    allowed_numbers,
    collect_facts,
    invented_numbers,
    templated_summary,
)
from monitor.store import Store, iso, parse_iso, utc_now


def test_the_first_run_records_last_run_and_stays_quiet(cfg, store, capsys):
    cli._check_run_gap(cfg, store)

    assert capsys.readouterr().out == ""
    marker = store.latest_snapshot("last_run", source=POLL_SOURCE)
    assert marker is not None
    assert store.latest_snapshot("run_gap", source=POLL_SOURCE) is None


def test_a_short_interval_is_not_a_gap(cfg, store, capsys):
    when = iso(parse_iso(utc_now()) - timedelta(minutes=20))
    store.replace_snapshot(POLL_SOURCE, "last_run", 1, "STAMP", when)

    cli._check_run_gap(cfg, store)

    assert capsys.readouterr().out == ""
    assert store.latest_snapshot("run_gap", source=POLL_SOURCE) is None
    marker = store.latest_snapshot("last_run", source=POLL_SOURCE)
    assert parse_iso(marker["time"]) > parse_iso(when)


def test_a_missed_run_is_logged_and_kept_for_the_digest(cfg, store, capsys):
    start = iso(parse_iso(utc_now()) - timedelta(hours=5))
    store.replace_snapshot(POLL_SOURCE, "last_run", 1, "STAMP", start)

    cli._check_run_gap(cfg, store)

    out = capsys.readouterr().out
    assert "gap         " in out
    assert f"since the last run at {start}" in out
    assert "(expected every 15 min)" in out
    gap = store.latest_snapshot("run_gap", source=POLL_SOURCE)
    assert gap["time"] == start
    assert 4.9 < float(gap["value"]) < 5.1
    # The next run, right after this one, is not a gap again.
    cli._check_run_gap(cfg, store)
    assert capsys.readouterr().out == ""


def test_the_digest_names_a_recent_run_gap(cfg):
    with Store(cfg.db_path) as store:
        start = parse_iso(utc_now()) - timedelta(hours=4)
        store.replace_snapshot(
            POLL_SOURCE, "run_gap", 2.0, "HOURS", iso(start)
        )
        facts = collect_facts(cfg, store)
        text = templated_summary(cfg, facts, gaps=[])

    gap = next(f for f in facts if f.kind == "run_gap")
    assert gap.value == 2.0
    assert gap.text == f"2.0h passed between runs, {iso(start)} to {iso(start + timedelta(hours=2))}"
    assert f"The monitor missed runs: {gap.text}." in text
    assert invented_numbers(text, allowed_numbers(facts)) == []


def test_the_last_run_marker_does_not_hide_silence(cfg):
    """last_run is written at start even when no read succeeds, so it is not a read."""
    old = iso(parse_iso(utc_now()) - timedelta(hours=5))
    with Store(cfg.db_path) as store:
        store.record_snapshot("portfolio", "total_value_usd", 615.36, "USD", old)
        store.replace_snapshot(POLL_SOURCE, "last_run", 1, "STAMP", utc_now())
        facts = collect_facts(cfg, store)

    stalled = next(f for f in facts if f.kind == "stalled")
    assert stalled.time == "" and old in stalled.text


def test_an_old_run_gap_is_not_named_again(cfg):
    with Store(cfg.db_path) as store:
        start = parse_iso(utc_now()) - timedelta(hours=40)
        store.replace_snapshot(
            POLL_SOURCE, "run_gap", 2.0, "HOURS", iso(start)
        )
        facts = collect_facts(cfg, store)

    assert [f for f in facts if f.kind == "run_gap"] == []
