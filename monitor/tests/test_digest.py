"""The digest: template from stored rows, model on top, guardrail between them.

The pattern the spec asks for, tested directly: a reply that invents a number is
rejected and asked for once more, and the templated summary goes out if the model
cannot behave or cannot be reached.
"""

from __future__ import annotations

import re
from datetime import timedelta

import pytest

from monitor.config import YieldVenue
from monitor.digest import (
    FOOTER,
    Fact,
    ModelUnavailable,
    allowed_numbers,
    collect_facts,
    compose,
    invented_numbers,
    numbers_in,
    summary,
    templated_summary,
    weekly_review,
)
from monitor.notify import Notifier
from monitor.rules import Event
from monitor.store import Store, iso, parse_iso, utc_now


@pytest.fixture
def cfg_with_rates(cfg):
    cfg.yield_venues = [YieldVenue(name="aave_v3_usdc", pool_id="pool-1", stable=True)]
    cfg.gas = {"chain": "bsc", "gas_units": 150_000, "amount_usd": 600}
    return cfg


@pytest.fixture
def seeded(cfg_with_rates):
    """Three stored values, nothing else: the snapshot the spec's check 6 wants."""
    with Store(cfg_with_rates.db_path) as store:
        stamp = utc_now()
        store.record_snapshot("portfolio", "total_value_usd", 611.87, "USD", stamp)
        store.record_snapshot("yields:aave_v3_usdc", "apy", 0.0421, "RATIO", stamp)
        store.record_snapshot("fred:DTB3", "tbill_3m", 0.0422, "RATIO", "2026-12-01T00:00:00Z")
        yield store


def delivered(cfg, text):
    """A Notifier that records instead of sending, so delivery can be asserted."""
    store = Store(cfg.db_path)
    notifier = Notifier(cfg, store)
    sent: list[str] = []
    notifier.configured = True
    notifier.send_text = sent.append
    return notifier, sent


def _insert_alert(store, rule, minutes_ago, delivery):
    """An alert with a chosen past time: record_alert always stamps now."""
    when = iso(parse_iso(utc_now()) - timedelta(minutes=minutes_ago))
    cur = store.conn.execute(
        "INSERT INTO alerts (time, rule, severity, message, fingerprint, delivered, delivery)"
        " VALUES (?, ?, 'digest', ?, ?, 0, ?)",
        (when, rule, f"{rule} happened", rule, delivery),
    )
    store.conn.commit()
    return int(cur.lastrowid)


def test_only_recent_failed_sends_are_retried(cfg_with_rates):
    """`failed` is a lost send; `unsent` never had a channel, and a day-old
    failure is history rather than news."""
    with Store(cfg_with_rates.db_path) as store:
        failed = _insert_alert(store, "failed_recent", 60, "failed")
        _insert_alert(store, "unsent_recent", 60, "unsent")
        _insert_alert(store, "failed_old", 25 * 60, "failed")
        _insert_alert(store, "quiet_recent", 60, "quiet")

    with Store(cfg_with_rates.db_path) as store:
        rows = store.retry_alerts(cap=None)

    assert [row["rule"] for row in rows] == ["failed_recent"]
    assert rows[0]["id"] == failed


def test_retries_stop_at_five_and_start_with_the_oldest(cfg_with_rates):
    """A bad hour must not become a wall of old events in one message."""
    with Store(cfg_with_rates.db_path) as store:
        for i in range(7):
            _insert_alert(store, f"r{i}", 600 - i * 10, "failed")

    with Store(cfg_with_rates.db_path) as store:
        rows = store.retry_alerts()

    assert [row["rule"] for row in rows] == ["r0", "r1", "r2", "r3", "r4"]


def test_only_a_retried_block_says_when_the_alert_first_fired():
    """A held alert is new to the reader; a resent one is late and says so."""
    rows = [
        {"id": 7, "severity": "digest", "rule": "gas_cost_share",
         "time": "2026-12-08T09:05:00Z", "message": "gas cost rose"},
        {"id": 8, "severity": "digest", "rule": "watchlist_level",
         "time": "2026-12-08T09:30:00Z", "message": "level crossed"},
    ]

    text = compose(rows, "Summary here.", retried={7})

    assert "gas_cost_share — first fired 2026-12-08T09:05:00Z" in text
    assert "watchlist_level — 2026-12-08T09:30:00Z" in text
    assert "watchlist_level — first fired" not in text


def test_the_heading_says_when_an_alert_is_a_retry(cfg_with_rates):
    rows = [
        {"id": 1, "severity": "digest", "rule": "watchlist_level",
         "time": "2026-12-03T10:00:00Z", "message": "m"}
    ]
    assert "retried" not in compose(rows, "Summary here.")
    assert "1 retried after a failed send" in compose(rows, "Summary here.", retried={1})


def test_the_digest_resends_a_failed_alert_and_marks_it_delivered(
    cfg_with_rates, monkeypatch
):
    """The retry path has to end in the message and in the ledger, not just a list."""
    from monitor import cli

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    sent: list[str] = []

    class FakeNotifier:
        def __init__(self, cfg, store):
            self.configured = True

        def send_text(self, text):
            sent.append(text)

    monkeypatch.setattr(cli, "Notifier", FakeNotifier)
    with Store(cfg_with_rates.db_path) as store:
        alert_id = _insert_alert(store, "gas_cost_share", 60, "failed")

    assert cli.cmd_digest(cfg_with_rates) == 0

    assert len(sent) == 1
    assert "gas_cost_share" in sent[0]
    assert "1 retried after a failed send" in sent[0]
    assert "gas_cost_share — first fired " in sent[0]
    with Store(cfg_with_rates.db_path) as store:
        row = store.conn.execute(
            "SELECT * FROM alerts WHERE id=?", (alert_id,)
        ).fetchone()
        stored = store.digests_between("2000-01-01T00:00:00Z", "2100-01-01T00:00:00Z")
    assert (row["delivered"], row["delivery"]) == (1, "ok")
    # The exact text Telegram accepted is kept for the acceptance report.
    assert [stored_row["body"] for stored_row in stored] == [sent[0]]


def test_a_digest_retry_leaves_the_cooldown_alone_but_a_held_alert_does_not(
    cfg_with_rates, monkeypatch
):
    """A resend is the same alert arriving late; a held one reaches the rule now."""
    from monitor import cli

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    class FakeNotifier:
        def __init__(self, cfg, store):
            self.configured = True

        def send_text(self, text):
            pass

    monkeypatch.setattr(cli, "Notifier", FakeNotifier)
    fired_at = "2000-01-01T00:00:00Z"
    with Store(cfg_with_rates.db_path) as store:
        _insert_alert(store, "gas_cost_share", 60, "failed")
        _insert_alert(store, "watchlist_level", 60, "quiet")
        for rule in ("gas_cost_share", "watchlist_level"):
            store.mark_rule_fired(rule)
            store.conn.execute(
                "UPDATE rule_state SET last_fired=? WHERE rule=?", (fired_at, rule)
            )
        store.conn.commit()

    assert cli.cmd_digest(cfg_with_rates) == 0

    with Store(cfg_with_rates.db_path) as store:
        retried = store.rule_state("gas_cost_share")
        held = store.rule_state("watchlist_level")
    assert retried["last_fired"] == fired_at
    assert retried["counter"] == 1
    assert held["last_fired"] != fired_at
    assert held["counter"] == 2


def test_undelivered_alerts_are_only_those_past_the_retry_window(cfg_with_rates):
    """A fresh failure is a retry; an old one is a permanent gap in the record."""
    with Store(cfg_with_rates.db_path) as store:
        _insert_alert(store, "fresh_failed", 60, "failed")
        _insert_alert(store, "old_failed", 25 * 60, "failed")
        _insert_alert(store, "old_unsent", 25 * 60, "unsent")
        delivered = _insert_alert(store, "delivered_old", 25 * 60, "ok")
        store.set_delivery(delivered, True, "ok")

    with Store(cfg_with_rates.db_path) as store:
        rows = store.undelivered_alerts()

    assert {row["rule"] for row in rows} == {"old_failed", "old_unsent"}


def test_a_superseded_alert_keeps_its_row_but_stops_being_a_gap(cfg_with_rates):
    """A failure that was later fixed is history: never sent, but not an open gap."""
    with Store(cfg_with_rates.db_path) as store:
        fixed = _insert_alert(store, "balance_fetch_failed", 25 * 60, "unsent")
        store.set_delivery(fixed, False, "superseded")
        still_open = _insert_alert(store, "old_unsent", 25 * 60, "unsent")

    with Store(cfg_with_rates.db_path) as store:
        rows = store.undelivered_alerts()
        kept = store.conn.execute(
            "SELECT * FROM alerts WHERE id=?", (fixed,)
        ).fetchone()

    assert [row["id"] for row in rows] == [still_open]
    assert (kept["delivered"], kept["delivery"]) == (0, "superseded")


def test_a_never_delivered_alert_is_named_with_its_age(cfg_with_rates, seeded):
    with Store(cfg_with_rates.db_path) as store:
        _insert_alert(store, "balance_fetch_failed", 25 * 60, "unsent")

    facts = collect_facts(cfg_with_rates, seeded)
    lost_facts = [f for f in facts if f.kind == "undelivered"]
    assert len(lost_facts) == 1
    assert lost_facts[0].value == 1
    text = templated_summary(cfg_with_rates, facts, gaps=[])
    assert "1 alert(s) have never been delivered" in text
    assert invented_numbers(text, allowed_numbers(facts)) == []


def test_snapshot_with_three_values_mentions_only_those_three(cfg_with_rates, seeded):
    facts = collect_facts(cfg_with_rates, seeded)
    text = templated_summary(cfg_with_rates, facts, gaps=[])
    figures = set(re.findall(r"\$[\d,]+\.\d+|\d+\.\d+%", text))
    assert figures == {"$611.87", "4.21%", "4.22%"}, text
    assert "unavailable" not in text.lower()


def test_each_fact_keeps_the_timestamp_of_its_own_row(cfg_with_rates, seeded):
    facts = collect_facts(cfg_with_rates, seeded)
    bill = next(f for f in facts if f.kind == "tbill")
    assert bill.time == "2026-12-01T00:00:00Z"
    assert bill.text == "4.22%"


def test_an_invented_figure_is_named(cfg_with_rates, seeded):
    facts = collect_facts(cfg_with_rates, seeded)
    allowed = allowed_numbers(facts)
    assert invented_numbers("The portfolio is $611.87 in total.", allowed) == []
    assert invented_numbers("The portfolio is $999.99 in total.", allowed) == ["999.99"]
    assert invented_numbers("It pays 6.10% now.", allowed) == ["6.10"]
    # A date or a clock time is not a value, so it is not an invented one.
    assert invented_numbers("Read at 2026-12-01T00:00:00Z, 14:02 UTC.", allowed) == []


def test_the_guardrail_admits_only_the_figures_the_store_holds(cfg_with_rates, seeded):
    allowed = allowed_numbers(collect_facts(cfg_with_rates, seeded))
    # The stored figures, as the digest writes them and as plain decimals.
    assert invented_numbers("$611.87 at 4.21% against 4.22% (0.0421 stored).", allowed) == []
    # A rounded, a negated and an unrelated figure are each an invention.
    assert invented_numbers("It is worth $611.", allowed) == ["611"]
    assert invented_numbers("It is worth -$611.87.", allowed) == ["-611.87"]
    assert invented_numbers("It is worth $611.88.", allowed) == ["611.88"]
    # A hyphen between two figures is punctuation, not a minus sign.
    assert invented_numbers("The venue pays 4.21-4.30%.", allowed) == ["4.30"]


def test_the_templates_counts_and_labels_are_facts_of_their_own(cfg_with_rates, seeded):
    with Store(cfg_with_rates.db_path) as store:
        stamp = utc_now()
        store.record_snapshot("lp:1", "value_usd", 300.0, "USD", stamp)
        store.record_snapshot("lp:2", "value_usd", 100.0, "USD", stamp)

    facts = collect_facts(cfg_with_rates, seeded)
    count = next(f for f in facts if f.kind == "lp_count")
    combined = next(f for f in facts if f.kind == "lp_total")
    largest = next(f for f in facts if f.kind == "lp_largest")
    assert (count.text, count.value) == ("2", 2.0)
    assert (combined.text, combined.value) == ("$400.00", 400.0)
    assert (largest.text, largest.value) == ("$300.00", 300.0)
    # The count is the set tracked now, not one reading, so it carries no time.
    assert count.time == ""
    assert combined.time == largest.time == stamp

    allowed = allowed_numbers(facts)
    assert invented_numbers("2 lp positions hold $400.00 in total.", allowed) == []
    # The template also writes "3-month" and "lps"; neither is a free figure, and
    # a count the rows do not support is still an invention.
    assert invented_numbers("4 lp positions hold $400.00.", allowed) == ["4"]
    assert invented_numbers("The 3-month t-bill pays 4.22%.", allowed) == []


def test_a_sum_of_rows_read_at_different_times_is_stamped_with_the_oldest(cfg_with_rates, seeded):
    """A partly stale sum must not wear the newest row's time as if all of it were fresh."""
    with Store(cfg_with_rates.db_path) as store:
        store.record_snapshot("lp:1", "value_usd", 300.0, "USD", "2026-11-20T00:00:00Z")
        store.record_snapshot("lp:2", "value_usd", 100.0, "USD", "2026-12-03T15:40:03Z")

    facts = collect_facts(cfg_with_rates, seeded)
    total = next(f for f in facts if f.kind == "lp_total")
    count = next(f for f in facts if f.kind == "lp_count")
    assert (total.text, total.time) == ("$400.00", "2026-11-20T00:00:00Z")
    assert count.time == ""

    text = templated_summary(cfg_with_rates, facts, gaps=[])
    assert "read between 2026-11-20T00:00:00Z and 2026-12-03T15:40:03Z" in text
    assert invented_numbers(text, allowed_numbers(facts)) == []


def test_a_single_position_reads_as_one_position_with_its_own_time(cfg_with_rates, seeded):
    """One row is not a sum: the sentence says so and carries that row's read time."""
    with Store(cfg_with_rates.db_path) as store:
        store.record_snapshot("lp:9", "value_usd", 300.0, "USD", "2026-11-20T00:00:00Z")

    facts = collect_facts(cfg_with_rates, seeded)
    text = templated_summary(cfg_with_rates, facts, gaps=[])
    assert "One lp position is worth $300.00, read 2026-11-20T00:00:00Z." in text
    assert "lp positions hold" not in text and "between" not in text
    assert invented_numbers(text, allowed_numbers(facts)) == []


def test_a_gap_in_sampling_is_stated_not_hidden(cfg_with_rates):
    """Stored rows outlive the sampler: two intervals of silence is said out loud."""
    from datetime import timedelta

    when = iso(parse_iso(utc_now()) - timedelta(hours=7, minutes=49))
    with Store(cfg_with_rates.db_path) as store:
        store.record_snapshot("portfolio", "total_value_usd", 615.36, "USD", when)
        facts = collect_facts(cfg_with_rates, store)
        text = templated_summary(cfg_with_rates, facts, gaps=[])

    assert f"The monitor has been silent: nothing has been read since {when}" in text
    assert "7.8h ago" in text
    assert invented_numbers(text, allowed_numbers(facts)) == []


def test_a_healthy_monitor_says_nothing_about_silence(cfg_with_rates, seeded):
    """Silence only earns a sentence when it is a gap, not on every digest."""
    facts = collect_facts(cfg_with_rates, seeded)
    assert [f for f in facts if f.kind == "stalled"] == []
    assert "silent" not in templated_summary(cfg_with_rates, facts, gaps=[])


def test_a_configured_position_with_no_value_is_named_not_dropped(cfg_with_rates, seeded):
    """A position that was never priced is not a zero and not a smaller count."""
    cfg_with_rates.venues = [
        {"kind": "lp", "token_id": 4392016},
        {"kind": "lp", "token_id": 4391533},
    ]
    with Store(cfg_with_rates.db_path) as store:
        store.record_snapshot(
            "lp:0xpool:4392016", "value_usd", 300.0, "USD", "2026-11-20T00:00:00Z"
        )

    facts = collect_facts(cfg_with_rates, seeded)
    count = next(f for f in facts if f.kind == "lp_count")
    assert (count.text, count.value) == ("1", 1.0)

    text = templated_summary(cfg_with_rates, facts, gaps=[])
    assert "1 configured lp position (#4391533) has no stored value." in text
    # The count it prints is the count it has, and the id it names is a fact.
    assert invented_numbers(text, allowed_numbers(facts)) == []


def test_several_unpriced_positions_are_named_together(cfg_with_rates, seeded):
    cfg_with_rates.venues = [
        {"kind": "lp", "token_id": 4392016},
        {"kind": "lp", "token_id": 4391533},
        {"kind": "lp", "token_id": 4607449},
    ]
    with Store(cfg_with_rates.db_path) as store:
        store.record_snapshot(
            "lp:0xpool:4392016", "value_usd", 300.0, "USD", "2026-11-20T00:00:00Z"
        )

    facts = collect_facts(cfg_with_rates, seeded)
    text = templated_summary(cfg_with_rates, facts, gaps=[])
    assert (
        "2 configured lp positions (#4391533, #4607449) have no stored value." in text
    )
    assert invented_numbers(text, allowed_numbers(facts)) == []


def test_the_model_payload_omits_the_time_a_figure_does_not_have(cfg_with_rates, seeded, monkeypatch):
    """The count has no single read, so the snapshot the model sees says no read_at for it."""
    with Store(cfg_with_rates.db_path) as store:
        stamp = utc_now()
        store.record_snapshot("lp:1", "value_usd", 300.0, "USD", stamp)
        store.record_snapshot("lp:2", "value_usd", 100.0, "USD", stamp)
        facts = collect_facts(cfg_with_rates, store)

    seen: list[dict] = []
    reply = "2 lp positions hold $400.00."
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr("monitor.digest._ask",
                        lambda cfg, payload, correction="": seen.append(payload) or reply)
    summary(cfg_with_rates, facts, [], [])

    by_what = {row["what"]: row for row in seen[0]["facts"]}
    assert "read_at" not in by_what["lp positions tracked"]
    assert by_what["lp positions combined"]["read_at"] == stamp


def test_the_model_may_repeat_every_figure_the_template_prints(cfg_with_rates, seeded, monkeypatch):
    """The assurance behind the guardrail: the template is all facts, so echoing it passes."""
    with Store(cfg_with_rates.db_path) as store:
        stamp = utc_now()
        store.record_snapshot("lp:1", "value_usd", 300.0, "USD", stamp)
        store.record_snapshot("lp:2", "value_usd", 100.0, "USD", stamp)
        store.record_snapshot("bsc_gas", "cost_usd", 0.0039, "USD", stamp)
        facts = collect_facts(cfg_with_rates, store)

    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    template = templated_summary(cfg_with_rates, facts, gaps=[])
    monkeypatch.setattr("monitor.digest._ask", lambda cfg, payload, correction="": template)
    text, how, note = summary(cfg_with_rates, facts, [], [])
    assert (text, how, note) == (template, "ai", "")
    assert "$400.00" in text and "$0.0039" in text and "3-month" in text


def test_the_carried_alert_count_is_a_fact_not_a_loose_number(cfg_with_rates, seeded, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    reply = "2 alerts are in this digest and the portfolio is $611.87."
    monkeypatch.setattr("monitor.digest._ask", lambda cfg, payload, correction="": reply)
    rows = [
        {"id": i, "severity": "digest", "rule": "watchlist_level",
         "time": utc_now(), "message": "m"}
        for i in (1, 2)
    ]
    facts = collect_facts(cfg_with_rates, seeded)
    text, how, _ = summary(cfg_with_rates, facts, rows, [])
    assert (text, how) == (reply, "ai")
    # With one carried alert, the same "2" has no fact behind it any more.
    text, how, note = summary(cfg_with_rates, facts, rows[:1], [])
    assert how == "template"
    assert "invented: 2" in note
    assert "1 alert(s) are carried in this digest" in text


def test_a_fee_below_a_cent_never_prints_as_a_zero():
    from monitor.digest import _cost

    assert _cost(0.0039) == "$0.0039"
    assert _cost(0.000012) != "$0.0000"


def test_a_placeholder_counts_as_invented(cfg_with_rates, seeded):
    facts = collect_facts(cfg_with_rates, seeded)
    assert invented_numbers("The rate is N/A today.", allowed_numbers(facts)) == ["<placeholder>"]


def test_without_a_key_the_template_is_sent_and_says_why(cfg_with_rates, seeded, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    text, how, note = summary(cfg_with_rates, collect_facts(cfg_with_rates, seeded), [], [])
    assert how == "template"
    assert "OPENAI_API_KEY" in note
    assert "$611.87" in text


def test_a_good_model_reply_is_used(cfg_with_rates, seeded, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    good = "The portfolio is $611.87 and the venue pays 4.21% against a 4.22% bill."
    monkeypatch.setattr("monitor.digest._ask", lambda cfg, payload, correction="": good)
    text, how, note = summary(cfg_with_rates, collect_facts(cfg_with_rates, seeded), [], [])
    assert (text, how, note) == (good, "ai", "")


def test_a_reply_with_a_new_number_is_asked_once_then_replaced(cfg_with_rates, seeded, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    replies = iter(["It is worth $611.87, up 12.4% today.", "It is worth $611.87, up 12.4% today."])
    prompts: list[str] = []

    def fake(cfg, payload, correction=""):
        prompts.append(correction)
        return next(replies)

    monkeypatch.setattr("monitor.digest._ask", fake)
    text, how, note = summary(cfg_with_rates, collect_facts(cfg_with_rates, seeded), [], [])
    assert how == "template"
    assert "rejected twice" in note and "12.4" in note
    assert "12.4" not in text
    assert prompts[0] == "" and "12.4" in prompts[1]


def test_the_second_reply_can_be_accepted(cfg_with_rates, seeded, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    replies = iter(["It is worth $611.87, up 12.4%.", "It is worth $611.87, with the venue at 4.21%."])
    monkeypatch.setattr("monitor.digest._ask", lambda cfg, payload, correction="": next(replies))
    text, how, _ = summary(cfg_with_rates, collect_facts(cfg_with_rates, seeded), [], [])
    assert how == "ai"
    assert text.endswith("4.21%.")


def test_an_unreachable_model_falls_back_to_the_template(cfg_with_rates, seeded, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    def dead(cfg, payload, correction=""):
        raise ModelUnavailable("HTTP 503")

    monkeypatch.setattr("monitor.digest._ask", dead)
    text, how, note = summary(cfg_with_rates, collect_facts(cfg_with_rates, seeded), [], ["prices"])
    assert how == "template"
    assert "unreachable" in note
    assert "Unavailable this run: prices." in text


def test_compose_keeps_the_newest_alerts_and_drops_the_oldest(cfg_with_rates):
    rows = [                             # newest first, as pending_alerts returns them
        {"id": i, "severity": "digest", "rule": "watchlist_level",
         "time": f"2026-12-0{i}T10:00:00Z", "message": "x" * 200}
        for i in range(8, 0, -1)
    ]
    text = compose(rows, "Summary here.", limit=900)
    assert text.startswith("Crypto monitor digest")
    assert text.endswith(FOOTER)
    assert "not shown)" in text
    assert "2026-12-08" in text          # newest kept
    assert "2026-12-01" not in text      # oldest dropped


def test_weekly_review_says_what_it_cannot_measure(cfg_with_rates, seeded):
    text = weekly_review(cfg_with_rates, seeded)
    assert "no 7-day-old total is stored" in text
    assert "No venue is marked as held" in text
    assert "fee income" in text.lower()


class _SendingNotifier:
    def __init__(self, cfg, store):
        self.configured = True

    def send_text(self, text):
        pass


class _RefusingNotifier(_SendingNotifier):
    def send_text(self, text):
        from monitor.notify import NotifyError

        raise NotifyError("telegram sendMessage refused: chat not found")


def test_a_digest_spends_one_slot_however_many_alerts_it_carries(
    cfg_with_rates, monkeypatch
):
    """The cap counts messages: five held alerts in one digest use one slot.

    Each held row is marked as sent, so a cap that counted rows would let a
    night's digest take the whole hour and hold back the live alerts after it.
    """
    from monitor import cli

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setattr(cli, "Notifier", _SendingNotifier)
    with Store(cfg_with_rates.db_path) as store:
        for n in range(5):
            _insert_alert(store, f"held{n}", 60, "capped")

    assert cli.cmd_digest(cfg_with_rates) == 0

    with Store(cfg_with_rates.db_path) as store:
        hour_ago = iso(parse_iso(utc_now()) - timedelta(hours=1))
        assert store.sent_since(hour_ago) == 1
        notifier = Notifier(cfg_with_rates, store)
        notifier.send_text = lambda text: None
        live = [
            Event(
                rule="peg_depeg",
                severity="critical",
                fingerprint=f"fp:{n}",
                message=f"event {n}",
            )
            for n in range(cfg_with_rates.thresholds.max_alerts_per_hour - 1)
        ]
        # One slot spent, so the hour still has room for every other alert.
        assert [d for _, d, _ in notifier.deliver(live)] == ["ok"] * len(live)


def test_a_sent_digest_is_recorded_so_its_age_can_be_read(cfg_with_rates, monkeypatch):
    """Without a record, a digest job that stopped looks the same as a quiet one."""
    from monitor import cli

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(cli, "Notifier", _SendingNotifier)
    with Store(cfg_with_rates.db_path) as store:
        _insert_alert(store, "gas_cost_share", 60, "quiet")   # something to carry

    assert cli.cmd_digest(cfg_with_rates) == 0

    with Store(cfg_with_rates.db_path) as store:
        when = cli.last_digest(store)
    assert when is not None
    assert when[1] < 0.1                      # sent just now


def test_a_digest_that_could_not_be_sent_records_nothing(cfg_with_rates, monkeypatch):
    """A refusal must leave the old timestamp alone, so the age keeps growing."""
    from monitor import cli

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(cli, "Notifier", _RefusingNotifier)
    old = iso(parse_iso(utc_now()) - timedelta(hours=30))
    with Store(cfg_with_rates.db_path) as store:
        store.record_snapshot("digest", "sent", 1, "COUNT", old)

    assert cli.cmd_digest(cfg_with_rates) == 1

    with Store(cfg_with_rates.db_path) as store:
        when = cli.last_digest(store)
    assert when is not None and when[0] == old
    assert when[1] > cli.DIGEST_STALE_HOURS


def test_a_digest_older_than_a_day_and_two_hours_is_overdue(cfg_with_rates):
    """The threshold is one daily send plus slack, and nothing more."""
    from monitor import cli

    fresh = iso(parse_iso(utc_now()) - timedelta(hours=25))
    stale = iso(parse_iso(utc_now()) - timedelta(hours=27))
    for name, stamp in (("fresh", fresh), ("stale", stale)):
        # One store each: the newer row would answer for the older one otherwise.
        with Store(cfg_with_rates.db_path.parent / f"digest-{name}.db") as store:
            store.record_snapshot("digest", "sent", 1, "COUNT", stamp)
            _, age = cli.last_digest(store)
        assert (age > cli.DIGEST_STALE_HOURS) is (stamp == stale)
