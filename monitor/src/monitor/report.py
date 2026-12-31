"""The seven-day dry-run report required by spec section 5.10.

Everything here comes from stored rows: monitor/data/monitor.db, which holds
the same history the rules read. The report scores the five criteria the spec
names — observed coverage, a gap ledger with a cause for each stretch longer
than one hour, no invented continuity, every armed rule accounted for, and a
read-only proof — and prints a plain-text table for each.

`monitor report` exits 0 only when every criterion passes; a failure names the
criterion that missed and why. Nothing here fetches or sends anything.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import Config
from .rules import (
    RULE_APR,
    RULE_APPROVAL,
    RULE_BALANCE,
    RULE_BELOW_TBILL,
    RULE_BETTER_VENUE,
    RULE_DEGRADED,
    RULE_DEPEG,
    RULE_GAS,
    RULE_LP_APPROVAL,
    RULE_LP_VALUE_DROP,
    RULE_POOL_PRICE,
    RULE_PORTFOLIO,
    RULE_POSITION_MOVED,
    RULE_RANGE,
    RULE_RANGE_NEAR,
    RULE_TOKEN_TRANSFER,
    RULE_TVL,
    RULE_WALLET_BALANCE_DROP,
    RULE_WATCHLIST,
    RULE_YIELD_DROP,
    RULE_YIELD_SUSPICIOUS,
)
from .store import Store, iso, parse_iso, utc_now

# The spec's floor for a 7-day window: 140 of 168 hours.
FLOOR_FRACTION = 140 / 168
# Scheduler start times jitter inside an hour. A sample up to this much later
# than one poll interval still counts as the next scheduled read, not a gap.
SAMPLE_GRACE_SECONDS = 600.0
# Rows the poll writes as bookkeeping. They say a run happened, not that a
# source was read, so they do not count as observed samples.
BOOKKEEPING_KEYS = {
    "basis_version",
    "scan_block",
    "scan_gap",
    "scan_gap_since",
    "positions_complete",
    "last_run",
    "run_gap",
    "sources_recovered_at",
    "connected_at",
}
# Sources whose rows are never fetched readings. The digest writes a sent
# marker when Telegram accepts a message; that says a message left, not that a
# source returned data.
NON_READING_SOURCES = frozenset({"poll", "digest"})

# Every rule the monitor can raise, with what it watches. A rule appears in the
# report whether or not it fired: a silence has to be accounted for too.
# Phrases a stored digest must not use for a stretch that was not fully
# observed. Matched case-insensitively against the sent digest text.
OVERCLAIM_PHRASES = (
    "fully covered",
    "full week",
    "week of data",
    "complete week",
    "every hour observed",
)

RULE_CONDITIONS: list[tuple[str, str]] = [
    (RULE_DEPEG, "a stablecoin moves 0.5% off $1.00 (warn) or 2% (critical)"),
    (RULE_PORTFOLIO, "portfolio total moves 10% in 24h"),
    (RULE_BALANCE, "balance read fails twice in a row"),
    (RULE_RANGE, "an LP position crosses a band edge"),
    (RULE_RANGE_NEAR, "an LP position comes inside 5% of a band edge"),
    (RULE_APR, "a pool's fee apr stays under half its 7-day median"),
    (RULE_TVL, "a held pool's tvl falls 25% in 24h"),
    (RULE_POOL_PRICE, "a held pool's price is 2% away from market spot"),
    (RULE_WATCHLIST, "a watchlist price crosses a configured level"),
    (RULE_YIELD_DROP, "a held venue's apy falls 1 point under its 30-day average"),
    (RULE_YIELD_SUSPICIOUS, "a stablecoin venue quotes 15% or more"),
    (RULE_BETTER_VENUE, "another venue beats a held one for 7 straight days"),
    (RULE_BELOW_TBILL, "held stablecoin yield stays under the 3-month bill for 14 days"),
    (RULE_GAS, "one routine transaction costs 0.5% of the amount"),
    (RULE_APPROVAL, "a new token approval on a tracked contract"),
    (RULE_POSITION_MOVED, "an LP position NFT changes owner"),
    (RULE_LP_APPROVAL, "an LP NFT approval or operator approval"),
    (RULE_LP_VALUE_DROP, "an LP position falls 25% in 24h faster than fees explain"),
    (RULE_WALLET_BALANCE_DROP, "a tracked token balance falls 10% between polls"),
    (RULE_TOKEN_TRANSFER, "a tracked token leaves or enters the wallet"),
    (RULE_DEGRADED, "more than half of the run's sources fail"),
]


@dataclass
class Criterion:
    name: str
    passed: bool
    lines: list[str]
    # True when the criterion is a statement by the report, not a check the
    # report made. The text says so plainly instead of printing PASS.
    attestation: bool = False


def parse_end(value: str | None) -> datetime:
    """Parse `--end`: a date or an ISO UTC timestamp; empty means now."""
    if not value:
        return parse_iso(utc_now())
    text = value.strip()
    if len(text) == 10:
        text += "T00:00:00Z"
    if text.endswith("Z"):
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


# ------------------------------------------------------------ coverage
def _window_rows(store: Store, start: datetime, end: datetime) -> list:
    return store.conn.execute(
        "SELECT recorded_at, source, key FROM snapshots"
        " WHERE recorded_at>=? AND recorded_at<=? ORDER BY recorded_at",
        (iso(start), iso(end)),
    ).fetchall()


def _reading_stamps(store: Store, start: datetime, end: datetime) -> tuple[list[datetime], datetime | None]:
    """Timestamps of runs that stored at least one fetched reading.

    The last reading before the window is returned too, so the first hour of
    the window is judged against the same spacing rule as the rest.
    """
    stamps: list[datetime] = []
    seen: set[str] = set()
    for row in _window_rows(store, start, end):
        if (
            row["source"] in NON_READING_SOURCES
            or row["key"] in BOOKKEEPING_KEYS
        ):
            continue
        if row["recorded_at"] not in seen:
            seen.add(row["recorded_at"])
            stamps.append(parse_iso(row["recorded_at"]))
    stamps.sort()
    earlier = store.conn.execute(
        "SELECT recorded_at, source, key FROM snapshots"
        " WHERE recorded_at<? ORDER BY recorded_at DESC LIMIT 200",
        (iso(start),),
    ).fetchall()
    previous = None
    for row in earlier:
        if (
            row["source"] not in NON_READING_SOURCES
            and row["key"] not in BOOKKEEPING_KEYS
        ):
            previous = parse_iso(row["recorded_at"])
            break
    return stamps, previous


def _hour_buckets(
    stamps: list[datetime], previous: datetime | None, start: datetime, total_hours: int
) -> set[int]:
    observed: set[int] = set()
    last = previous
    for stamp in stamps:
        bucket = int((stamp - start).total_seconds() // 3600)
        if bucket < 0 or bucket >= total_hours:
            continue
        spaced = last is None or (stamp - last).total_seconds() <= 3600 + SAMPLE_GRACE_SECONDS
        if spaced:
            observed.add(bucket)
        last = stamp
    return observed


def _missing_runs(observed: set[int], total_hours: int) -> list[tuple[int, int]]:
    runs: list[tuple[int, int]] = []
    start: int | None = None
    for hour in range(total_hours):
        if hour not in observed:
            start = hour if start is None else start
            continue
        if start is not None:
            runs.append((start, hour))
            start = None
    if start is not None:
        runs.append((start, total_hours))
    return runs


def coverage_criterion(
    store: Store, start: datetime, end: datetime, days: int
) -> tuple[Criterion, set[int]]:
    total_hours = days * 24
    stamps, previous = _reading_stamps(store, start, end)
    observed = _hour_buckets(stamps, previous, start, total_hours)
    floor = round(total_hours * FLOOR_FRACTION)
    passed = len(observed) >= floor
    lines = [
        f"{len(observed)} of {total_hours} hours observed (floor {floor}, "
        f"{FLOOR_FRACTION * 100:.1f}% of the window)",
        "an hour counts when a fetched reading lands in it and sits no more than"
        f" one poll interval plus {SAMPLE_GRACE_SECONDS / 60:.0f} minutes after the"
        " previous reading",
    ]
    return Criterion("Observed coverage", passed, lines), observed


def gap_ledger_criterion(
    store: Store,
    start: datetime,
    end: datetime,
    observed: set[int],
    total_hours: int,
) -> Criterion:
    """List unobserved stretches, with the cause marked as inferred.

    The gap times and lengths come from stored readings. The database records
    no cause for a gap, so the cause line is inferred only from whether a poll
    `last_run` marker sits inside it. That cannot tell host archived, endpoint
    dead, read throttled or process stopped by hand apart. This criterion
    therefore prints ATTEST, not PASS, and never fails on an unidentified
    cause.
    """
    missing = _missing_runs(observed, total_hours)
    first_recorded = store.first_run()
    listed: list[str] = []
    short = 0
    for first, last in missing:
        hours = last - first
        if hours <= 1:
            short += 1
            continue
        gap_start = start + timedelta(hours=first)
        gap_end = start + timedelta(hours=last)
        gap_runs = store.runs_between(iso(gap_start), iso(gap_end))
        if gap_runs:
            failed = sorted(
                {
                    name.strip()
                    for row in gap_runs
                    for name in (row["failed_sources"] or "").split(",")
                    if name.strip()
                }
            )
            if failed:
                cause = (
                    f"recorded: poll ran {len(gap_runs)} time(s) inside the gap;"
                    f" failed sources: {', '.join(failed)}"
                )
            else:
                cause = (
                    f"recorded: poll ran {len(gap_runs)} time(s) inside the gap and"
                    " recorded no failed source, yet no reading landed"
                )
            unfinished = sum(1 for row in gap_runs if row["finished_at"] is None)
            if unfinished:
                cause += f"; {unfinished} run(s) did not finish"
        elif first_recorded is None or iso(gap_start) < first_recorded:
            # The gap (or part of it) predates the runs table: fall back to the
            # old inference from poll last_run markers and say so.
            poll_runs = store.conn.execute(
                "SELECT COUNT(*) AS n FROM snapshots WHERE source='poll' AND key='last_run'"
                " AND time>=? AND time<?",
                (iso(gap_start), iso(gap_end)),
            ).fetchone()["n"]
            if poll_runs:
                cause = (
                    f"inferred cause: poll ran {poll_runs} time(s) inside the gap but"
                    " no source returned data"
                )
            else:
                cause = "inferred cause: no poll ran inside the gap"
        else:
            cause = (
                "no poll ran inside the gap (the runs table records none; host"
                " archived, scheduler stopped and stopped by hand look the same here)"
            )
        listed.append(
            f"{iso(gap_start)} to {iso(gap_end)}: {hours:.1f}h — {cause}"
        )
    lines = [
        "ATTESTATION ONLY — not a pass/fail machine check: runs table rows record"
        " poll starts, finishes and failed sources; gaps before the runs table"
        " still infer their cause from poll last_run markers",
        "host archived, scheduler stopped and process stopped by hand cannot be"
        " told apart from inside the database; the listed causes never guess",
    ]
    if listed:
        lines.extend(listed)
    else:
        lines.append("no unobserved stretch longer than one hour")
    if short:
        lines.append(f"{short} single-hour stretch(es) longer than zero and at most one hour, not listed")
    return Criterion("Gap ledger", True, lines, attestation=True)


def continuity_criterion(
    store: Store,
    start: datetime,
    end: datetime,
    observed: int,
    total_hours: int,
    floor: int,
) -> Criterion:
    """Check stored digest texts and state the report's own observed hours.

    Digest texts sent from this version on are stored in the digests table, so
    the report can look for a coverage claim the stored readings do not
    support. Digest texts sent before that and handover texts were never
    stored, so the criterion still prints ATTEST, not PASS, and says what is
    checked.
    """
    digests = store.digests_between(iso(start), iso(end))
    overclaims: list[str] = []
    for row in digests:
        lowered = str(row["body"]).lower()
        for phrase in OVERCLAIM_PHRASES:
            if phrase in lowered:
                overclaims.append(f"{row['sent_at']} says \"{phrase}\"")
    lines: list[str] = []
    if overclaims:
        lines.append(
            "FAIL: a stored digest makes a coverage claim the readings do not"
            " support: " + "; ".join(overclaims)
        )
    elif digests:
        lines.append(
            f"{len(digests)} sent digest text(s) in the window are stored;"
            " none describes the window as fully covered or a full week"
        )
    else:
        lines.append(
            "no sent digest text is stored for the window (digest texts are"
            " stored from this version on, so older windows stay unverifiable)"
        )
    lines.extend(
        [
            f"this report itself states {observed} of {total_hours} hours observed"
            f" (floor {floor}) and does not call a short window fully covered",
            "older digest texts and handover texts outside the database are not"
            " checked",
        ]
    )
    return Criterion("No invented continuity", not overclaims, lines, attestation=True)


# --------------------------------------------------------------- rules
def _series(store: Store, source: str, key: str, start: datetime, end: datetime) -> list[tuple[datetime, float]]:
    rows = store.conn.execute(
        "SELECT time, value FROM snapshots WHERE source=? AND key=?"
        " AND time>=? AND time<=? ORDER BY time",
        (source, key, iso(start), iso(end)),
    ).fetchall()
    return [(parse_iso(row["time"]), float(row["value"])) for row in rows]


def _max_change(points: list[tuple[datetime, float]], hours: float = 24) -> tuple[float, int]:
    """Largest signed-signed magnitude 24h change, and how many pairs existed."""
    best = 0.0
    pairs = 0
    tolerance = timedelta(hours=2)
    target = timedelta(hours=hours)
    for when, value in points:
        wanted = when - target
        candidates = [
            (then, then_value) for then, then_value in points
            if wanted - tolerance <= then <= wanted
        ]
        if not candidates:
            continue
        _, then_value = max(candidates, key=lambda item: item[0])
        if then_value <= 0:
            continue
        pairs += 1
        change = (value - then_value) / then_value
        if abs(change) > abs(best):
            best = change
    return best, pairs


def _rule_firing(store: Store, rule: str, start: datetime, end: datetime) -> tuple[int, int, int]:
    row = store.conn.execute(
        "SELECT COUNT(*) AS n,"
        " COALESCE(SUM(CASE WHEN delivery='ok' THEN 1 ELSE 0 END), 0) AS ok,"
        " COALESCE(SUM(CASE WHEN delivery='failed' THEN 1 ELSE 0 END), 0) AS failed"
        " FROM alerts WHERE rule=? AND time>=? AND time<?",
        (rule, iso(start), iso(end)),
    ).fetchone()
    return int(row["n"]), int(row["ok"]), int(row["failed"])


def _closest(rule: str, cfg: Config, store: Store, start: datetime, end: datetime) -> str:
    """A one-line 'closest it came' figure from stored rows, when one exists."""
    if rule == RULE_DEPEG:
        stable = [t.symbol for t in cfg.tokens if t.stable and t.contract]
        best = 0.0
        reads = 0
        for symbol in stable:
            for _, price in _series(store, "defillama", symbol, start, end):
                reads += 1
                best = max(best, abs(price - 1.0))
        if not reads:
            return "no stored stablecoin price"
        return f"largest deviation {best * 100:.3f}% over {reads} read(s)"

    if rule == RULE_PORTFOLIO:
        change, pairs = _max_change(_series(store, "portfolio", "total_value_usd", start, end))
        if not pairs:
            return "no comparable 24h pair in the window"
        return f"largest 24h move {change * 100:+.1f}% over {pairs} pair(s)"

    if rule == RULE_BALANCE:
        failures = store.failures(f"wallet:{cfg.wallet.label}")
        return f"current consecutive failures: {failures}"

    if rule == RULE_RANGE:
        rows = store.conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(CASE WHEN value=0 THEN 1 ELSE 0 END), 0) AS out"
            " FROM snapshots WHERE key='in_range' AND source LIKE 'lp:%' AND time>=? AND time<=?",
            (iso(start), iso(end)),
        ).fetchone()
        if not rows["n"]:
            return "no in-range reads stored"
        return f"{rows['out']} out-of-range read(s) of {rows['n']}"

    if rule == RULE_RANGE_NEAR:
        pairs = store.conn.execute(
            "SELECT source FROM snapshots WHERE key='tick' AND source LIKE 'lp:%'"
            " AND time>=? AND time<=? GROUP BY source",
            (iso(start), iso(end)),
        ).fetchall()
        closest = None
        reads = 0
        for row in pairs:
            source = row["source"]
            bounds = store.conn.execute(
                "SELECT key, value FROM snapshots WHERE source=? AND key IN"
                " ('tick_lower','tick_upper') ORDER BY time DESC LIMIT 2",
                (source,),
            ).fetchall()
            lower_upper = {b["key"]: int(float(b["value"])) for b in bounds}
            if set(lower_upper) != {"tick_lower", "tick_upper"}:
                continue
            lower, upper = lower_upper["tick_lower"], lower_upper["tick_upper"]
            for _, tick in _series(store, source, "tick", start, end):
                reads += 1
                inside = lower <= int(tick) < upper
                distance = min(
                    abs(1 - 1.0001 ** (lower - int(tick))),
                    abs(1.0001 ** (upper - int(tick)) - 1),
                )
                if inside and (closest is None or distance < closest):
                    closest = distance
        if not reads:
            return "no stored band edges with tick history"
        if closest is None:
            return f"never inside the band over {reads} read(s)"
        return f"closest in-band read {closest * 100:.2f}% from an edge ({reads} read(s))"

    if rule == RULE_APR:
        rows = store.conn.execute(
            "SELECT source, value FROM snapshots WHERE key='fee_apr'"
            " AND source LIKE 'pools:%' AND time>=? AND time<=? ORDER BY source, time",
            (iso(start), iso(end)),
        ).fetchall()
        by_source: dict[str, list[float]] = {}
        for row in rows:
            by_source.setdefault(row["source"], []).append(float(row["value"]))
        if not by_source:
            return "no pool fee apr stored"
        closest = None
        for values in by_source.values():
            ordered = sorted(values)
            median = ordered[len(ordered) // 2] if len(ordered) % 2 else (
                ordered[len(ordered) // 2 - 1] + ordered[len(ordered) // 2]
            ) / 2
            ratio = min(values) / median if median > 0 else float("inf")
            if closest is None or ratio < closest[0]:
                closest = (ratio, min(values), median, len(values))
        _, lowest, median, reads = closest
        return (
            f"lowest pool read {lowest * 100:.2f}% vs median"
            f" {median * 100:.2f}% ({reads} read(s))"
        )

    if rule == RULE_TVL:
        sources = [
            row["source"]
            for row in store.conn.execute(
                "SELECT DISTINCT source FROM snapshots WHERE key='tvl_usd'"
                " AND source LIKE 'pools:%' AND time>=? AND time<=?",
                (iso(start), iso(end)),
            ).fetchall()
        ]
        best = 0.0
        pairs = 0
        for source in sources:
            change, count = _max_change(_series(store, source, "tvl_usd", start, end))
            pairs += count
            best = max(best, -change)
        if not pairs:
            return "no comparable 24h tvl pair in the window"
        return f"largest 24h drop {best * 100:.1f}% over {pairs} pair(s)"

    if rule == RULE_POOL_PRICE:
        return "paired pool tick and spot quotes are not stored historically"

    if rule == RULE_WATCHLIST:
        if not cfg.watchlist:
            return "no watchlist entry in config.yaml"
        best = None
        for entry in cfg.watchlist:
            symbol = str(entry["symbol"]).upper()
            levels = [float(entry[d]) for d in ("above", "below") if entry.get(d) is not None]
            for _, price in _series(store, "defillama", symbol, start, end):
                for level in levels:
                    distance = abs(price - level) / level if level else 1.0
                    best = distance if best is None else min(best, distance)
        if best is None:
            return "no stored watchlist price"
        return f"closest stored price came within {best * 100:.2f}% of a level"

    if rule in (RULE_YIELD_DROP, RULE_YIELD_SUSPICIOUS, RULE_BETTER_VENUE, RULE_BELOW_TBILL):
        from .rules import daily_series

        at_now = iso(end)
        if rule == RULE_YIELD_DROP:
            held = [v for v in cfg.yield_venues if v.held]
            if not held:
                return "no yield venue marked as held"
            days = [
                len(daily_series(store, f"yields:{v.name}", "apy", 30, at_now))
                for v in held
            ]
            return f"held venue daily series: {min(days)} day(s) stored (rule needs 20)"
        if rule == RULE_YIELD_SUSPICIOUS:
            highest = None
            for venue in cfg.yield_venues:
                for _, apy in _series(store, f"yields:{venue.name}", "apy", start, end):
                    highest = apy if highest is None else max(highest, apy)
            if highest is None:
                return "no stored venue rate"
            return f"highest stored apy {highest * 100:.2f}%"
        if rule == RULE_BETTER_VENUE:
            return "weekly comparison needs 7 common daily reads per venue pair"
        held_stable = [v for v in cfg.yield_venues if v.held and v.stable]
        if not held_stable:
            return "no stablecoin venue marked as held"
        bill_days = len(daily_series(store, "fred:DTB3", "tbill_3m", 16, at_now))
        venue_days = min(
            (len(daily_series(store, f"yields:{v.name}", "apy", 16, at_now)) for v in held_stable),
            default=0,
        )
        return f"common days stored with the t-bill: {min(bill_days, venue_days)} (rule needs 14)"

    if rule == RULE_GAS:
        amount = float(cfg.gas.get("amount_usd") or 600)
        share = [
            value / amount
            for _, value in _series(store, "gas", "cost_usd", start, end)
            if amount > 0
        ]
        if not share:
            return "no stored gas cost"
        return f"highest cost share {max(share) * 100:.3f}% of ${amount:,.0f}"

    if rule in (RULE_APPROVAL, RULE_POSITION_MOVED, RULE_LP_APPROVAL, RULE_TOKEN_TRANSFER):
        row = store.latest_snapshot("scan_block", source="wallet_events")
        if row is None:
            return "no wallet-log scan stored"
        return f"no events in the window; log scan boundary block {int(row['value'])}"

    if rule == RULE_LP_VALUE_DROP:
        sources = [
            row["source"]
            for row in store.conn.execute(
                "SELECT DISTINCT source FROM snapshots WHERE key='value_usd'"
                " AND source LIKE 'lp:%' AND time>=? AND time<=?",
                (iso(start), iso(end)),
            ).fetchall()
        ]
        best = 0.0
        pairs = 0
        for source in sources:
            change, count = _max_change(_series(store, source, "value_usd", start, end))
            pairs += count
            best = max(best, -change)
        if not pairs:
            return "no comparable 24h position value pair in the window"
        return f"largest 24h drop {best * 100:.1f}% over {pairs} pair(s)"

    if rule == RULE_WALLET_BALANCE_DROP:
        symbol_rows = store.conn.execute(
            "SELECT DISTINCT key FROM snapshots WHERE source=? AND time>=? AND time<=?",
            (f"wallet:{cfg.wallet.label}", iso(start), iso(end)),
        ).fetchall()
        best = 0.0
        pairs = 0
        for row in symbol_rows:
            points = _series(store, f"wallet:{cfg.wallet.label}", row["key"], start, end)
            for (_, old), (_, new) in zip(points, points[1:]):
                if old <= 0:
                    continue
                pairs += 1
                best = max(best, (old - new) / old)
        if not pairs:
            return "no consecutive balance reads in the window"
        return f"largest poll-to-poll drop {best * 100:.1f}% over {pairs} pair(s)"

    if rule == RULE_DEGRADED:
        recorded = store.runs_between(iso(start), iso(end))
        if not recorded:
            return "no recorded run in the window"
        worst = max(
            len(
                [
                    name
                    for name in (row["failed_sources"] or "").split(",")
                    if name.strip()
                ]
            )
            for row in recorded
        )
        if worst:
            return f"{len(recorded)} recorded run(s); most failed sources in one run: {worst}"
        return f"{len(recorded)} recorded run(s), none with a failed source"

    return "no stored metric for this rule"


def rules_criterion(
    cfg: Config, store: Store, start: datetime, end: datetime
) -> Criterion:
    lines: list[str] = []
    undelivered: list[str] = []
    for rule, condition in RULE_CONDITIONS:
        fired, delivered, failed = _rule_firing(store, rule, start, end)
        if fired:
            evidence = f"fired {fired}, delivered {delivered}"
            if failed:
                evidence += f", failed {failed}"
            if delivered == 0:
                undelivered.append(f"{rule} ({evidence})")
        else:
            evidence = f"never triggered — {condition}; closest: {_closest(rule, cfg, store, start, end)}"
        lines.append(f"{rule}: {evidence}")
    passed = not undelivered
    if undelivered:
        lines.append(
            "FAIL: fired but never delivered in the window: "
            + ", ".join(undelivered)
        )
    return Criterion("Rules accounted for", passed, lines)


# ----------------------------------------------------------- read-only
def read_only_criterion(package_dir: Path) -> Criterion:
    from .cli import SIGNING_LIBS

    texts = "\n".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in package_dir.rglob("*.py")
    )
    imported = [
        lib for lib in SIGNING_LIBS
        if re.search(rf"(?m)^\s*(?:import|from)\s+{re.escape(lib)}\b", texts)
    ]
    requirements = package_dir.parents[1] / "requirements.txt"
    listed: list[str] = []
    if requirements.exists():
        text = requirements.read_text(encoding="utf-8")
        listed = [
            lib for lib in SIGNING_LIBS
            if re.search(rf"(?mi)^\s*{re.escape(lib)}\s*(?:[=<>~!]|$)", text)
        ]
    passed = not imported and not listed
    lines = [
        f"signing or key libraries imported in source: {', '.join(imported) or 'none'}",
        f"signing or key libraries listed in requirements.txt: {', '.join(listed) or 'none'}",
        "scope: this check scans the source tree and requirements.txt only; it"
        " does not inspect stored rows or log files",
        "the program holds no wallet key and has no transaction-signing path",
    ]
    return Criterion("Read-only proven", passed, lines)


# --------------------------------------------------------------- report
@dataclass
class Report:
    days: int
    start: str
    end: str
    criteria: list[Criterion]
    text: str

    @property
    def passed(self) -> bool:
        return all(criterion.passed for criterion in self.criteria)


def build_report(
    cfg: Config,
    store: Store,
    days: int = 7,
    end: datetime | None = None,
    package_dir: Path | None = None,
) -> Report:
    if days < 1:
        raise ValueError("days must be at least 1")
    end_at = end or parse_iso(utc_now())
    start_at = end_at - timedelta(days=days)
    total_hours = days * 24
    floor = round(total_hours * FLOOR_FRACTION)

    coverage, observed = coverage_criterion(store, start_at, end_at, days)
    gaps = gap_ledger_criterion(store, start_at, end_at, observed, total_hours)
    continuity = continuity_criterion(
        store, start_at, end_at, len(observed), total_hours, floor
    )
    rules = rules_criterion(cfg, store, start_at, end_at)
    readable = read_only_criterion(package_dir or Path(__file__).resolve().parent)
    criteria = [coverage, gaps, continuity, rules, readable]

    snapshot_total = store.snapshot_count()
    alert_total = store.conn.execute("SELECT COUNT(*) AS n FROM alerts").fetchone()["n"]
    lines = [
        f"Crypto monitor dry-run report — {iso(start_at)} to {iso(end_at)}"
        f" ({days} day(s), {total_hours} hours)",
        f"Database: {store.path} ({snapshot_total} snapshot row(s), {alert_total} alert(s))",
        "",
    ]
    for number, criterion in enumerate(criteria, start=1):
        if criterion.attestation:
            mark = "ATTEST" if criterion.passed else "FAIL"
        else:
            mark = "PASS" if criterion.passed else "FAIL"
        lines.append(f"{number}. {criterion.name}: {mark}")
        lines.extend(f"   {line}" for line in criterion.lines)
        lines.append("")
    lines.append("VERDICT: PASS" if all(c.passed for c in criteria) else "VERDICT: FAIL")
    if any(c.attestation for c in criteria):
        lines.append(
            "Note: an ATTEST line is stated by this report, not machine-checked;"
            " see its lines for what is missing."
        )
    return Report(
        days=days,
        start=iso(start_at),
        end=iso(end_at),
        criteria=criteria,
        text="\n".join(lines),
    )
