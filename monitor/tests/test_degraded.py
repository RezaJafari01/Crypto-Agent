"""The degraded-monitor alert: one message when most sources fail, then quiet."""

from __future__ import annotations

from monitor.rules import RULE_DEGRADED, evaluate


def sources(failed: int, total: int = 7) -> dict[str, bool]:
    names = [f"s{i}" for i in range(total)]
    return {name: i >= failed for i, name in enumerate(names)}


def test_half_or_fewer_failures_stay_silent(cfg, store):
    events, _ = evaluate(cfg, store, [], None, sources=sources(3))
    assert [e for e in events if e.rule == RULE_DEGRADED] == []


def test_more_than_half_failures_send_one_critical_message(cfg, store):
    events, _ = evaluate(cfg, store, [], None, sources=sources(4))
    degraded = [e for e in events if e.rule == RULE_DEGRADED]
    assert len(degraded) == 1
    assert degraded[0].severity == "critical"
    assert "4 of 7 sources failed" in degraded[0].message
    assert "s0, s1, s2, s3" in degraded[0].message

    # What delivery does: the alert row is what marks the episode as spoken.
    store.record_alert(
        degraded[0].rule, degraded[0].severity,
        degraded[0].message, degraded[0].fingerprint,
    )
    again, _ = evaluate(cfg, store, [], None, sources=sources(5))
    assert [e for e in again if e.rule == RULE_DEGRADED] == []

    # One healthy run closes the episode; the next degraded stretch speaks once.
    evaluate(cfg, store, [], None, sources=sources(0))
    resumed, _ = evaluate(cfg, store, [], None, sources=sources(4))
    assert [e.rule for e in resumed if e.rule == RULE_DEGRADED] == [RULE_DEGRADED]


def test_a_crash_before_the_alert_was_recorded_does_not_silence_it(cfg, store):
    first, _ = evaluate(cfg, store, [], None, sources=sources(4))
    assert [e.rule for e in first if e.rule == RULE_DEGRADED] == [RULE_DEGRADED]
    # No alert row was written (the run died before delivery): speak again.
    second, _ = evaluate(cfg, store, [], None, sources=sources(4))
    assert [e.rule for e in second if e.rule == RULE_DEGRADED] == [RULE_DEGRADED]


def test_no_source_status_reports_the_rule_disarmed(cfg, store):
    events, states = evaluate(cfg, store, [], None)
    assert [e for e in events if e.rule == RULE_DEGRADED] == []
    state = next(s for s in states if s.rule == RULE_DEGRADED)
    assert not state.armed
