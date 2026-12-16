"""The daily digest: numbers the program stored, then a few sentences about them.

The model is optional and deliberately small. It never fetches and never decides:
it is handed the snapshot the program already stored, and its reply is checked
against those numbers before it goes out. A reply that invents a figure is
rejected and asked for once more; if the second one is still wrong, or the model
is unreachable, the templated summary is sent instead. The digest never fails
because the model did.

The template is also the floor of the spec: 4-8 sentences, every number from a
stored row with its timestamp, one footer line, and no advice.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Set
from dataclasses import dataclass
from datetime import timedelta

import requests

from . import __version__
from .config import Config
from .fetch.gas import SOURCE as GAS_SOURCE, settings as gas_settings
from .fetch.governance import Proposal
from .fetch.wallet_events import SOURCE as WALLET_EVENTS_SOURCE
from .fetch.yields import TB_SOURCE
from .store import Store, iso, parse_iso, utc_now

FOOTER = "Automated summary, not advice."
USER_AGENT = f"crypto-monitor/{__version__} (read-only)"
MAX_SENTENCES = 8
# A pending block range stays on record this long: long enough for the next
# daily digest to name it, short enough not to nag.
GAP_REPORT_HOURS = 26
# The poll's own markers: when it last ran, and the last gap between runs.
POLL_SOURCE = "poll"

# A figure, with the minus in front of it when the minus is a sign. A hyphen
# joining two figures ("4.21-4.22") is punctuation, not a sign, so it stays out.
NUMBER_RE = re.compile(r"(?<![0-9A-Za-z.])(-?)\$?(\d[\d,]*(?:\.\d+)?)")
ISO_RE = re.compile(r"\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}:\d{2}Z)?")
CLOCK_RE = re.compile(r"\b\d{1,2}:\d{2}\b")
# A wildcard or placeholder in a reply is a sign the model did not use the
# snapshot, so it counts as an invented figure too.
PLACEHOLDER_RE = re.compile(r"\bX{2,}\b|\bN/?A\b|\bnan\b", re.I)


class ModelUnavailable(Exception):
    """The model could not be reached or refused the request. The template takes over."""


@dataclass
class Fact:
    kind: str        # portfolio | position | lp_count | lp_total | lp_largest | yield | tbill | gas | pending | run_gap
    label: str
    text: str        # formatted for a sentence, e.g. "$611.87"
    value: float
    unit: str        # USD | RATIO | TOKEN
    time: str = ""   # the row's own timestamp; empty when no single read covers the figure


def _money(value: float) -> str:
    return f"${value:,.2f}"


def _pct(value: float, places: int = 2) -> str:
    return f"{value * 100:,.{places}f}%"


def _cost(value: float) -> str:
    """A fee: never rounded into a false zero just because it is below a cent."""
    if value <= 0 or value >= 0.01:
        return _money(value)
    places = 4
    while places < 12 and round(value, places) == 0:
        places += 1
    return f"${value:,.{places}f}"


# ------------------------------------------------------------------ facts
def collect_facts(cfg: Config, store: Store) -> list[Fact]:
    """The numbers a digest may mention, each with the row it came from."""
    facts: list[Fact] = []

    total = store.latest_snapshot("total_value_usd", source="portfolio")
    if total is not None:
        facts.append(
            Fact("portfolio", "portfolio total", _money(float(total["value"])),
                 float(total["value"]), "USD", total["time"])
        )

    rows = store.conn.execute(
        "SELECT s.source, s.key, s.value, s.time FROM snapshots s"
        " WHERE s.source LIKE 'lp:%' AND s.key='value_usd'"
        "   AND s.time = (SELECT MAX(t.time) FROM snapshots t"
        "                 WHERE t.source=s.source AND t.key=s.key)"
        " ORDER BY s.value DESC"
    )
    positions: list[Fact] = []
    valued_ids: set[str] = set()
    for row in rows:
        token_id = row["source"].rsplit(":", 1)[-1]
        valued_ids.add(token_id)
        positions.append(
            Fact("position", f"lp #{token_id}", _money(float(row["value"])),
                 float(row["value"]), "USD", row["time"])
        )
    facts.extend(positions)
    if positions:
        # The digest's own count, sum and largest are facts too, so the template
        # prints no figure that has no fact behind it. The rows need not have
        # been read together, and a sum is only as fresh as its oldest part, so
        # the count and the total carry that time rather than the newest one.
        read_at = min(f.time for f in positions)
        count = len(positions)
        combined = sum(f.value for f in positions)
        largest = max(positions, key=lambda f: f.value)
        # The count is the set of positions tracked now, not a reading taken at
        # one moment: the rows behind it were read at different times, so it
        # carries no time rather than borrowing one that would be wrong.
        facts.append(
            Fact("lp_count", "lp positions tracked", str(count), float(count), "COUNT")
        )
        facts.append(
            Fact("lp_total", "lp positions combined", _money(combined), combined, "USD", read_at)
        )
        facts.append(
            Fact("lp_largest", "largest lp position", largest.text, largest.value, "USD", largest.time)
        )

    # A position the config names but the store has no value for is a different
    # thing from a small one: leaving it out of the count and the sum silently
    # makes both look complete. It is named instead, and the figure is its own
    # fact so the template prints no number it cannot back.
    unvalued = [
        str(venue["token_id"])
        for venue in cfg.venues
        if str(venue.get("kind", "")).lower() == "lp"
        and venue.get("token_id")
        and str(venue["token_id"]) not in valued_ids
    ]
    if unvalued:
        names = ", ".join(f"#{token_id}" for token_id in unvalued)
        if len(unvalued) == 1:
            clause = f"1 configured lp position ({names}) has no stored value"
        else:
            clause = (
                f"{len(unvalued)} configured lp positions ({names})"
                " have no stored value"
            )
        facts.append(
            Fact("lp_missing", "configured lp positions without a stored value",
                 clause, float(len(unvalued)), "COUNT")
        )

    # The digest is assembled from whatever is stored, so a monitor that stopped
    # sampling would otherwise read exactly like a quiet, healthy account. Two
    # poll intervals of silence is a gap rather than a schedule, and it is stated
    # once, with the row that proves it, instead of left for the reader to notice.
    # The poll's own last_run marker is written at start even when every read
    # fails, so it must not count as a reading here.
    newest = store.conn.execute(
        "SELECT MAX(time) AS t FROM snapshots WHERE source!=?", (POLL_SOURCE,)
    ).fetchone()["t"]
    if newest:
        idle = parse_iso(utc_now()) - parse_iso(newest)
        if idle > timedelta(minutes=2 * cfg.schedule.poll_minutes):
            facts.append(
                Fact("stalled", "how long the monitor has been silent",
                     f"nothing has been read since {newest}, {idle.total_seconds() / 3600:.1f}h ago",
                     idle.total_seconds() / 3600, "HOURS")
            )

    # A gap between poll runs leaves a hole the newest row cannot show: once a
    # fresh run lands, the stored rows look continuous again. The poll keeps the
    # last gap with its start and length, and the digest names it while recent.
    gap_row = store.latest_snapshot("run_gap", source=POLL_SOURCE)
    if gap_row is not None:
        start = parse_iso(gap_row["time"])
        hours = float(gap_row["value"])
        end = start + timedelta(hours=hours)
        if parse_iso(utc_now()) - end <= timedelta(hours=GAP_REPORT_HOURS):
            facts.append(
                Fact("run_gap", "time missed between poll runs",
                     f"{hours:.1f}h passed between runs, {gap_row['time']} to"
                     f" {iso(end)}", hours, "HOURS", gap_row["time"])
            )

    for venue in cfg.yield_venues:
        row = store.latest_snapshot("apy", source=f"yields:{venue.name}")
        if row is None:
            continue
        facts.append(
            Fact("yield", venue.name, _pct(float(row["value"])),
                 float(row["value"]), "RATIO", row["time"])
        )

    bill = store.latest_snapshot("tbill_3m", source=f"{TB_SOURCE}:DTB3")
    if bill is not None:
        facts.append(
            Fact("tbill", "3-month t-bill", _pct(float(bill["value"])),
                 float(bill["value"]), "RATIO", bill["time"])
        )

    gas = store.latest_snapshot("cost_usd", source=GAS_SOURCE)
    if gas is not None:
        facts.append(
            Fact("gas", "one routine transaction", _cost(float(gas["value"])),
                 float(gas["value"]), "USD", gas["time"])
        )

    # An alert that never arrived and is past its retry window is a gap in the
    # record, not a held one, so it gets its own fact rather than being folded
    # into the carried count.
    undelivered = store.undelivered_alerts()
    if undelivered:
        facts.append(
            Fact("undelivered", "alerts never delivered",
                 str(len(undelivered)), float(len(undelivered)), "COUNT",
                 undelivered[0]["time"])
        )

    return facts


def _fact(kind: str, facts: list[Fact]) -> Fact | None:
    return next((f for f in facts if f.kind == kind), None)


def _freshness(rows: list[Fact]) -> str:
    """How fresh a set of rows is: one time when they agree, the range when they do not."""
    first, last = min(f.time for f in rows), max(f.time for f in rows)
    return f"read {first}" if first == last else f"read between {first} and {last}"


# --------------------------------------------------------------- template
def templated_summary(cfg: Config, facts: list[Fact], gaps: list[str]) -> str:
    """4-8 sentences built only from facts. Never mentions a number it lacks."""
    sentences: list[str] = []

    worth = _fact("portfolio", facts)
    if worth is None:
        sentences.append(f"No portfolio total is stored as of {utc_now()}, so there is none to report.")
    else:
        sentences.append(f"The portfolio is worth {worth.text} at {worth.time}.")

    # Before the rest, because it changes how every figure after it is read.
    stale = _fact("stalled", facts)
    if stale is not None:
        sentences.append(f"The monitor has been silent: {stale.text}.")

    missed = _fact("run_gap", facts)
    if missed is not None:
        sentences.append(f"The monitor missed runs: {missed.text}.")

    count = _fact("lp_count", facts)
    combined = _fact("lp_total", facts)
    largest = _fact("lp_largest", facts)
    if count and combined and largest:
        fresh = _freshness([f for f in facts if f.kind == "position"])
        if count.value == 1:
            sentences.append(f"One lp position is worth {combined.text}, {fresh}.")
        else:
            sentences.append(
                f"{count.text} lp positions hold {combined.text} in total ({fresh}),"
                f" the largest at {largest.text} ({largest.time})."
            )

    # Said after the count, so a total that covers fewer positions than the
    # config names is never read as the whole position set.
    missing = _fact("lp_missing", facts)
    if missing is not None:
        sentences.append(f"{missing.text}.")

    yields = [f for f in facts if f.kind == "yield"]
    bill = _fact("tbill", facts)
    if yields:
        paid = ", ".join(f"{f.label} {f.text}" for f in yields)
        tail = f"; the {bill.label} is {bill.text} ({bill.time})" if bill else ""
        sentences.append(f"Tracked rates: {paid}{tail}.")

    gas = _fact("gas", facts)
    if gas is not None:
        chain, _, _ = gas_settings(cfg)
        sentences.append(
            f"One routine {chain} transaction costs {gas.text}"
            f" at {gas.time}; what it is a share of is the amount in config.yaml."
        )

    held = _fact("pending", facts)
    if held is not None:
        sentences.append(f"{held.text} alert(s) are carried in this digest and appear below.")

    lost = _fact("undelivered", facts)
    if lost is not None:
        sentences.append(
            f"{lost.text} alert(s) have never been delivered; the oldest is from {lost.time}."
        )

    if gaps:
        sentences.append(f"Unavailable this run: {', '.join(gaps)}.")

    return " ".join(sentences)


# ------------------------------------------------------------ number check
def _norm(token: str) -> str:
    value = token.replace(",", "").lstrip("+")
    if "." in value:
        value = value.rstrip("0").rstrip(".")
    return "0" if value == "-0" else value


def _tokens(text: str) -> list[str]:
    """Every figure in a piece of text, signed and as written."""
    return [f"{sign}{digits}" for sign, digits in NUMBER_RE.findall(text)]


def _undated(text: str) -> str:
    """The text without dates and clock times: they name when a row was read, not a value."""
    return ISO_RE.sub(" ", CLOCK_RE.sub(" ", text))


def numbers_in(text: str) -> set[str]:
    """Every number in a piece of text, normalised, with dates and clock times removed."""
    cleaned = _undated(text)
    if PLACEHOLDER_RE.search(cleaned):
        return {"<placeholder>"}
    return {_norm(token) for token in _tokens(cleaned)}


def _spellings(value: float) -> set[str]:
    """The stored value itself, written out.

    One spelling only: a rounded (619 for 619.21) or negated (-619.21) figure is
    a different figure from the one the snapshot holds, so it is not allowed.
    """
    return {_norm(f"{value:.10f}")}


def allowed_numbers(facts: list[Fact]) -> set[str]:
    """The figures the facts hold: each fact's value, its written form, its label.

    There is no blanket allowance for the template's prose. A count or a sum the
    template prints is admitted because it is a fact of its own (lp_count,
    lp_total, pending), not because it happens to sit in the text.
    """
    allowed: set[str] = set()
    for fact in facts:
        allowed |= _spellings(fact.value)
        allowed |= numbers_in(fact.text)
        allowed |= numbers_in(fact.label)
    return allowed


def invented_numbers(text: str, allowed: set[str]) -> list[str]:
    """The figures in `text` that the snapshot does not hold, in the order they appear."""
    cleaned = _undated(text)
    bad = [token for token in _tokens(cleaned) if _norm(token) not in allowed]
    if PLACEHOLDER_RE.search(cleaned):
        bad.append("<placeholder>")
    return list(dict.fromkeys(bad))


# ------------------------------------------------------------- the model
def _api_key() -> str:
    return (os.environ.get("OPENAI_API_KEY") or "").strip()


def ai_enabled() -> bool:
    return bool(_api_key())


def _redact(text: str, key: str) -> str:
    """Strip the key from anything that might be printed or stored."""
    return text.replace(key, "<redacted>")


def _system_prompt(cfg: Config) -> str:
    return (
        "You write a short daily summary of a read-only crypto monitor for its owner. "
        "You are given a JSON snapshot of stored readings, the alerts carried in this digest, "
        "and the sources that were unavailable.\n"
        "Rules, all strict:\n"
        f"- {4}-{MAX_SENTENCES} sentences of plain text, no headings, no bullets, no emoji.\n"
        "- Use only numbers that appear in the snapshot. Do not compute, round to a number "
        "not in the snapshot, or estimate. If a figure is missing, say it is unavailable.\n"
        "- Do not give advice, predictions or recommendations, and never say to buy, sell, "
        "exit or move anything.\n"
        "- Explain what changed and what it means in dollars where the snapshot supports it.\n"
        "- No financial-advisor boilerplate, no 'consult a professional'.\n"
        "- Write like a person briefing someone who knows the positions, not like a report."
    )


def _ask(cfg: Config, payload: dict, correction: str = "") -> str:
    key = _api_key()
    if not key:
        raise ModelUnavailable("OPENAI_API_KEY is not set in monitor/.env")
    messages = [
        {"role": "system", "content": _system_prompt(cfg)},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False, sort_keys=True)},
    ]
    if correction:
        messages.append({"role": "user", "content": correction})
    # No temperature: the GPT-5 family rejects any value but the default on
    # reasoning models, and a 400 here would silently cost every digest its prose.
    body = {"model": cfg.digest.model, "messages": messages}
    try:
        resp = requests.post(
            cfg.digest.api_url,
            json=body,
            timeout=cfg.digest.timeout_seconds,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            },
        )
        resp.raise_for_status()
        data = resp.json()
        text = data["choices"][0]["message"]["content"]
    except Exception as exc:  # noqa: BLE001 - any failure means the template speaks
        raise ModelUnavailable(_redact(f"{type(exc).__name__}: {exc}", key)) from None
    if not isinstance(text, str) or not text.strip():
        raise ModelUnavailable("the model returned no text")
    return text.strip()


def _pending_fact(pending: list) -> Fact | None:
    """How many alerts this digest carries, as a figure with a fact behind it."""
    if not pending:
        return None
    count = len(pending)
    return Fact("pending", "alerts carried in this digest", str(count), float(count), "COUNT", utc_now())


def _payload_fact(f: Fact) -> dict:
    """One reading for the model. A figure no single read covers carries no read_at."""
    row = {"what": f.label, "value": f.text, "unit": f.unit}
    if f.time:
        row["read_at"] = f.time
    return row


def summary(
    cfg: Config, facts: list[Fact], pending: list, gaps: list[str]
) -> tuple[str, str, str]:
    """(summary, how, note): how is `ai` or `template`, note says why the template spoke."""
    pending_fact = _pending_fact(pending)
    counted = [*facts, pending_fact] if pending_fact else list(facts)
    template = templated_summary(cfg, counted, gaps)
    if not ai_enabled():
        return template, "template", "OPENAI_API_KEY is not set"

    payload = {
        "facts": [_payload_fact(f) for f in counted],
        "alerts_held": [
            {"rule": row["rule"], "at": row["time"], "what": row["message"].splitlines()[0]}
            for row in pending
        ],
        "unavailable": gaps,
        "today": utc_now(),
    }
    allowed = allowed_numbers(counted)

    try:
        reply = _ask(cfg, payload)
    except ModelUnavailable as exc:
        return template, "template", f"model unreachable ({exc})"

    bad = invented_numbers(reply, allowed)
    if not bad:
        return reply, "ai", ""

    correction = (
        "Your reply used numbers that are not in the snapshot: "
        + ", ".join(bad)
        + ". Rewrite it using only numbers that appear in the snapshot, or say the figure "
        "is unavailable."
    )
    try:
        reply = _ask(cfg, payload, correction)
    except ModelUnavailable as exc:
        return template, "template", f"model unreachable on retry ({exc})"

    bad = invented_numbers(reply, allowed)
    if bad:
        return template, "template", f"model reply rejected twice (invented: {', '.join(bad)})"
    return reply, "ai", ""


# ------------------------------------------------------------- weekly
def weekly_review(cfg: Config, store: Store) -> str:
    """Where the yield came from and what moved, from stored rows only.

    A figure that is not in the store is named as missing rather than guessed: a
    review that claims fee income it did not measure is the failure mode the spec
    calls out first.
    """
    at_now = utc_now()
    lines: list[str] = []

    total = store.latest_snapshot("total_value_usd", source="portfolio")
    cutoff = iso(parse_iso(at_now) - timedelta(days=7))
    then = store.snapshot_at_or_before("total_value_usd", cutoff, source="portfolio")
    if total is not None and then is not None:
        change = (float(total["value"]) - float(then["value"])) / float(then["value"])
        lines.append(
            f"Portfolio {_money(float(then['value']))} on {then['time']} to"
            f" {_money(float(total['value']))} on {total['time']}, {change * 100:+.2f}%."
        )
    else:
        lines.append("Portfolio change over the week is unavailable: no 7-day-old total is stored.")

    held = [v for v in cfg.yield_venues if v.held]
    for venue in held:
        latest = store.latest_snapshot("apy", source=f"yields:{venue.name}")
        old = store.snapshot_at_or_before("apy", cutoff, source=f"yields:{venue.name}")
        if latest is None or old is None:
            lines.append(f"{venue.name} has no 7-day rate history yet.")
            continue
        gap = float(latest["value"]) - float(old["value"])
        lines.append(
            f"{venue.name} paid {_pct(float(latest['value']))} against"
            f" {_pct(float(old['value']))} a week earlier ({gap * 100:+.2f} points)."
        )
    if not held:
        lines.append("No venue is marked as held, so there is no held yield to review.")

    fees = []
    for row in store.conn.execute(
        "SELECT DISTINCT source FROM snapshots WHERE source LIKE 'lp:%' AND key='fees_usd'"
    ):
        latest = store.latest_snapshot("fees_usd", source=row["source"])
        old = store.snapshot_at_or_before("fees_usd", cutoff, source=row["source"])
        if latest is None or old is None:
            continue
        token_id = row["source"].split(":")[-1]
        fees.append((token_id, float(latest["value"]) - float(old["value"])))
    if fees:
        earned = ", ".join(f"#{token_id} {_money(delta)}" for token_id, delta in fees)
        lines.append(f"Uncollected fees grew by {earned} over the week (token prices move with them).")
    else:
        lines.append(
            "Fee income over the week is unavailable: no 7-day-old fee read is stored for any"
            " position, so this review cannot say how much fees offset the move."
        )

    return " ".join(lines)


# ------------------------------------------------------------- governance
def governance_section(proposals: list[Proposal], issues: list[str], days: int) -> str:
    """The weekly governance lines, including an empty week: silence would read as broken."""
    blocks = [
        f"- {proposal.name}: {proposal.title} ({proposal.state}, {proposal.created})\n"
        f"  {proposal.url}"
        for proposal in proposals
    ]
    blocks += [f"- unavailable: {issue}" for issue in issues]
    if not blocks:
        return f"Governance — no new proposals in the last {days} days"
    # A hub that did not answer must not read as a quiet week, so the heading
    # says which of the two this is before the blocks explain it.
    head = (
        f"Governance — new proposals in the last {days} days"
        if proposals
        else "Governance — no proposal could be read this week"
    )
    return "\n".join([head, *blocks])


# ------------------------------------------------------------- assembly
def first_fired(when: str) -> str:
    """How a resend names its original time, so a late alert does not read as new."""
    return f"first fired {when}"


def compose(
    pending: list,
    summary_text: str,
    governance: str = "",
    weekly: str = "",
    retried: Set[int] = frozenset(),
    limit: int = 3800,
) -> str:
    """The whole message, newest alerts first, cut to fit one Telegram message.

    `retried` holds the ids that failed to send earlier: their block names the
    time they first fired, so a late alert does not read as a fresh one.
    """
    parts = [f"Crypto monitor digest — {utc_now()[:10]}", summary_text]
    if weekly:
        parts.append(f"Weekly review\n{weekly}")
    if governance:
        parts.append(governance)

    if pending:
        # A retried alert was not held, it was attempted and lost, so the
        # heading says which of the two it is carrying.
        head = (
            f"Alerts since the last digest — {len(pending)}"
            f" ({len(retried)} retried after a failed send)"
            if retried
            else f"Held alerts — {len(pending)} since the last digest"
        )
        blocks: list[str] = []
        used = sum(len(part) for part in parts) + len(head)
        for row in pending:
            when = first_fired(row["time"]) if int(row["id"]) in retried else row["time"]
            block = f"[{row['severity']}] {row['rule']} — {when}\n{row['message']}"
            if used + len(block) > limit:
                break
            blocks.append(block)
            used += len(block)
        omitted = len(pending) - len(blocks)
        section = "\n\n".join([head, *blocks])
        if omitted:
            section += f"\n({omitted} older held alert(s) not shown)"
        parts.append(section)

    parts.append(FOOTER)
    return "\n\n".join(parts)


def gaps_from_status(store: Store) -> list[str]:
    """What the digest must name as incomplete: failed reads and unread ranges.

    A failed source is its own row. A wallet-log scan that succeeded but left
    blocks behind its per-poll chunk cap is not a failure row — it never stopped
    being readable — so it is carried in its own marker and named here. Without
    that, a backlog would look exactly like a quiet scan.
    """
    gaps = [
        row["source"]
        for row in store.fetch_status()
        if int(row["consecutive_failures"]) > 0
    ]
    skipped = store.latest_snapshot("scan_gap", source=WALLET_EVENTS_SOURCE)
    if skipped is not None and int(skipped["value"]) > 0:
        age = parse_iso(utc_now()) - parse_iso(skipped["time"])
        if age <= timedelta(hours=GAP_REPORT_HOURS):
            gaps.append(
                f"wallet logs ({int(skipped['value'])} block(s) not scanned"
                f" at {skipped['time']})"
            )
    return gaps
