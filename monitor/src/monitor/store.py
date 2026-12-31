"""SQLite storage: snapshots, fetch_status, alerts, rule_state.

Only these four tables exist. Values are written with the source they came from
and the provider's timestamp, so nothing downstream has to guess.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    time         TEXT NOT NULL,          -- provider timestamp (UTC ISO8601)
    source       TEXT NOT NULL,          -- e.g. defillama, wallet:trust_wallet
    key          TEXT NOT NULL,          -- e.g. USDT, BNB, total_value_usd
    value        REAL NOT NULL,
    unit         TEXT NOT NULL,          -- USD, TOKEN, RATIO
    recorded_at  TEXT NOT NULL,          -- when this run wrote the row
    UNIQUE (source, key, time)
);

CREATE TABLE IF NOT EXISTS fetch_status (
    source               TEXT PRIMARY KEY,
    last_success         TEXT,
    last_error           TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    updated_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS alerts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    time        TEXT NOT NULL,
    rule        TEXT NOT NULL,
    severity    TEXT NOT NULL,           -- critical | digest
    message     TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    delivered   INTEGER NOT NULL DEFAULT 0,
    delivery    TEXT                     -- ok | failed | capped | quiet | unsent | superseded
);

CREATE TABLE IF NOT EXISTS sends (
    id  INTEGER PRIMARY KEY AUTOINCREMENT,
    at  TEXT NOT NULL                  -- when telegram accepted one message
);

CREATE TABLE IF NOT EXISTS rule_state (
    rule       TEXT PRIMARY KEY,
    last_fired TEXT,
    counter    INTEGER NOT NULL DEFAULT 0
);

-- One row per poll run. A run writes the row before its first read and
-- finishes it with the sources that failed, so a gap in the readings can name
-- a recorded cause instead of only an inference.
CREATE TABLE IF NOT EXISTS runs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at     TEXT NOT NULL,
    finished_at    TEXT,
    ok             INTEGER NOT NULL DEFAULT 0,
    failed_sources TEXT NOT NULL DEFAULT ''
);

-- The full text of each digest Telegram accepted, so the report can check
-- what was actually sent for a coverage claim the readings do not support.
CREATE TABLE IF NOT EXISTS digests (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    sent_at TEXT NOT NULL,
    body    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_snapshots_key_time ON snapshots (key, time);
CREATE INDEX IF NOT EXISTS idx_runs_started ON runs (started_at);
CREATE INDEX IF NOT EXISTS idx_digests_sent ON digests (sent_at);
CREATE INDEX IF NOT EXISTS idx_snapshots_time ON snapshots (time);
CREATE INDEX IF NOT EXISTS idx_alerts_time ON alerts (time);
CREATE INDEX IF NOT EXISTS idx_alerts_fingerprint ON alerts (fingerprint);
CREATE INDEX IF NOT EXISTS idx_sends_at ON sends (at);
"""

# The one-shot fixes Store._migrate has, by method name, in the order an older
# database must run them. A step's number is its place here plus one, and
# `PRAGMA user_version` holds the last number that ran, so an open database runs
# only the steps it has not had yet. A step that has shipped keeps its slot, so a
# later step never takes its number. Names, not functions: the guard test stubs
# one to watch whether it ran.
MIGRATION_STEPS = ("_migrate_pool_less_positions",)

# How much snapshot history the database keeps. Every poll row stays for
# FULL_DAYS days; rows between FULL_DAYS and HOURLY_DAYS old keep the last row
# of each hour per source and key; rows between HOURLY_DAYS and DAILY_DAYS old
# keep the last row of each day; older rows are dropped. The 7-day report reads
# the full rows, and the rules read at most 30 days of history (yield averages,
# T-bill streak, 7-day medians). A poll every 30 minutes writes about 1,500
# rows (0.3 MB) a day, so a week of full rows plus hourly and daily roll-ups
# stays near 7 MB, under the Worker's 10 MB backup limit. Runs and accepted
# digest texts older than DAILY_DAYS are dropped too, because a 30-minute poll
# adds 48 run rows a day.
FULL_DAYS = 7
HOURLY_DAYS = 14
DAILY_DAYS = 180


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso(ts: float | int | datetime) -> str:
    if isinstance(ts, datetime):
        dt = ts.astimezone(timezone.utc)
    else:
        dt = datetime.fromtimestamp(float(ts), tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.commit()

    def _migrate(self) -> None:
        """One-shot fixes for databases an older version left behind.

        Kept out of every open: `PRAGMA user_version` records what has run, so a
        fresh or already-migrated database writes nothing here.
        """
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        for number, name in enumerate(MIGRATION_STEPS, start=1):
            if version < number:
                getattr(self, name)()
                version = number
        self.conn.execute(f"PRAGMA user_version={version}")

    def _migrate_pool_less_positions(self) -> None:
        # Position sources now name their pool (`lp:<pool>:<token_id>`). Rows from
        # the older `lp:<token_id>` naming are unreachable and only inflate the
        # count; the pattern spares every row this version writes.
        self.conn.execute(
            "DELETE FROM snapshots WHERE source LIKE 'lp:%'"
            " AND source NOT LIKE 'lp:0x%:%'"
        )

    # -- snapshots -------------------------------------------------------
    def record_snapshot(
        self, source: str, key: str, value: float, unit: str, observed_at: str
    ) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO snapshots (time, source, key, value, unit, recorded_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (observed_at, source, key, float(value), unit, utc_now()),
        )
        self.conn.commit()

    def replace_snapshot(
        self, source: str, key: str, value: float, unit: str, observed_at: str
    ) -> None:
        """Keep one row for a marker whose new value supersedes the old one.

        `record_snapshot` is keyed on (source, key, time), so two writes in the
        same second would silently drop the second. A scan boundary is a
        position, not a history, and it must advance even then.
        """
        self.conn.execute(
            "DELETE FROM snapshots WHERE source=? AND key=?", (source, key)
        )
        self.conn.execute(
            "INSERT INTO snapshots (time, source, key, value, unit, recorded_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (observed_at, source, key, float(value), unit, utc_now()),
        )
        self.conn.commit()

    def latest_snapshot(self, key: str, source: str | None = None) -> sqlite3.Row | None:
        if source:
            cur = self.conn.execute(
                "SELECT * FROM snapshots WHERE key=? AND source=? ORDER BY time DESC LIMIT 1",
                (key, source),
            )
        else:
            cur = self.conn.execute(
                "SELECT * FROM snapshots WHERE key=? ORDER BY time DESC LIMIT 1", (key,)
            )
        return cur.fetchone()

    def has_snapshot(self, key: str, source_like: str) -> bool:
        """Whether any row matches, for sources whose name carries an address."""
        row = self.conn.execute(
            "SELECT 1 FROM snapshots WHERE key=? AND source LIKE ? LIMIT 1",
            (key, source_like),
        ).fetchone()
        return row is not None

    def snapshot_at_or_before(self, key: str, when: str, source: str | None = None):
        if source:
            cur = self.conn.execute(
                "SELECT * FROM snapshots WHERE key=? AND source=? AND time<=?"
                " ORDER BY time DESC LIMIT 1",
                (key, source, when),
            )
        else:
            cur = self.conn.execute(
                "SELECT * FROM snapshots WHERE key=? AND time<=? ORDER BY time DESC LIMIT 1",
                (key, when),
            )
        return cur.fetchone()

    def last_written(self) -> str | None:
        """When the newest row in this database was written, or None if it is empty.

        The poll prints this age at start so a broken cache chain is visible in
        the log: a fresh runner whose restore found nothing shows an empty
        database, and a stale restore shows how old the state it runs on is.
        """
        row = self.conn.execute(
            "SELECT MAX(t) AS t FROM ("
            " SELECT MAX(recorded_at) AS t FROM snapshots"
            " UNION ALL SELECT MAX(updated_at) FROM fetch_status"
            " UNION ALL SELECT MAX(time) FROM alerts"
            " UNION ALL SELECT MAX(at) FROM sends"
            " UNION ALL SELECT MAX(last_fired) FROM rule_state)"
        ).fetchone()
        return row["t"] if row and row["t"] else None

    def snapshot_count(self, source: str | None = None) -> int:
        if source:
            row = self.conn.execute(
                "SELECT COUNT(*) AS n FROM snapshots WHERE source=?", (source,)
            ).fetchone()
        else:
            row = self.conn.execute("SELECT COUNT(*) AS n FROM snapshots").fetchone()
        return int(row["n"])

    # -- fetch_status ----------------------------------------------------
    def mark_success(self, source: str) -> None:
        self.conn.execute(
            "INSERT INTO fetch_status (source, last_success, last_error, consecutive_failures, updated_at)"
            " VALUES (?, ?, NULL, 0, ?)"
            " ON CONFLICT(source) DO UPDATE SET last_success=excluded.last_success,"
            " last_error=NULL, consecutive_failures=0, updated_at=excluded.updated_at",
            (source, utc_now(), utc_now()),
        )
        self.conn.commit()

    def mark_failure(self, source: str, error: str) -> int:
        self.conn.execute(
            "INSERT INTO fetch_status (source, last_success, last_error, consecutive_failures, updated_at)"
            " VALUES (?, NULL, ?, 1, ?)"
            " ON CONFLICT(source) DO UPDATE SET last_error=excluded.last_error,"
            " consecutive_failures=fetch_status.consecutive_failures+1,"
            " updated_at=excluded.updated_at",
            (source, error[:500], utc_now()),
        )
        self.conn.commit()
        return self.failures(source)

    def failures(self, source: str) -> int:
        row = self.conn.execute(
            "SELECT consecutive_failures FROM fetch_status WHERE source=?", (source,)
        ).fetchone()
        return int(row["consecutive_failures"]) if row else 0

    def fetch_status(self) -> list[sqlite3.Row]:
        return list(self.conn.execute("SELECT * FROM fetch_status ORDER BY source"))

    # -- alerts ----------------------------------------------------------
    def record_alert(
        self, rule: str, severity: str, message: str, fingerprint: str
    ) -> int:
        cur = self.conn.execute(
            "INSERT INTO alerts (time, rule, severity, message, fingerprint)"
            " VALUES (?, ?, ?, ?, ?)",
            (utc_now(), rule, severity, message, fingerprint),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def set_delivery(self, alert_id: int, delivered: bool, delivery: str) -> None:
        """Record what happened to one alert."""
        self.conn.execute(
            "UPDATE alerts SET delivered=?, delivery=? WHERE id=?",
            (1 if delivered else 0, delivery, alert_id),
        )
        self.conn.commit()

    def record_send(self) -> None:
        """One row per Telegram message the api accepted.

        The hourly cap counts these rows, not alert rows: one digest message can
        carry several held alerts and must spend one slot for all of them.
        """
        self.conn.execute("INSERT INTO sends (at) VALUES (?)", (utc_now(),))
        self.conn.commit()

    def alerts_since(self, when: str) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                "SELECT * FROM alerts WHERE time>=? ORDER BY time DESC", (when,)
            )
        )

    def sent_since(self, when: str) -> int:
        """Telegram messages that left in the window.

        A digest message that carries ten held alerts is one message, so this
        counts `sends` rows, not the alert rows that went with it. The alert's own
        `time` is when the rule raised it, which can be hours before a retry
        sends it; counting that would let a backlog all leave at once, because
        every late retry was raised outside the window. The send is recorded
        when the api accepts it, so the count follows what left in the hour.
        """
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM sends WHERE at>=?", (when,)
        ).fetchone()
        return int(row["n"])

    def delivery_counts(self, hours: float = 24) -> dict[str, int]:
        """Alerts raised in the window, counted by what happened to each one."""
        cutoff = iso(parse_iso(utc_now()) - timedelta(hours=hours))
        rows = self.conn.execute(
            "SELECT COALESCE(delivery, 'pending') AS state, COUNT(*) AS n"
            " FROM alerts WHERE time>=? GROUP BY state",
            (cutoff,),
        )
        return {row["state"]: int(row["n"]) for row in rows}

    def pending_alerts(self) -> list[sqlite3.Row]:
        """Held for the digest: quiet-hours and over-cap alerts that were never sent."""
        return list(
            self.conn.execute(
                "SELECT * FROM alerts WHERE delivered=0 AND delivery IN ('quiet','capped')"
                " ORDER BY id DESC"
            )
        )

    def retry_alerts(
        self, within_hours: float = 24, cap: int | None = 5
    ) -> list[sqlite3.Row]:
        """Failed sends recent enough to still be worth one more attempt.

        `unsent` is absent on purpose: it means no bot token or chat id was
        configured, so no message was ever expected then and sending one later
        would be news the reader never asked for. `failed` is the opposite, a
        send that was tried and did not arrive; one retry while it is still
        current is the difference between a late alert and a lost one.

        Oldest first, so the rows nearest to falling out of the window are the
        ones that go, and never more than `cap` in one digest.
        """
        cutoff = iso(parse_iso(utc_now()) - timedelta(hours=within_hours))
        sql = (
            "SELECT * FROM alerts WHERE delivered=0 AND delivery='failed'"
            " AND time>=? ORDER BY time ASC, id ASC"
        )
        args: list[Any] = [cutoff]
        if cap is not None:
            sql += " LIMIT ?"
            args.append(cap)
        return list(self.conn.execute(sql, args))

    def undelivered_alerts(self, older_than_hours: float = 24) -> list[sqlite3.Row]:
        """Alerts that were never delivered and are past the retry window.

        `retry_alerts` covers the first 24 hours, so anything here has already
        had its chance and is now a permanent gap rather than a pending one.
        Oldest first, so the age reported is the age of the oldest one.

        `superseded` is the one exclusion: the condition that caused the alert
        was fixed later, so the missing send is history rather than an open gap.
        The row keeps `delivered=0` because it really was never sent.
        """
        cutoff = iso(parse_iso(utc_now()) - timedelta(hours=older_than_hours))
        return list(
            self.conn.execute(
                "SELECT * FROM alerts WHERE delivered=0 AND time<?"
                " AND (delivery IS NULL OR delivery!='superseded')"
                " ORDER BY time ASC, id ASC",
                (cutoff,),
            )
        )

    def recent_alerts(self, limit: int = 5) -> list[sqlite3.Row]:
        return list(
            self.conn.execute("SELECT * FROM alerts ORDER BY id DESC LIMIT ?", (limit,))
        )

    # -- rule_state ------------------------------------------------------
    def rule_state(self, rule: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM rule_state WHERE rule=?", (rule,)
        ).fetchone()

    def mark_rule_fired(self, rule: str) -> None:
        self.conn.execute(
            "INSERT INTO rule_state (rule, last_fired, counter) VALUES (?, ?, 1)"
            " ON CONFLICT(rule) DO UPDATE SET last_fired=excluded.last_fired,"
            " counter=rule_state.counter+1",
            (rule, utc_now()),
        )
        self.conn.commit()

    def last_fired(self, rule: str) -> str | None:
        row = self.rule_state(rule)
        return row["last_fired"] if row else None

    def rule_states(self) -> list[sqlite3.Row]:
        return list(self.conn.execute("SELECT * FROM rule_state ORDER BY rule"))

    # -- runs and digests --------------------------------------------------
    def start_run(self, started_at: str | None = None) -> int:
        """Record that a poll started; returns the run id for finish_run."""
        cur = self.conn.execute(
            "INSERT INTO runs (started_at) VALUES (?)",
            (started_at or utc_now(),),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def finish_run(self, run_id: int, failed_sources: list[str]) -> None:
        """Close a run row with the sources that came back unavailable."""
        self.conn.execute(
            "UPDATE runs SET finished_at=?, ok=?, failed_sources=? WHERE id=?",
            (
                utc_now(),
                0 if failed_sources else 1,
                ", ".join(failed_sources),
                run_id,
            ),
        )
        self.conn.commit()

    def runs_between(self, start: str, end: str) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                "SELECT * FROM runs WHERE started_at>=? AND started_at<?"
                " ORDER BY started_at, id",
                (start, end),
            )
        )

    def first_run(self) -> str | None:
        row = self.conn.execute("SELECT MIN(started_at) FROM runs").fetchone()
        return row[0] if row else None

    def record_digest(self, body: str) -> None:
        """Store the text of a digest Telegram accepted."""
        self.conn.execute(
            "INSERT INTO digests (sent_at, body) VALUES (?, ?)",
            (utc_now(), body),
        )
        self.conn.commit()

    def digests_between(self, start: str, end: str) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                "SELECT sent_at, body FROM digests WHERE sent_at>=? AND sent_at<=?"
                " ORDER BY sent_at, id",
                (start, end),
            )
        )

    # -- retention --------------------------------------------------------
    def prune_snapshots(self, now: datetime | None = None) -> int:
        """Keep full rows for a week, then hourly, then daily, then drop.

        Rows newer than FULL_DAYS keep every poll. Rows between FULL_DAYS and
        HOURLY_DAYS old keep the last row of each hour per source and key;
        rows between HOURLY_DAYS and DAILY_DAYS old keep the last row of each
        day. Each kept row stands for the value at the end of its hour or day.
        Snapshot rows older than DAILY_DAYS go, and so do run rows and digest
        texts older than that. Returns the number of rows removed. The file is
        compacted with VACUUM when anything was removed, so the backup shrinks
        with the table instead of keeping free pages.
        """
        now = now or datetime.now(timezone.utc)
        full = iso(now - timedelta(days=FULL_DAYS))
        hourly = iso(now - timedelta(days=HOURLY_DAYS))
        daily = iso(now - timedelta(days=DAILY_DAYS))
        per_hour = (
            self.conn.execute(
                "DELETE FROM snapshots WHERE time < ? AND time >= ?"
                " AND id NOT IN ("
                "   SELECT MAX(id) FROM snapshots"
                "   WHERE time < ? AND time >= ?"
                "   GROUP BY source, key, substr(time, 1, 13)"
                " )",
                (full, hourly, full, hourly),
            ).rowcount
            or 0
        )
        per_day = (
            self.conn.execute(
                "DELETE FROM snapshots WHERE time < ? AND time >= ?"
                " AND id NOT IN ("
                "   SELECT MAX(id) FROM snapshots"
                "   WHERE time < ? AND time >= ?"
                "   GROUP BY source, key, substr(time, 1, 10)"
                " )",
                (hourly, daily, hourly, daily),
            ).rowcount
            or 0
        )
        dropped = (
            self.conn.execute(
                "DELETE FROM snapshots WHERE time < ?", (daily,)
            ).rowcount
            or 0
        )
        old_runs = (
            self.conn.execute(
                "DELETE FROM runs WHERE started_at < ?", (daily,)
            ).rowcount
            or 0
        )
        old_digests = (
            self.conn.execute(
                "DELETE FROM digests WHERE sent_at < ?", (daily,)
            ).rowcount
            or 0
        )
        self.conn.commit()
        removed = per_hour + per_day + dropped + old_runs + old_digests
        if removed:
            self.conn.execute("VACUUM")
        return removed

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: Iterable[Any]) -> None:
        self.close()
