"""Command line: monitor once | status | digest | test-alert | check-keys."""

from __future__ import annotations

import argparse
import importlib.util
import os
import re
import sys
import time
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import requests

from . import __version__, heartbeat, positionstate
from .config import MONITOR_DIR, SECRET_KEY_RE, Config, ConfigError, load_config
from .digest import (
    POLL_SOURCE,
    collect_facts,
    compose,
    first_fired,
    gaps_from_status,
    governance_section,
    summary as build_summary,
    weekly_review,
)
from .fetch.balances import BalanceFetchError, fetch_balances
from .fetch.lp import LPFetchError, Position, apply_prices, fetch_positions, short_id
from .fetch.gas import SOURCE as GAS_SOURCE, GasFetchError, fetch_gas_price, gas_read
from .fetch.gas import settings as gas_settings
from .fetch.lp_stream import SOURCE as STREAM_SOURCE
from .fetch.lp_stream import StreamError, trigger_watch, watch
from .fetch.governance import mark_seen, new_proposals
from .fetch.poolstats import SOURCE as POOL_SOURCE
from .fetch.poolstats import PoolStats, PoolStatsError, fetch_pool_stats
from .fetch.prices import PriceFetchError, fetch_prices
from .fetch.wallet_events import SOURCE as WALLET_EVENTS_SOURCE
from .fetch.wallet_events import WalletEventsError, latest_block, scan as scan_wallet_events
from .exchange import ExchangeError, adapter_for
from .fetch.yields import (
    SOURCE as YIELD_SOURCE,
    TB_SOURCE,
    YieldFetchError,
    backfill as backfill_yields,
    fetch_tbill,
    fetch_yields,
    stored_reads,
    stored_tbill,
)
from .notify import SEVERITY_RANK, Notifier, NotifyError, proxy_problem
from .report import build_report, parse_end
from .rules import (
    Event,
    RULE_BALANCE,
    RULE_DEPEG,
    RULE_PORTFOLIO,
    RULE_RANGE,
    RULE_RANGE_NEAR,
    apr_status,
    compact_usd,
    daily_series,
    evaluate,
    gas_status,
    pool_price_status,
    RULE_DEGRADED,
    wallet_events_status,
    portfolio_baseline,
    tvl_status,
    watchlist_status,
    yield_events,
)
from .store import Store, iso, parse_iso, utc_now

PRICE_SOURCE = "defillama"
LP_SOURCE = "pancake_v3"
# 2 = wallet tokens + lp value. Changing the total's meaning restarts its history,
# so the 24h rule compares like with like instead of reading the change as a move.
PORTFOLIO_BASIS = 2

# eth_getLogs refuses a toBlock past the head of the node that answers it. The
# configured endpoint is load balanced, so a head read from one node can be ahead
# of the next: the poll log shows lags of 8 and 18 blocks. Every scan stops short
# of the head by this many blocks (about 48 seconds of BSC blocks) so its range
# is one the node answering the log query has already seen; on a 15-minute poll
# the lost latency is immaterial.
HEAD_MARGIN = 64
# One poll reads at most this many lookback-sized eth_getLogs ranges, so a long
# outage is caught up in chunks rather than one unbounded request. Whatever is
# left over is reported and read by the next poll. Each chunk sends one
# eth_getLogs per watched token contract and per position id (11 requests with
# the current config), so 10 chunks is at most 110 requests per poll rather
# than the 330 a 30-chunk cap allowed. At the 10,000-block lookback that is
# 100,000 blocks per poll, about 12 hours of chain at 0.45 s per block: a day's
# backlog clears in about two polls, and a week's takes about 15.
MAX_CHUNKS_PER_POLL = 10
# A backlog is normal while catching up. Only a backlog still present after this
# long turns the heartbeat red; otherwise a week of catch-up would fail every
# run and hide a real fault behind expected noise.
WALLET_BACKLOG_FAIL_HOURS = 24.0
# Leave room inside the workflow's ten-minute limit for the other reads and
# sends. A slow node stops the wallet scan instead of killing the whole job.
MAX_SCAN_SECONDS = 420.0

# Assembled at runtime so a plain text search of the source finds no route names.
FORBIDDEN = ["ord" + "er", "with" + "draw", "trans" + "fer", "appro" + "ve"]
SIGNING_LIBS = ["web3", "eth_account", "eth_keys", "eth_abi", "bitcoinlib", "solana", "bip_utils"]
# A pool address as `_position_source` writes it: whatever the rpc returned, lowercased.
POOL_ADDRESS_RE = re.compile(r"0x[0-9a-f]{40}")


def _fail(message: str) -> int:
    print(f"error: {message}", file=sys.stderr)
    return 1


def _open(cfg: Config) -> Store:
    return Store(cfg.db_path)


def _price_rows(store: Store) -> list:
    return list(
        store.conn.execute(
            "SELECT key, value, time FROM snapshots s"
            " WHERE source=? AND time = (SELECT MAX(time) FROM snapshots"
            "   WHERE source=? AND key=s.key)"
            " ORDER BY key",
            (PRICE_SOURCE, PRICE_SOURCE),
        )
    )


def _money(value: float) -> str:
    return f"${value:,.2f}"


def _cost(value: float) -> str:
    """A fee: never rounded into a false zero just because it is below a cent."""
    if value <= 0 or value >= 0.01:
        return _money(value)
    places = 4
    while places < 12 and round(value, places) == 0:
        places += 1
    return f"${value:,.{places}f}"


# Column the pool figures sit under, so they read as part of the position above.
_LP_INDENT = " " * 13




def _ensure_portfolio_basis(store: Store) -> None:
    row = store.latest_snapshot("basis_version", source="portfolio")
    if row is not None and int(row["value"]) == PORTFOLIO_BASIS:
        return
    when = utc_now()
    store.record_snapshot("portfolio", "basis_version", PORTFOLIO_BASIS, "VERSION", when)
    print(
        f"portfolio   history restarted at {when}: the 24h rule now compares"
        " wallet + lp value, so it needs a fresh day"
    )


# ---------------------------------------------------------------- once
RETRY_WITHIN_HOURS = 6.0    # older failures wait for the 08:00 digest
# A route that is down must not spend the run's five minutes on 15-second
# timeouts, so the retry stops after this many refused sends.
MAX_RETRY_FAILURES = 3


def _retry_failed(
    notifier: Notifier, store: Store, cfg: Config, events: Sequence[Event] = ()
) -> tuple[int, int]:
    """One more attempt at the sends that failed in an earlier run.

    The digest stays the backstop, so this only reaches six hours back; it keeps
    a short outage or a proxy hiccup from costing a day. It runs before this
    run's own sends, so a message that just failed is not tried twice within the
    same minute, and it spends only the hour's remaining headroom, so the alert
    cap still means what it says.

    A late alert does not get the slot a live one needs. deliver() puts the
    worst event first, but it runs after this, so a slot spent here is already
    gone. One slot is therefore held back for each critical event this run
    raised, and an old digest-tier failure waits for a later poll instead.

    The rule's cooldown is left alone: the alert was due when the rule fired, so
    delivering it late must not push the next alert about that rule out again.

    Returns (delivered, failed), so the caller can tell a run whose every send
    was refused from one that simply had nothing to send.
    """
    if not notifier.configured:
        return 0, 0
    hour_ago = iso(parse_iso(utc_now()) - timedelta(hours=1))
    # One message is one slot, so this asks how many messages the hour has left.
    room = cfg.thresholds.max_alerts_per_hour - store.sent_since(hour_ago)
    room -= sum(1 for e in events if e.severity == "critical")
    if room <= 0:
        return 0, 0
    # All the eligible rows are read, not just the first `room` of them: the
    # query is oldest-first, so trimming there could drop a critical failure in
    # favour of a digest-tier one. Sorted is stable, so within one tier the
    # oldest still goes first. The loop spends no more than `room` slots, and a
    # send that fails does not use one up.
    rows = store.retry_alerts(within_hours=RETRY_WITHIN_HOURS, cap=None)
    rows.sort(key=lambda row: SEVERITY_RANK.get(row["severity"], len(SEVERITY_RANK)))
    sent = 0
    failed = 0
    for row in rows:
        if sent >= room:
            break
        try:
            notifier.send_text(f"Late alert — {first_fired(row['time'])}\n{row['message']}")
        except NotifyError as exc:
            print(f"  retry failed  {row['rule']}: {exc}")
            failed += 1
            if failed >= MAX_RETRY_FAILURES:
                print(f"  retries stopped after {failed} failed send(s); the rest wait")
                break
            continue
        store.set_delivery(int(row["id"]), True, "ok")
        store.record_send()
        sent += 1
    return sent, failed


def _report_state_age(cfg: Config, store: Store) -> str | None:
    """Say how old the state this run starts from is, so a cache miss shows up.

    In GitHub Actions an empty state database means the cache restore missed
    or a first-ever run, and a stale one means the restore brought back an old
    copy. Either resets rule history and can drop the wallet scan position, so
    it is reported as a gap there, not only printed. The database itself is
    the evidence: no file check or extra workflow step is needed.
    """
    in_actions = os.environ.get("GITHUB_ACTIONS") == "true"
    last = store.last_written()
    if last is None:
        print("state       empty database (first run, or the state cache restore missed)")
        return "state (empty database)" if in_actions else None
    age = (parse_iso(utc_now()) - parse_iso(last)).total_seconds() / 3600
    print(f"state       restored database last written {age:.1f}h ago ({last})")
    limit = max(2.0, 2 * cfg.schedule.poll_minutes / 60)
    if in_actions and age > limit:
        return f"state ({age:.1f}h old)"
    return None


# A poll that did not run for longer than this many intervals left a gap in
# the record: the schedule dropped runs or the runner was down.
RUN_GAP_FACTOR = 2


def _check_run_gap(cfg: Config, store: Store) -> None:
    """Detect a gap since the previous poll, report it, and mark this run.

    Every poll stores `last_run`. A gap longer than `RUN_GAP_FACTOR` poll
    intervals means runs were missed, so the log says so and `run_gap` keeps the
    gap's start and length for the digest. The first run has no previous marker
    and stays quiet.
    """
    now = utc_now()
    previous = store.latest_snapshot("last_run", source=POLL_SOURCE)
    if previous is not None:
        gap = parse_iso(now) - parse_iso(previous["time"])
        interval = timedelta(minutes=cfg.schedule.poll_minutes)
        if gap > RUN_GAP_FACTOR * interval:
            hours = gap.total_seconds() / 3600
            print(
                f"gap         {hours:.1f}h since the last run at"
                f" {previous['time']} (expected every"
                f" {cfg.schedule.poll_minutes} min)"
            )
            # The marker's time is the gap's start and its value its length, so
            # the digest can name both ends without a second row.
            store.replace_snapshot(
                POLL_SOURCE, "run_gap", hours, "HOURS", previous["time"]
            )
    # Appended, not replaced: the dry-run report reads the run times inside an
    # unobserved stretch to tell "no poll ran" from "poll ran and every read
    # failed". Every reader of this marker asks for the latest row.
    store.record_snapshot(POLL_SOURCE, "last_run", 1, "STAMP", now)


def cmd_once(cfg: Config) -> int:
    with _open(cfg) as store:
        # The row exists before the first read, so a run that dies halfway is
        # still visible as a run that did not finish.
        run_id = store.start_run()
        state_problem = _report_state_age(cfg, store)
        _check_run_gap(cfg, store)
        _ensure_portfolio_basis(store)

        quotes = []
        missing: list[str] = []
        # Every read that came back unavailable this run, by name. The heartbeat
        # takes these: a run that could not read its own data reports failure
        # instead of pinging all well, and names what was missing.
        gaps: list[str] = [state_problem] if state_problem else []
        # Which sources answered this run, for the degraded-monitor rule. Only
        # sources this config actually asks for are counted.
        sources: dict[str, bool] = {}

        try:
            quotes, missing = fetch_prices(cfg)
            store.mark_success(PRICE_SOURCE)
            for quote in quotes:
                store.record_snapshot(
                    PRICE_SOURCE, quote.symbol, quote.price, "USD", quote.observed_at
                )
            print(f"prices      {len(quotes)} quoted from {PRICE_SOURCE}")
        except PriceFetchError as exc:
            store.mark_failure(PRICE_SOURCE, str(exc))
            print(f"prices      unavailable as of {utc_now()} ({exc})")
            gaps.append("prices")

        if missing:
            print(f"            no price returned for: {', '.join(sorted(missing))}")
            gaps.append("prices")
        sources["prices"] = bool(quotes)

        # -- gas ------------------------------------------------------------
        # The market-context line from the spec: what one transaction costs on the
        # chain the positions live on. Priced from this run's own gas-token quote,
        # so a missing quote leaves the cost unknown rather than assumed.
        gas = None
        try:
            gwei = fetch_gas_price(cfg)
            by_symbol = {q.symbol: q for q in quotes}
            token = by_symbol.get("BNB") or by_symbol.get("WBNB")
            gas = gas_read(
                cfg,
                gwei,
                utc_now(),
                token.price if token else None,
                token_symbol=token.symbol if token else "BNB",
                price_source=token.source if token else "defillama",
            )
            store.mark_success(GAS_SOURCE)
            store.record_snapshot(GAS_SOURCE, "gwei", gas.gwei, "GWEI", gas.observed_at)
            store.record_snapshot(GAS_SOURCE, "cost_usd", gas.cost_usd, "USD", gas.observed_at)
            print(
                f"gas         {gas.gwei:,.4f} gwei, one {gas.gas_units:,}-gas transaction"
                f" ≈ {_cost(gas.cost_usd)} ({gas.share * 100:,.3f}% of"
                f" {_money(gas.amount_usd)})"
            )
        except GasFetchError as exc:
            failures = store.mark_failure(GAS_SOURCE, str(exc))
            print(f"gas         unavailable as of {utc_now()} ({exc}) [{failures} in a row]")
            gaps.append("gas")
        sources["gas"] = gas is not None

        # -- wallet balances ------------------------------------------------
        wallet_source = f"wallet:{cfg.wallet.label}"
        wallet_total: float | None = None
        balances_seen: dict[str, float] | None = None
        previous_balances: dict[str, tuple[float, str]] = {}
        observed = utc_now()
        try:
            balances = fetch_balances(cfg)
            balances_seen = balances
            store.mark_success(wallet_source)
            by_symbol = {q.symbol: q for q in quotes}
            total = 0.0
            priced = 0
            for symbol, amount in sorted(balances.items()):
                prev = store.latest_snapshot(symbol, source=wallet_source)
                if prev is not None:
                    previous_balances[symbol] = (float(prev["value"]), prev["time"])
                store.record_snapshot(wallet_source, symbol, amount, "TOKEN", observed)
                quote = by_symbol.get(symbol)
                if quote:
                    total += amount * quote.price
                    priced += 1
            if quotes and priced:
                wallet_total = total
                print(f"balances    {len(balances)} assets, {_money(total)} priced")
            else:
                print("balances    read, but no prices this run so no total is shown")
        except BalanceFetchError as exc:
            failures = store.mark_failure(wallet_source, str(exc))
            print(f"balances    unavailable as of {utc_now()} ({exc}) [{failures} in a row]")
            gaps.append("balances")
        sources["balances"] = balances_seen is not None

        # -- lp positions ---------------------------------------------------
        positions, lp_complete, pool_stats = _read_lp(store, cfg, quotes)
        lp_venues = [
            v for v in cfg.venues if str(v.get("kind", "")).lower() == "lp"
        ]
        if lp_venues:
            sources["lp"] = lp_complete
            if positions:
                sources["pool stats"] = bool(pool_stats)

        # -- wallet history ------------------------------------------------
        # Approvals and position ownership, from the log range that has appeared
        # since the previous scan. The first scan seeds a block boundary instead
        # of replaying years of history as if it had just happened.
        (
            approvals,
            position_moves,
            position_approvals,
            token_transfers,
            wallet_scanned,
            wallet_reason,
            wallet_skipped,
            wallet_scanned_to,
        ) = _scan_wallet_events(store, cfg, _configured_position_ids(cfg))
        if cfg.wallet_events.enabled:
            sources["wallet logs"] = wallet_scanned
        if not wallet_scanned and cfg.wallet_events.enabled:
            gaps.append("wallet logs")
        elif wallet_skipped:
            # The digest still names the unread blocks through `scan_gap`. The
            # heartbeat waits: catch-up can take hours and is not itself a fault.
            since = store.latest_snapshot(
                "scan_gap_since", source=WALLET_EVENTS_SOURCE
            )
            backlog_hours = 0.0
            if since is not None and float(since["value"]) > 0:
                backlog_hours = (
                    parse_iso(utc_now()) - parse_iso(since["time"])
                ).total_seconds() / 3600
            if backlog_hours >= WALLET_BACKLOG_FAIL_HOURS:
                gaps.append(
                    f"wallet logs ({wallet_skipped} block(s) not scanned for "
                    f"{backlog_hours:.0f}h)"
                )
        if not lp_complete:
            gaps.append("lp")
        # Only when a position was read: with none to read, no pool figures were
        # owed and an empty dict is the real answer rather than a failure.
        if positions and not pool_stats:
            gaps.append("pool stats")

        # -- portfolio total ------------------------------------------------
        # Only a complete lp read is summed. A position that failed to read or
        # price is not a zero, and leaving it out would understate the total.
        portfolio: tuple[float, str] | None = None
        lp_total = sum(p.value_usd for p in positions) if lp_complete else None
        if wallet_total is not None and lp_total is not None:
            combined = wallet_total + lp_total
            store.record_snapshot("portfolio", "total_value_usd", combined, "USD", observed)
            portfolio = (combined, observed)
            if positions:
                print(
                    f"portfolio   {_money(wallet_total)} wallet + {_money(lp_total)} lp"
                    f" = {_money(combined)}"
                )
            else:
                print(f"portfolio   {_money(wallet_total)} wallet only"
                      f" (no lp venue configured) = {_money(combined)}")
        elif wallet_total is not None:
            print("portfolio   wallet only this run; lp value is unavailable, so no total")
        elif positions:
            print("portfolio   lp read, but no wallet total this run, so no total")

        # -- yields ---------------------------------------------------------
        # A daily series, so it is read four times a day at most; the rest of the
        # polls reuse what is stored. Silence here means no venue is configured.
        yield_reads = {}
        tbill = None
        if cfg.yield_venues:
            try:
                yield_reads, yield_issues = fetch_yields(store, cfg)
                store.mark_success(YIELD_SOURCE)
                for read in yield_reads.values():
                    kind = "held" if read.held else "benchmark"
                    print(
                        f"yields      {read.name:<18}{read.apy * 100:>6,.2f}%  "
                        f"tvl {compact_usd(read.tvl_usd):>10}  {read.observed_at}  ({kind})"
                    )
                for issue in yield_issues:
                    print(f"  unavailable {issue}")
                if yield_issues:
                    gaps.append("yields")
                sources["yields"] = not yield_issues
            except YieldFetchError as exc:
                failures = store.mark_failure(YIELD_SOURCE, str(exc))
                print(
                    f"yields      unavailable as of {utc_now()} ({exc})"
                    f" [{failures} in a row]"
                )
                gaps.append("yields")
                sources["yields"] = False

            rate, bill_stamp = fetch_tbill(store, cfg)
            if rate is None:
                print(f"t-bill      unavailable as of {utc_now()} ({bill_stamp})")
                gaps.append("t-bill")
            else:
                tbill = (rate, bill_stamp or "")
                store.mark_success(f"{TB_SOURCE}:DTB3")
                print(f"t-bill      {rate * 100:,.2f}%  ({bill_stamp})")
            sources["t-bill"] = rate is not None

        events, armed = evaluate(
            cfg, store, quotes, portfolio, positions, pool_stats, yield_reads, tbill, gas,
            approvals=approvals,
            position_moves=position_moves,
            position_approvals=position_approvals,
            wallet_scan=(wallet_scanned, wallet_reason),
            balances=balances_seen,
            previous_balances=previous_balances,
            transfers=token_transfers,
            sources=sources,
        )

        notifier = Notifier(cfg, store)
        retried, retries_failed = _retry_failed(notifier, store, cfg, events)
        results = notifier.deliver(events)
        # The boundary moves only after this poll's wallet events are stored
        # and delivered. A crash before here re-reads the range next poll, so
        # an approval cannot be lost between reading and alerting.
        _commit_wallet_scan(store, wallet_scanned_to)
        # Keep the database small enough for the Worker's 10 MB backup limit:
        # full rows for a week, then one row an hour, then one row a day,
        # nothing older.
        pruned = store.prune_snapshots()
        if pruned:
            print(f"state       rolled up or dropped {pruned} old snapshot row(s)")

        print(f"rules       {len(events)} event(s)")
        for event, delivery, note in results:
            suffix = f" ({note})" if note else ""
            print(f"  [{event.severity}] {event.rule}: {delivery}{suffix}")
        for state in armed:
            if not state.armed:
                print(f"  disarmed  {state.rule}: {state.reason}")

        if not events:
            print("alerts      none this run (silence is the expected case)")
        if retried:
            print(f"retries     {retried} earlier failed send(s) delivered")

        # A send that fails is the one failure the reads cannot show: a revoked
        # token or a bot the chat blocked still returns every price and balance,
        # so the run would ping green and the first news of it would be the
        # digest. Only sends that were tried count: "unsent" and "capped" are a
        # policy, not a refused delivery, so a machine with no Telegram stays
        # green.
        tried = [d for _, d, _ in results if d in ("ok", "failed")]
        attempts = len(tried) + retried + retries_failed
        send_failures = tried.count("failed") + retries_failed
        no_delivery = attempts > 0 and send_failures == attempts
        if no_delivery:
            print(
                f"alerts      ALL {attempts} telegram send(s) failed this run;"
                " check the token, the chat id and the proxy"
            )

        # Sent last, so a ping means a run got all the way through, and a /fail
        # ping means it got through without being able to read everything, or
        # without being able to send. It is reported, never raised: the heartbeat
        # service failing is not a reason for this run to look like it failed.
        gaps = list(dict.fromkeys(gaps))
        # Keep this run's outcome, so the acceptance report can name a recorded
        # cause for a gap: the poll ran and these sources failed.
        store.finish_run(run_id, gaps)
        problem = heartbeat.ping(failed=bool(gaps) or no_delivery)
        if problem:
            print(f"heartbeat   not sent ({problem})")
        elif no_delivery and gaps:
            print(
                f"heartbeat   sent /fail (incomplete: {', '.join(gaps)};"
                " every telegram send failed)"
            )
        elif no_delivery:
            print("heartbeat   sent /fail (every telegram send failed)")
        elif gaps and heartbeat.heartbeat_url():
            # "incomplete", not "unavailable": a backlog behind the per-poll
            # cap is a gap the scan has not closed yet, and the source was
            # read fine. Saying "unavailable" there is the same kind of
            # overclaim the /fail ping exists to prevent.
            print(f"heartbeat   sent /fail (incomplete: {', '.join(gaps)})")
        # Non-zero says the same thing to the scheduler and to anyone reading
        # its mail: this run finished, but no alert could leave it.
        return 1 if no_delivery else 0


def _read_lp(
    store: Store, cfg: Config, quotes: list
) -> tuple[list[Position], bool, dict[str, PoolStats]]:
    """Read the lp positions, store what was read, and say whether it is complete.

    The second value is False when a configured position was not read or valued,
    so callers must treat the lp value as unavailable and not sum what did
    succeed. A config with no lp venue is complete: its lp value is a real zero.
    The third is this run's pool figures, empty when the pools api failed, so a
    rule can tell fresh from old.
    """
    venues = [v for v in cfg.venues if str(v.get("kind", "")).lower() == "lp"]
    observed = utc_now()
    try:
        positions, issues = fetch_positions(cfg)
    except LPFetchError as exc:
        failures = store.mark_failure(LP_SOURCE, str(exc))
        print(f"lp          unavailable as of {observed} ({exc}) [{failures} in a row]")
        store.record_snapshot(LP_SOURCE, "positions_complete", 0, "BOOL", observed)
        return [], False, {}

    store.mark_success(LP_SOURCE)
    if not venues:
        # Wallet-only config: lp is a real zero here, and no marker is owed.
        print("lp          no lp venue in config.yaml")
        return [], True, {}
    if not positions:
        print("lp          read ok, but no lp position is held in the configured venues")
        # A read that found nothing is not a complete read: without this an
        # older total would keep reading as the current one.
        store.record_snapshot(LP_SOURCE, "positions_complete", 0, "BOOL", observed)
        return [], False, {}

    for pos in positions:
        positionstate.load_prior(store, pos)

    value_issues = apply_prices(positions, quotes)
    pool_stats = _read_pool_stats(store, cfg, positions)
    unread = len(venues) - len(positions)
    complete = unread == 0 and not value_issues
    # One bit is all `monitor status` needs: a partial read still marks the
    # source as ok, so without this an older total would look like the current one.
    store.record_snapshot(
        LP_SOURCE, "positions_complete", 1 if complete else 0, "BOOL", observed
    )

    print(f"lp          {len(positions)} of {len(venues)} position(s) read from {LP_SOURCE}")
    for pos in positions:
        source = positionstate.source(pos)
        # Tick, in-range and the near-edge zone are the state both this poll and
        # the websocket fast lane decide from, so both write them the same way.
        positionstate.record(store, cfg, pos, observed)
        store.record_snapshot(source, "amount0", pos.amount0, "TOKEN", observed)
        store.record_snapshot(source, "amount1", pos.amount1, "TOKEN", observed)
        if pos.value_usd is not None:
            store.record_snapshot(source, "value_usd", pos.value_usd, "USD", observed)
            store.record_snapshot(source, "fees_usd", pos.fees_usd, "USD", observed)
        print("  " + _position_line(pos))
        print(_LP_INDENT + _stats_text(pool_stats.get(pos.pool.lower()), observed))

    for issue in [*issues, *value_issues]:
        print(f"  unavailable {issue}")
    if not complete:
        print(
            f"lp value    unavailable: {unread} position(s) could not be read and"
            f" {len(value_issues)} could not be priced, so the lp total is not summed"
        )
    return positions, complete, pool_stats


def _configured_position_ids(cfg: Config) -> list[int]:
    """Every lp position id config names, whether or not this poll read it.

    The log watch can check ownership over the same block range even when the
    position read failed, so an unread position must not silently drop out of
    the ownership check.
    """
    return [
        int(venue["token_id"])
        for venue in cfg.venues
        if str(venue.get("kind", "")).lower() == "lp" and venue.get("token_id")
    ]


def _commit_wallet_scan(store: Store, scanned_to: int | None) -> None:
    """Advance the stored boundary after the events up to it were delivered."""
    if scanned_to is None:
        return
    store.replace_snapshot(
        WALLET_EVENTS_SOURCE, "scan_block", scanned_to, "BLOCK", utc_now()
    )


def _scan_wallet_events(
    store: Store, cfg: Config, position_ids: list[int]
) -> tuple[list, list, list, list, bool, str, int, int | None]:
    """Read the wallet's new approvals, position changes and token transfers.

    Returns (approvals, moves, position_approvals, transfers, scanned, reason,
    pending, scanned_to). `scanned` is False when the range was not read, so
    the rules report disarmed instead of silent. `pending` counts blocks the
    per-poll chunk cap left for the next poll. `scanned_to` is the last block
    this call read, when any; the caller stores it as the new boundary only
    after the events are delivered.
    """
    settings = cfg.wallet_events
    if not settings.enabled:
        print("wallet logs wallet_events is disabled in config.yaml")
        return [], [], [], [], False, "wallet_events is disabled in config.yaml", 0, None

    token_ids = position_ids
    try:
        head = latest_block(settings)
    except Exception as exc:  # noqa: BLE001 - any failure here is an unread range
        failures = store.mark_failure(WALLET_EVENTS_SOURCE, str(exc))
        print(f"wallet logs unavailable as of {utc_now()} ({exc}) [{failures} in a row]")
        return [], [], [], [], False, str(exc), 0, None

    # Stop short of the head so the range is valid on whichever node answers the
    # log query, not only on the one that reported the head.
    to_block = head - HEAD_MARGIN

    previous = store.latest_snapshot("scan_block", source=WALLET_EVENTS_SOURCE)
    if previous is None:
        # Seed the boundary: approvals older than now are not news to a monitor
        # that has only just started watching, and replaying them would be a
        # message about history rather than about a change.
        store.replace_snapshot(
            WALLET_EVENTS_SOURCE, "scan_block", to_block, "BLOCK", utc_now()
        )
        store.mark_success(WALLET_EVENTS_SOURCE)
        print(
            f"wallet logs watching from block {to_block}"
            f" ({len([t for t in cfg.tokens if t.contract])} token contract(s),"
            f" {len(token_ids)} position(s))"
        )
        return [], [], [], [], True, "", 0, None

    first = int(previous["value"]) + 1
    if first > to_block:
        store.mark_success(WALLET_EVENTS_SOURCE)
        print(f"wallet logs no new block since {previous['value']}")
        return [], [], [], [], True, "", 0, None

    # Catch up in chunks no larger than lookback_blocks, storing the boundary
    # after each one. A long gap is therefore read, not clamped away, and a chunk
    # that fails leaves the next poll starting at the first unread block instead
    # of replaying events it already reported. The per-poll cap bounds one run;
    # what is left over becomes the pending count the digest names.
    approvals: list = []
    moves: list = []
    position_approvals: list = []
    transfers: list = []
    cursor = first
    chunks = 0
    deadline = time.monotonic() + MAX_SCAN_SECONDS
    while cursor <= to_block and chunks < MAX_CHUNKS_PER_POLL:
        if time.monotonic() >= deadline:
            print(
                "wallet logs scan time budget reached; the rest is left for "
                "the next poll"
            )
            break
        stop = min(cursor + settings.lookback_blocks - 1, to_block)
        try:
            result = scan_wallet_events(
                cfg, token_ids, cursor, stop, deadline=deadline
            )
            new_approvals, new_moves, new_position_approvals = result[:3]
            new_transfers = result[3] if len(result) > 3 else []
        except WalletEventsError as exc:
            failures = store.mark_failure(WALLET_EVENTS_SOURCE, str(exc))
            print(
                f"wallet logs unavailable as of {utc_now()} ({exc})"
                f" [{failures} in a row]; next poll resumes at block {cursor}"
            )
            # Events from the chunks that were read are still returned: the
            # failure is about the range after them, not about what was read.
            # The caller advances the boundary to last_read after delivery.
            last_read = cursor - 1
            return approvals, moves, position_approvals, transfers, False, str(exc), 0, (
                last_read if last_read >= first else None
            )
        approvals.extend(new_approvals)
        moves.extend(new_moves)
        position_approvals.extend(new_position_approvals)
        transfers.extend(new_transfers)
        cursor = stop + 1
        chunks += 1

    last_read = cursor - 1
    pending = max(0, to_block - cursor + 1)
    if pending:
        print(
            f"wallet logs read to block {last_read}; {pending} block(s) remain"
            " for the next poll (per-poll chunk cap), so approvals and owner"
            " changes there are not known yet"
        )
    # The marker holds the backlog as it stands after this scan. The digest runs
    # in its own process, often hours later, and must name blocks that were still
    # unread then; reaching the end writes zero so the marker does not outlive
    # the backlog it described. It is one current value, not a history, so it is
    # replaced rather than inserted.
    store.replace_snapshot(
        WALLET_EVENTS_SOURCE, "scan_gap", pending, "BLOCK", utc_now()
    )
    if pending:
        since = store.latest_snapshot("scan_gap_since", source=WALLET_EVENTS_SOURCE)
        if since is None or float(since["value"]) <= 0:
            store.replace_snapshot(
                WALLET_EVENTS_SOURCE, "scan_gap_since", 1, "STAMP", utc_now()
            )
    else:
        store.replace_snapshot(
            WALLET_EVENTS_SOURCE, "scan_gap_since", 0, "STAMP", utc_now()
        )
    store.mark_success(WALLET_EVENTS_SOURCE)
    print(
        f"wallet logs blocks {first}-{last_read}: {len(approvals)} new approval(s),"
        f" {len(moves)} position owner change(s), {len(transfers)} token transfer(s)"
    )
    return approvals, moves, position_approvals, transfers, True, "", pending, last_read


def _source_parts(source: str) -> tuple[str, int] | None:
    """Split `lp:<pool>:<token_id>`, or None for a source this version does not write."""
    parts = source.split(":")
    if len(parts) == 3 and POOL_ADDRESS_RE.fullmatch(parts[1]):
        try:
            return parts[1], int(parts[2])
        except ValueError:
            pass
    return None


def _read_pool_stats(
    store: Store, cfg: Config, positions: list[Position]
) -> dict[str, PoolStats]:
    """Fetch each position's pool figures and store them under that position.

    Every pool must answer: a partial reply is reported unavailable for all of
    them rather than mixing fresh figures with figures from an older read.
    """
    try:
        stats, issues = fetch_pool_stats(cfg, positions)
    except PoolStatsError as exc:
        stats, issues = {}, [str(exc)]

    if issues:
        problem = "; ".join(issues)
        failures = store.mark_failure(POOL_SOURCE, problem)
        print(f"pool stats  unavailable as of {utc_now()} ({problem}) [{failures} in a row]")
        return {}

    store.mark_success(POOL_SOURCE)
    stamp = utc_now()
    for pool, figures in stats.items():      # once per pool, however many positions sit in it
        source = f"pools:{pool}"
        store.record_snapshot(source, "volume_usd_24h", figures.volume_usd_24h, "USD", stamp)
        store.record_snapshot(source, "tvl_usd", figures.tvl_usd, "USD", stamp)
        store.record_snapshot(source, "fee_apr", figures.fee_apr, "RATIO", stamp)
    return stats


def _stats_text(stats: PoolStats | None, as_of: str) -> str:
    """The pool figures for one position, or the time they could not be read."""
    if stats is None:
        return f"24h vol, tvl and fee apr unavailable as of {as_of}"
    return (
        f"24h vol {compact_usd(stats.volume_usd_24h)} · tvl {compact_usd(stats.tvl_usd)}"
        f" · fee apr {stats.fee_apr * 100:,.2f}%"
    )


def _position_line(pos: Position) -> str:
    where = "in range" if pos.in_range else "out of range"
    value = _money(pos.value_usd) if pos.value_usd is not None else "value unavailable"
    fees = f"fees {_money(pos.fees_usd)}" if pos.fees_usd is not None else "fees unavailable"
    held = f" · held by {pos.held_by[:6]}…{pos.held_by[-4:]}" if pos.held_by else ""
    return (
        f"#{short_id(pos.token_id):<9} {pos.pair:<11} {where:<13} {value:>12}  {fees:<17}"
        f" tick {pos.tick} · band {pos.tick_lower}…{pos.tick_upper}{held}"
    )


# -------------------------------------------------------------- status
def cmd_status(cfg: Config) -> int:
    with _open(cfg) as store:
        token_set = "set" if (cfg and _env("TELEGRAM_BOT_TOKEN")) else "NOT SET"
        chat_set = "set" if _env("TELEGRAM_CHAT_ID") else "NOT SET"
        wallet = cfg.wallet

        print(f"crypto monitor {__version__} — status")
        print(f"config        {cfg.path}")
        print(f"database      {cfg.db_path}  (snapshots: {store.snapshot_count()})")
        print(f"env           TELEGRAM_BOT_TOKEN {token_set} · TELEGRAM_CHAT_ID {chat_set}"
              f" · TELEGRAM_PROXY {_proxy_state()}")
        print(f"wallet        {wallet.label} {wallet.chain} "
              f"{wallet.address if wallet.configured else '(not configured)'}")

        print()
        print("sources")
        status_rows = store.fetch_status()
        if not status_rows:
            print("  (no fetch has run yet — run `monitor once`)")
        for row in status_rows:
            if row["consecutive_failures"]:
                state = f"FAIL {row['consecutive_failures']}x"
                detail = f"unavailable as of {row['updated_at']} ({row['last_error']})"
            else:
                state = "ok"
                detail = f"last success {row['last_success']}"
            print(f"  {row['source']:<22}{state:<8} {detail}")

        print()
        print(f"prices ({PRICE_SOURCE}, USD)")
        prices = _price_rows(store)
        if not prices:
            print(f"  unavailable as of {utc_now()} — no price has ever been stored")
        for row in prices:
            print(f"  {row['key']:<6} ${row['value']:>12,.4f}   {row['time']}")

        print()
        print("portfolio")
        lp_venues = [v for v in cfg.venues if str(v.get("kind", "")).lower() == "lp"]
        total = store.latest_snapshot("total_value_usd", source="portfolio")
        lp_run = store.latest_snapshot("positions_complete", source=LP_SOURCE)
        # Wallet-only config: lp is a real zero, so an old "incomplete" row says nothing.
        if lp_venues and lp_run is not None and not int(lp_run["value"]):
            print(
                f"  unavailable as of {lp_run['time']} — the last lp read was"
                " incomplete, so no total was stored for it"
            )
        elif total is None:
            print(f"  unavailable as of {utc_now()} — no priced balance snapshot yet")
        else:
            basis = "wallet + lp" if lp_venues else "wallet only, no lp venue configured"
            print(f"  ${float(total['value']):,.2f}   {total['time']} ({basis})")

        print()
        print(f"lp positions ({LP_SOURCE}, bsc)")
        # A share needs a total that covers every position; an incomplete lp read
        # leaves the total unavailable, so no share is printed either.
        share_of = None
        if total is not None and not (lp_venues and lp_run and not int(lp_run["value"])):
            share_of = float(total["value"])
        _print_positions(cfg, store, share_of)

        print()
        print("yields (DefiLlama, annualised)")
        _print_yields(cfg, store)

        print()
        _print_gas(cfg, store)

        print()
        print("rules")
        armed = _armed_report(cfg, store, bool(prices))
        for state in armed:
            print(f"  {state.rule:<22}{'armed' if state.armed else 'DISARMED'}"
                  + (f"  — {state.reason}" if state.reason else ""))

        print()
        hour_ago = iso(parse_iso(utc_now()) - timedelta(hours=1))
        print(f"messages last hour  {store.sent_since(hour_ago)} of "
              f"{cfg.thresholds.max_alerts_per_hour} sent")
        # A day is the window that matches the retry rules, and counting every
        # outcome shows a slow failure (many held, many failed) that a single
        # sent-per-hour figure hides.
        counts = store.delivery_counts(24)
        raised = sum(counts.values())
        if not raised:
            print("alerts last 24h    none")
        else:
            labels = (
                ("ok", "delivered"), ("failed", "failed"), ("quiet", "held"),
                ("capped", "capped"), ("unsent", "unsent"),
                ("superseded", "superseded"), ("pending", "pending"),
            )
            tally = " · ".join(f"{counts[key]} {name}" for key, name in labels if counts.get(key))
            print(f"alerts last 24h    {raised} raised · {tally}")
        pending = store.pending_alerts()
        if pending:
            print(f"held for digest     {len(pending)} (run `monitor digest` to send)")
        # No cap here: this line is a count of what exists, not of what the next
        # digest will carry, and a capped count would read as fewer failures.
        awaiting = store.retry_alerts(cap=None)
        if awaiting:
            print(
                f"awaiting retry      {len(awaiting)} failed send(s) within 24h"
                " (the next poll retries those under 6h, the digest the rest)"
            )
        lost = store.undelivered_alerts()
        if lost:
            oldest = parse_iso(lost[0]["time"])
            age = (parse_iso(utc_now()) - oldest).total_seconds() / 3600
            print(
                f"undelivered        {len(lost)} alert(s), oldest {age:.1f}h ago,"
                " never delivered"
            )
        when = last_digest(store)
        if when is None:
            print(f"{'last digest':<20}never sent (no record in this database)")
        else:
            stamp, age = when
            print(f"{'last digest':<20}{stamp} ({age:.1f}h ago)")
            if age > DIGEST_STALE_HOURS:
                print(
                    f"{'digest overdue':<20}nothing sent for {age:.0f}h;"
                    " the 08:00 job may not be running"
                )
        recent = store.recent_alerts(3)
        if not recent:
            print("last alert         none stored")
        for row in recent:
            print(f"  {row['time']}  {row['rule']}  [{row['severity']}]  {row['delivery'] or 'pending'}")

        print()
        print("fast lane (websocket swap feed)")
        if not cfg.lp_stream.enabled:
            print("  disabled in config.yaml")
        else:
            connected = store.latest_snapshot("connected_at", source=STREAM_SOURCE)
            last = store.latest_snapshot("last_swap", source=STREAM_SOURCE)
            if connected is None:
                print("  not started — `bin/stream start` follows swaps between polls")
            elif last is None:
                print(f"  connected {connected['time']}, no swap seen yet")
            else:
                age = (parse_iso(utc_now()) - parse_iso(last["time"])).total_seconds()
                print(
                    f"  connected {connected['time']} · last swap {age:,.0f}s ago"
                    f" (tick {int(last['value'])})"
                )

        print()
        print(f"schedule      every {cfg.schedule.poll_minutes} min · digest "
              f"{cfg.schedule.digest_at} {cfg.schedule.digest_timezone} "
              f"· quiet {cfg.schedule.quiet_hours or 'none'}")
        return 0


def _print_positions(cfg: Config, store: Store, total_usd: float | None = None) -> None:
    venues = [v for v in cfg.venues if str(v.get("kind", "")).lower() == "lp"]
    pairs = {
        int(v["token_id"]): v.get("pair", "lp")
        for v in venues
        if v.get("token_id")
    }
    rows = list(
        store.conn.execute(
            "SELECT s.source, s.key, s.value, s.time FROM snapshots s"
            " WHERE s.source LIKE 'lp:%'"
            "   AND s.key IN ('tick','in_range','value_usd','fees_usd')"
            "   AND s.time = (SELECT MAX(t.time) FROM snapshots t"
            "                 WHERE t.source=s.source AND t.key=s.key)"
            " ORDER BY s.source, s.key"
        )
    )
    pools_row = next(
        (r for r in store.fetch_status()
         if r["source"] == POOL_SOURCE and r["consecutive_failures"]),
        None,
    )
    pools_down = pools_row["updated_at"] if pools_row else None

    grouped: dict[str, dict[str, object]] = {}
    for row in rows:
        grouped.setdefault(row["source"], {})[row["key"]] = row

    printed = 0
    for source, keys in grouped.items():
        parts = _source_parts(source)
        if parts is None:            # a source this version does not write
            continue
        pool, token_id = parts
        printed += 1
        tick_row = keys.get("tick")
        range_row = keys.get("in_range")
        value_row = keys.get("value_usd")
        fee_row = keys.get("fees_usd")
        where = (
            "in range" if range_row and range_row["value"]
            else "out of range" if range_row else "range unknown"
        )
        value = f"${value_row['value']:,.2f}" if value_row else "unavailable"
        fees = f"fees ${fee_row['value']:,.2f}" if fee_row else "fees unavailable"
        tick = f"tick {int(tick_row['value'])}" if tick_row else "tick unknown"
        stamp = tick_row["time"] if tick_row else "never read"
        print(f"  #{token_id:<9} {pairs.get(token_id, 'lp'):<11} {where:<13}"
              f" {value:>12}  {fees:<22} {tick:<14} {stamp}")
        volume, tvl, apr = (
            store.latest_snapshot(key, source=f"pools:{pool}")
            for key in ("volume_usd_24h", "tvl_usd", "fee_apr")
        )
        figures = (
            PoolStats(
                tvl_usd=float(tvl["value"]),
                volume_usd_24h=float(volume["value"]),
                fee_apr=float(apr["value"]),
            )
            if volume and tvl and apr else None
        )
        # A failed pools api outranks whatever an older read left in the table.
        as_of = pools_down or (volume["time"] if volume else stamp)
        # Concentration, from the same total the portfolio line prints above.
        share = ""
        if total_usd and total_usd > 0 and value_row:
            share = f" · {float(value_row['value']) / total_usd * 100:,.1f}% of portfolio"
        print(_LP_INDENT + _stats_text(None if pools_down else figures, as_of) + share)

    if not printed:   # nothing stored, or nothing stored names a position this version writes
        if not venues:
            print("  no lp venue in config.yaml")
        else:
            print(f"  unavailable as of {utc_now()} — no lp position has been read yet")


def _armed_report(cfg: Config, store: Store, prices_ok: bool):
    from .rules import Armed

    report = [Armed(RULE_DEPEG, prices_ok, "" if prices_ok else "no price source this run")]

    total = store.latest_snapshot("total_value_usd", source="portfolio")
    if total is None:
        report.append(Armed(RULE_PORTFOLIO, False, "no portfolio value stored yet"))
    else:
        row, reason = portfolio_baseline(store, total["time"])
        report.append(Armed(RULE_PORTFOLIO, row is not None, "" if row is not None else reason))

    failures = store.failures(f"wallet:{cfg.wallet.label}")
    report.append(
        Armed(RULE_BALANCE, True,
              f"{failures} consecutive failure(s)" if failures else "")
    )

    lp_failures = store.failures(LP_SOURCE)
    seeded = [
        v for v in cfg.venues
        if v.get("kind") == "lp"
        and store.has_snapshot("in_range", f"lp:%:{v['token_id']}")
    ]
    if lp_failures:
        range_reason = f"lp fetch failed {lp_failures}x in a row"
    elif not cfg.venues:
        range_reason = "no lp venue in config.yaml"
    elif not seeded:
        range_reason = "no lp position read yet"
    else:
        range_reason = ""
    report.append(Armed(RULE_RANGE, not range_reason, range_reason))
    report.append(Armed(RULE_RANGE_NEAR, not range_reason, range_reason))

    report.append(apr_status(cfg, store))
    report.append(tvl_status(cfg, store))
    report.extend(wallet_events_status(cfg, store))
    report.append(pool_price_status(cfg, store))
    report.append(watchlist_status(cfg, store))
    report.append(gas_status(store))
    report.append(Armed(RULE_DEGRADED, True))
    _, rate_states = yield_events(
        cfg, store, stored_reads(cfg, store), stored_tbill(store)
    )
    report.extend(rate_states)
    return report


def _print_yields(cfg: Config, store: Store) -> None:
    """Each venue's rate with the history that gives it meaning, then the bill."""
    if not cfg.yield_venues:
        print("  no yield venue in config.yaml")
        return
    reads = stored_reads(cfg, store)
    if not reads:
        print(f"  unavailable as of {utc_now()} — no venue rate has been read yet")
        return

    at_now = utc_now()
    for venue in cfg.yield_venues:
        read = reads.get(venue.name)
        if read is None:
            print(f"  {venue.name:<14} unavailable as of {utc_now()}")
            continue
        month = daily_series(store, f"yields:{venue.name}", "apy", 30, at_now)
        week = daily_series(store, f"yields:{venue.name}", "apy", 7, at_now)
        average = (
            f"30d avg {sum(month.values()) / len(month) * 100:>5,.2f}%"
            if month else "30d avg unavailable"
        )
        trend = (
            f"7d {(read.apy - week[sorted(week)[0]]) * 100:>+5,.2f} pts"
            if week else "7d unavailable"
        )
        kind = "held" if venue.held else "benchmark"
        print(
            f"  {venue.name:<18}{read.apy * 100:>6,.2f}%  {average}  {trend}  "
            f"tvl {compact_usd(read.tvl_usd):>10}  {read.observed_at}  ({kind})"
        )

    tbill = stored_tbill(store)
    if tbill is None:
        print(f"  {'t-bill':<14} unavailable as of {utc_now()} — no bill value stored yet")
    else:
        print(f"  {'t-bill':<18}{tbill[0] * 100:>6,.2f}%  3-month bill, {tbill[1]}")


def _print_gas(cfg: Config, store: Store) -> None:
    """One transaction's cost on the chain the positions live on, or when it was last read."""
    chain, units, amount = gas_settings(cfg)
    gwei = store.latest_snapshot("gwei", source=GAS_SOURCE)
    cost = store.latest_snapshot("cost_usd", source=GAS_SOURCE)
    print(f"gas ({chain}, one {units:,}-gas transaction)")
    if gwei is None or cost is None:
        print(f"  unavailable as of {utc_now()} — no gas price has been stored yet")
        return
    share = float(cost["value"]) / amount if amount else 0.0
    print(
        f"  {float(gwei['value']):,.4f} gwei · {_cost(float(cost['value']))}"
        f" per transaction · {share * 100:,.3f}% of {_money(amount)} · {cost['time']}"
    )


def _env(name: str) -> str:
    import os

    return (os.environ.get(name) or "").strip()


def _proxy_state() -> str:
    """TELEGRAM_PROXY as far as it is safe to print: no user or password in it."""
    raw = _env("TELEGRAM_PROXY")
    if not raw:
        return "not set"
    try:
        parts = urlsplit(raw)
        if not parts.scheme or not parts.hostname:
            return "set, but unreadable"
        where = f"{parts.scheme}://{parts.hostname}"
        if parts.port:
            where += f":{parts.port}"
    except ValueError:
        return "set, but unreadable"
    return f"{where} (credentials set, not shown)" if (parts.username or parts.password) else where


# -------------------------------------------------------------- digest
DIGEST_STALE_HOURS = 26.0   # one digest a day, plus two hours of slack


def _digest_heartbeat(failed: bool = False) -> None:
    """Report this digest attempt to its own check, separate from the poll's."""
    problem = heartbeat.ping(env_var=heartbeat.DIGEST_ENV_VAR, failed=failed)
    if problem:
        print(f"heartbeat   not sent ({problem})")
    elif heartbeat.heartbeat_url(heartbeat.DIGEST_ENV_VAR):
        print(f"heartbeat   sent{' /fail' if failed else ''} (digest)")


def last_digest(store: Store) -> tuple[str, float] | None:
    """When a digest was last sent from here and how many hours ago, or None.

    Recorded only after Telegram accepts the message, so a digest that failed to
    send leaves the previous timestamp in place and the age keeps growing.
    """
    row = store.latest_snapshot("sent", source="digest")
    if row is None:
        return None
    age = (parse_iso(utc_now()) - parse_iso(row["time"])).total_seconds() / 3600
    return row["time"], age


# A scheduled digest sends at most once a day. The floor is below 24 hours so a
# slot GitHub drops costs the digest nothing: the next run an hour later sends it.
DIGEST_MIN_HOURS = 20.0


def digest_due(
    cfg: Config, store: Store, now: datetime | None = None
) -> tuple[bool, str]:
    """Whether a scheduled digest should send now, and why not when it should not.

    The cron is hourly and in UTC, but `digest_at` is a local wall-clock time in
    `digest_timezone`, which moves with daylight saving. Reading the clock here,
    in that zone, keeps 08:00 London at 08:00 all year. Any run after that time
    on a day with no digest yet sends it, so a run GitHub drops is caught by the
    next one instead of losing the day.

    `now` is the local wall clock, and the suite passes it so a test does not
    depend on when it runs.
    """
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        due_at = datetime.strptime(cfg.schedule.digest_at, "%H:%M").time()
    except ValueError:
        # A setting this run cannot read must not swallow the whole digest.
        return True, ""
    try:
        tz = ZoneInfo(cfg.schedule.digest_timezone)
    except (ZoneInfoNotFoundError, ValueError):
        tz = ZoneInfo("UTC")

    if now is None:
        local = datetime.now(tz)
    elif now.tzinfo is None:
        local = now.replace(tzinfo=tz)
    else:
        local = now.astimezone(tz)

    if local.time() < due_at:
        return False, f"before {cfg.schedule.digest_at} {cfg.schedule.digest_timezone}"
    last = last_digest(store)
    if last is not None and last[1] < DIGEST_MIN_HOURS:
        return False, f"already sent {last[1]:.1f}h ago"
    return True, ""


def _weekly_day(cfg: Config) -> bool:
    """Whether today is the digest's weekly day, in the schedule's own timezone."""
    from datetime import datetime
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        tz = ZoneInfo(cfg.schedule.digest_timezone)
    except (ZoneInfoNotFoundError, ValueError):
        tz = ZoneInfo("UTC")
    return datetime.now(tz).isoweekday() == cfg.digest.weekly_day


def cmd_digest(
    cfg: Config, force_governance: bool = False, if_due: bool = False
) -> int:
    """Send the daily summary: stored numbers, held alerts, and the weekly sections.

    The summary comes from the model when one is reachable and from the template
    when it is not, so a missing key or a dead endpoint costs the prose, not the
    digest. Held alerts are marked delivered only after the message is accepted,
    and proposals only marked seen once they have actually been sent.

    `if_due` is for a schedule that runs more often than the digest: the run
    returns before doing anything when the local clock is before `digest_at` or
    a digest already left in the last day.
    """
    with _open(cfg) as store:
        state_problem = _report_state_age(cfg, store)
        if if_due:
            due, why = digest_due(cfg, store)
            if not due:
                print(f"digest          not due: {why}")
                return 0

        # An empty state in a scheduled job means the cache restore missed or
        # lost its history; there is nothing safe to summarise, and the digest
        # heartbeat must go red rather than stay silent. A merely old state is
        # still summarised: the stalled note in the digest names its age.
        if state_problem and store.last_written() is None:
            _digest_heartbeat(failed=True)
            return _fail(
                f"state is empty ({state_problem}); no digest sent, check the"
                " state cache"
            )

        # A send that failed is tried again here while it is still news, so the
        # digest is the retry path as well as the daily summary.
        retries = store.retry_alerts()
        pending = retries + store.pending_alerts()
        facts = collect_facts(cfg, store)
        gaps = gaps_from_status(store)
        text, how, note = build_summary(cfg, facts, pending, gaps)

        weekly_on = _weekly_day(cfg) or force_governance
        weekly = weekly_review(cfg, store) if weekly_on else ""
        proposals, issues = ([], [])
        if weekly_on and cfg.governance_spaces:
            proposals, issues = new_proposals(cfg, store)
        governance = governance_section(proposals, issues, 7) if weekly_on else ""

        if not pending and not facts and not governance:
            print("digest          nothing stored to summarise yet")
            return 0

        notifier = Notifier(cfg, store)
        if not notifier.configured:
            _digest_heartbeat(failed=True)
            return _fail(
                "TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are not set in monitor/.env"
            )

        retried_ids = {int(row["id"]) for row in retries}
        body = compose(
            pending, text, governance=governance, weekly=weekly, retried=retried_ids
        )
        try:
            notifier.send_text(body)
        except NotifyError as exc:
            _digest_heartbeat(failed=True)
            return _fail(str(exc))

        # One message for all the held alerts it carries, so it spends one slot.
        store.record_send()
        store.record_digest(body)
        store.record_snapshot("digest", "sent", 1, "COUNT", utc_now())
        # A retry is the same alert arriving late, so it must not restart the
        # rule's cooldown. Only the rows held for quiet hours or the cap are
        # alerts the rule has heard nothing back on yet.
        for row in pending:
            store.set_delivery(int(row["id"]), True, "ok")
            if int(row["id"]) not in retried_ids:
                store.mark_rule_fired(row["rule"])
        if proposals:
            mark_seen(store, proposals)

        _digest_heartbeat()
        why = f"{how}" + (f", {note}" if note else "")
        print(
            f"digest          sent at {utc_now()}: {len(pending)} held alert(s),"
            f" {len(proposals)} new proposal(s), {len(body)} chars ({why})"
        )
        return 0


# -------------------------------------------------------------- report
def cmd_report(cfg: Config, days: int, end: str | None) -> int:
    """Score the seven-day dry-run criteria (spec 5.10) from the state database.

    Exit 0 when every criterion passes, 1 when one misses. It only reads the
    database: no fetch is made, no message is sent.
    """
    if days < 1:
        return _fail("report --days must be at least 1")
    try:
        end_at = parse_end(end)
    except ValueError as exc:
        return _fail(f"report --end: {exc}")
    if not cfg.db_path.exists():
        return _fail(f"report: state database not found: {cfg.db_path}")
    with _open(cfg) as store:
        report = build_report(cfg, store, days=days, end=end_at)
    print(report.text)
    return 0 if report.passed else 1


# --------------------------------------------------------------- watch
GITHUB_API = "https://api.github.com"
ALERT_WORKFLOW = "monitor-alerts.yml"


def _dispatch_poll() -> str:
    """Ask GitHub to run monitor-alerts.yml now. Returns "" or a short reason.

    The token is the workflow's own GITHUB_TOKEN (the job grants actions: write),
    is never printed, and the response body is not echoed. The poll stays the
    only process that alerts, so the shared state database and its cooldowns
    stay the single source of truth.
    """
    token = (os.environ.get("GITHUB_TOKEN") or "").strip()
    repo = (os.environ.get("GITHUB_REPOSITORY") or "").strip()
    ref = (os.environ.get("GITHUB_REF_NAME") or "main").strip() or "main"
    if not token or "/" not in repo:
        return "GITHUB_TOKEN or GITHUB_REPOSITORY is not set"
    url = f"{GITHUB_API}/repos/{repo}/actions/workflows/{ALERT_WORKFLOW}/dispatches"
    try:
        resp = requests.post(
            url,
            json={"ref": ref},
            timeout=15,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "crypto-monitor (read-only)",
            },
        )
    except Exception as exc:  # noqa: BLE001 - keep the token out of the message
        return f"dispatch request failed: {type(exc).__name__}"
    if resp.status_code != 204:
        return f"GitHub answered HTTP {resp.status_code}"
    return ""


def cmd_watch(
    cfg: Config, seconds: float | None = None, trigger: bool = False
) -> int:
    """Follow the pools' Swap events and alert on them as they happen.

    This is the fast lane beside the poll, not a replacement for it: the poll
    is still what reads amounts, fees, prices and pool health. Anything this
    lane misses while its socket is down is caught by the next poll, and by the
    poll's own range rules if the position is still misbehaving.

    With `trigger=True` the lane sends no alert of its own: it wakes the poll by
    dispatching monitor-alerts.yml when a swap moves a position near or across
    a band edge, so alerts, cooldowns and state stay in one place.
    """
    if trigger:
        try:
            return trigger_watch(cfg, _dispatch_poll, seconds=seconds)
        except StreamError as exc:
            return _fail(str(exc))
        except KeyboardInterrupt:
            print("stream      stopped")
            return 0
    with _open(cfg) as store:
        try:
            return watch(cfg, store, seconds=seconds)
        except StreamError as exc:
            return _fail(str(exc))
        except KeyboardInterrupt:
            print("stream      stopped")
            return 0


# ------------------------------------------------------------- backfill
def cmd_backfill(cfg: Config, days: int) -> int:
    """Load rate history so the averages and trends work on the first run."""
    written, bills, issues = backfill_yields(cfg, days)
    print(
        f"backfill        {written} venue row(s) and {bills} t-bill row(s)"
        f" for the last {days} days"
    )
    for issue in issues:
        print(f"  unavailable {issue}")
    if issues and not written:
        return 1
    return 0


# ---------------------------------------------------------- test-alert
def cmd_test_alert(cfg: Config) -> int:
    with _open(cfg) as store:
        notifier = Notifier(cfg, store)
        if not notifier.configured:
            return _fail(
                "TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must both be set in monitor/.env"
            )
        text = (
            "[TEST] Monitor delivery check\n"
            f"Sent {utc_now()} by `monitor test-alert`; no rule fired and no data was read.\n"
            "If you can read this in your private chat, critical alerts will arrive here."
        )
        try:
            notifier.send_text(text)
        except NotifyError as exc:
            return _fail(str(exc))
        print(f"test alert      delivered to chat {notifier.chat_id} at {utc_now()}")
        return 0


# ----------------------------------------------------------- check-keys
# Lines that say whether an alert can leave this machine, as opposed to whether
# the program is safe to run. The summary names which kind failed.
DELIVERY_CHECKS = {"proxy", "telegram", "chat"}


def cmd_check_keys(cfg: Config) -> int:
    failures: list[str] = []

    def line(name: str, ok: bool | None, detail: str) -> None:
        mark = "ok  " if ok else ("FAIL" if ok is False else "warn")
        print(f"  {mark}  {name:<16}{detail}")
        if ok is False:
            failures.append(name)

    print(f"check-keys — {cfg.path}")

    token, chat = _env("TELEGRAM_BOT_TOKEN"), _env("TELEGRAM_CHAT_ID")
    line("env", bool(token and chat),
         f"TELEGRAM_BOT_TOKEN {'set' if token else 'MISSING'} · "
         f"TELEGRAM_CHAT_ID {'set' if chat else 'MISSING'}")
    # Set does not prove the route works: the telegram line is the one that
    # tries it. An unusable value is a FAIL, because it stops every send.
    state = _proxy_state()
    problem = proxy_problem(_env("TELEGRAM_PROXY"))
    line(
        "proxy",
        False if problem else None,
        f"TELEGRAM_PROXY {state}" + (f" — {problem}" if problem else ""),
    )

    # The exchange key is verified from the exchange's own answer, never from
    # the account's canTrade/canWithdraw flags: those describe the account, not
    # the key. Any failure is fail-closed; no balance read happens here.
    if not cfg.exchange.enabled:
        line("exchange", None, "disabled in config.yaml — no exchange key is read")
    else:
        try:
            report = adapter_for(cfg).scopes()
            details = {
                "reading": "the key does not report the read_only scope",
                "trade": "the key can trade",
                "withdraw": "the key can withdraw",
            }
            for problem in report.problems():
                line(
                    f"exchange {problem}",
                    False,
                    details.get(problem, "unrecognised scope, treated as unsafe"),
                )
            if report.ok:
                allow = "ip allowlist" if report.ip_restricted else "no ip allowlist"
                mode = (
                    f"; account mode {report.account_mode}"
                    if report.account_mode
                    else ""
                )
                line(
                    "exchange",
                    True,
                    f"{report.exchange} key is read-only ({report.perm_text};"
                    f" {allow}{mode})",
                )
        except ExchangeError as exc:
            line("exchange", False, str(exc))

    model_key = _env("OPENAI_API_KEY")
    line(
        "digest key",
        None,
        f"OPENAI_API_KEY {'set' if model_key else 'not set — the templated digest is used'}",
    )

    source = cfg.path.read_text(encoding="utf-8")
    leaked = _secret_patterns(source)
    line("config", not leaked,
         "no credentials in config.yaml" if not leaked else f"credential-like keys: {leaked}")

    ignore = MONITOR_DIR / ".gitignore"
    ignored = ignore.exists() and ".env" in ignore.read_text(encoding="utf-8").split()
    line("gitignore", ignored, ".env is excluded" if ignored else "monitor/.gitignore must list .env")

    installed = [lib for lib in SIGNING_LIBS if importlib.util.find_spec(lib)]
    line("dependencies", not installed,
         "no wallet-signing library" if not installed else f"installed: {installed}")

    hits = _scan_sources()
    line("source scan", not hits, "no route names for trading or moving funds" if not hits else f"found: {hits}")

    notifier = Notifier(cfg, Store(cfg.db_path))
    # Named on success too, as the route that ran, not a proof: a dead proxy
    # raises instead of answering. "no TELEGRAM_PROXY" rather than "direct",
    # because requests would still use HTTPS_PROXY, which this command does not
    # read.
    route = (
        f"through TELEGRAM_PROXY {state}"
        if notifier.proxy
        else "with no TELEGRAM_PROXY set"
    )
    if problem:
        line("telegram", None, "not attempted: the proxy line above is a FAIL")
    elif token and chat:
        try:
            me = notifier.get_me()
            line("telegram", True, f"@{me['result'].get('username')} reachable {route}")
        except NotifyError as exc:
            line("telegram", False, f"not reachable {route} — {exc}")
        else:
            # getMe proves the token, but it never reads TELEGRAM_CHAT_ID. Only
            # getChat does, so a wrong or revoked chat id fails here instead of
            # at the first real alert.
            try:
                found = notifier.get_chat()["result"]
                name = found.get("title") or found.get("username") or found.get("first_name")
                line("chat", True, f"{name or 'TELEGRAM_CHAT_ID'} {chat} reachable {route}")
            except NotifyError as exc:
                line("chat", False, f"TELEGRAM_CHAT_ID {chat} not reachable — {exc}")
    elif token:
        line("telegram", None, "TELEGRAM_CHAT_ID not set, delivery unverified")
    else:
        line("telegram", None, "token not set, delivery unverified")

    if failures:
        # Two kinds of failure, and the reader needs to know which one: a key or
        # a scan says the program is not safe to run, a telegram line says no
        # alert can leave it. One summary would blur the second into the first.
        readonly = [n for n in failures if n not in DELIVERY_CHECKS]
        delivery = [n for n in failures if n in DELIVERY_CHECKS]
        parts = []
        if readonly:
            parts.append(f"read-only: {', '.join(readonly)}")
        if delivery:
            parts.append(f"telegram delivery: {', '.join(delivery)}")
        print(f"\ncheck FAILED — {'; '.join(parts)}")
        return 1
    if token and chat and not problem:
        print("\nread-only confirmed and telegram delivery reached")
    else:
        print("\nread-only confirmed")
    return 0


def _secret_patterns(text: str) -> list[str]:
    found: list[str] = []
    for line in text.splitlines():
        # A comment is not a key. The note that says where the two identifying
        # values live must not read as one.
        if line.lstrip().startswith("#"):
            continue
        key = line.split(":", 1)[0].strip() if ":" in line else ""
        if key and SECRET_KEY_RE.search(key):
            found.append(key)
    return found


def _scan_sources() -> list[str]:
    root = Path(__file__).resolve().parents[1]
    hits: list[str] = []
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8", errors="replace")
        for name in FORBIDDEN:
            if "/" + name in text or f"'{name}?" in text:
                hits.append(f"{path.name}:{name}")
    return hits


# ---------------------------------------------------------------- main
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="monitor", description="Read-only crypto monitor.")
    parser.add_argument("--config", help="path to config.yaml (default: monitor/config.yaml)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("once", help="fetch, evaluate, alert if needed, store a snapshot")
    sub.add_parser("status", help="last success per source, current values, rules armed")
    digest_parser = sub.add_parser(
        "digest", help="send the daily summary, held alerts and the weekly sections"
    )
    digest_parser.add_argument(
        "--governance",
        action="store_true",
        help="include the weekly review and governance even when today is not the weekly day",
    )
    digest_parser.add_argument(
        "--if-due",
        action="store_true",
        help="send only after digest_at in its timezone, and at most once a day",
    )
    backfill_parser = sub.add_parser(
        "backfill", help="load rate history so averages and trends work now"
    )
    backfill_parser.add_argument(
        "--days", type=int, default=90, help="days of history to load (default 90)"
    )
    report_parser = sub.add_parser(
        "report", help="score the 7-day dry-run criteria from the state database"
    )
    report_parser.add_argument(
        "--days", type=int, default=7, help="window length in days (default 7)"
    )
    report_parser.add_argument(
        "--end",
        default=None,
        help="window end as a date or ISO UTC time (default now)",
    )
    watch_parser = sub.add_parser(
        "watch", help="follow each pool's swap events and alert within seconds"
    )
    watch_parser.add_argument(
        "--for",
        dest="seconds",
        type=float,
        default=None,
        help="stop after this many seconds instead of running until killed",
    )
    watch_parser.add_argument(
        "--trigger",
        action="store_true",
        help="never alert here: dispatch the poll when a swap nears or crosses a band edge",
    )
    sub.add_parser("test-alert", help="send one fake critical alert to the chat")
    sub.add_parser("check-keys", help="confirm the program is read-only")
    args = parser.parse_args(argv)

    # A run the crontab's timeout kills would otherwise die before its own ping,
    # leaving the check to notice only after its period and grace had passed.
    # Only the two scheduled commands: killing `status` or `test-alert` by hand
    # is not the poll failing, and must not turn the check red. Installed here
    # rather than at import, so importing the package never rewires signals.
    if args.command == "once":
        heartbeat.fail_on_terminate()
    elif args.command == "digest":
        heartbeat.fail_on_terminate(heartbeat.DIGEST_ENV_VAR)

    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        return _fail(str(exc))

    if not cfg.wallet.configured:
        print(
            f"warning: wallet '{cfg.wallet.label}' has no bsc address; set"
            " MONITOR_WALLET_ADDRESS (or wallets[0].address in config.yaml)."
            " Balance-dependent checks will report unavailable.",
            file=sys.stderr,
        )

    if args.command == "once":
        return cmd_once(cfg)
    if args.command == "status":
        return cmd_status(cfg)
    if args.command == "digest":
        return cmd_digest(
            cfg, force_governance=args.governance, if_due=args.if_due
        )
    if args.command == "report":
        return cmd_report(cfg, args.days, args.end)
    if args.command == "watch":
        return cmd_watch(cfg, seconds=args.seconds, trigger=args.trigger)
    if args.command == "backfill":
        return cmd_backfill(cfg, args.days)
    if args.command == "test-alert":
        return cmd_test_alert(cfg)
    if args.command == "check-keys":
        return cmd_check_keys(cfg)
    return _fail(f"unknown command {args.command}")
