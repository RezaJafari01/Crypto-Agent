"""Follow each pool's Swap events over a websocket, between polls.

The poll reads a tick every `schedule.poll_minutes`. The pool publishes a tick
on every swap, and a single 15-minute interval has already moved this price
10.96% and 14.35% in one hop — wider than the whole 5% warning window — so a
price alert that waits for the next poll can arrive after the position is
already outside its band.

This module keeps one websocket open to a node that serves eth_subscribe, asks
it for the Swap logs of the pools the positions sit in, and runs the same two
range rules on the tick each log carries. It does not replace the poll: the
poll still reads amounts, fees, prices, pool health and wallet history, and it
is what reconciles anything this lane missed while it was disconnected.

Read-only throughout. eth_subscribe asks a node for logs; nothing here signs,
approves or sends a transaction, and no key is read.

What the event carries: PancakeSwap v3's Swap is
`Swap(address indexed sender, address indexed recipient, int256 amount0,
int256 amount1, uint160 sqrtPriceX96, uint128 liquidity, int24 tick,
uint128 protocolFeesToken0, uint128 protocolFeesToken1)` — three topics and
seven data words, with the tick as the fifth word. Checked against the live
pools on 2026-12-06: the topic id below is what they emit, and the decoded tick
matched slot0's tick on every pool.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import replace
from urllib.parse import urlsplit

import websocket
from websocket import WebSocketTimeoutException

from ..config import DEFAULT_STREAM_URLS, Config
from ..notify import Notifier
from ..positionstate import load_prior, record, zone
from ..rules import Event, range_events_for
from ..store import Store, utc_now
from .lp import LPFetchError, Position, band_zone, fetch_positions
from .wallet_stream import (
    WalletTrigger,
    classify as classify_wallet,
    filters as wallet_filters,
    header_number,
)

SOURCE = "lp_stream"
# Swap(address,address,int256,int256,uint160,uint128,int24,uint128,uint128)
SWAP_TOPIC = "0x19b47279256b2a23a1665c810c8d55a1758940ee09377d4f8d26497a3577dc83"
# The tick is the fifth of the seven data words: amount0, amount1,
# sqrtPriceX96, liquidity, tick, then the two protocol-fee fields v3 adds.
TICK_WORD = 4
USER_AGENT = "crypto-monitor/0.2 (read-only)"
# A node that accepts a subscription but never speaks is worse than one that
# refuses: the watch would sit there looking healthy. No frame for this long
# means the socket is treated as dead and re-opened.
SUBSCRIBE_SECONDS = 20.0
# The free public endpoints rate-limit us (dRPC says so in as many words), and
# hammering a limit is how a node bans the socket for good. Five minutes is
# still far inside the poll's cadence, so a lane that is waiting here costs
# latency, never coverage.
MAX_BACKOFF = 300.0
# The trigger lane wakes the poll at most this often. One wake-up is a whole
# poll run, and a price bouncing on an edge must not queue a run per swap.
TRIGGER_MIN_SECONDS = 300.0
# How often a quiet socket is checked for a pending wake-up. The idle rule
# still treats the socket as dead only after idle_seconds of real silence.
TRIGGER_TICK_SECONDS = 30.0

URL_RE = re.compile(r"(?:wss?|https?)://[^\s'\"<>]+")


def safe_url(url: str) -> str:
    """Scheme and host only: keyed paths and queries never reach a log."""
    try:
        parts = urlsplit(str(url))
    except ValueError:
        return "?"
    if not parts.scheme or not parts.hostname:
        return "?"
    return f"{parts.scheme}://{parts.hostname}"


def scrub(text: str) -> str:
    """Replace any URL in a message with its host, so a keyed path cannot leak."""
    return URL_RE.sub(lambda m: safe_url(m.group(0)), str(text))


class StreamError(Exception):
    """A stream that cannot run as configured. Callers report it, never guess."""


class StreamSilent(StreamError):
    """The stream stayed silent for so long that it is not working at all."""


def swap_tick(log: dict) -> int | None:
    """The tick a Swap log reports, or None for anything else the pool emits.

    None is the normal answer for a pool's other events (Mint, Burn, Collect,
    a flash loan), and for a malformed log. Whether the pool is one we hold is
    `apply_swap`'s question, not this one: decoding and addressing are two
    decisions and this function makes only the first.
    """
    if not isinstance(log, dict):
        return None
    topics = log.get("topics") or []
    if not topics or str(topics[0]).lower() != SWAP_TOPIC:
        return None
    data = str(log.get("data") or "")
    if not data.startswith("0x"):
        return None
    start = 2 + TICK_WORD * 64
    word = data[start:start + 64]
    if len(word) != 64:
        return None
    try:
        raw = int(word, 16) & 0xFFFFFF
    except ValueError:
        return None
    # int24, sign-extended into the word by the contract.
    return raw - (1 << 24) if raw >= (1 << 23) else raw


def by_pool(positions: list[Position]) -> dict[str, list[Position]]:
    """Group positions by pool: a band is per position, a price is per pool."""
    grouped: dict[str, list[Position]] = {}
    for pos in positions:
        grouped.setdefault(pos.pool.lower(), []).append(pos)
    return grouped


def apply_swap(
    cfg: Config,
    store: Store,
    positions: list[Position],
    log: dict,
    observed_at: str | None = None,
) -> tuple[list[Event], int | None]:
    """Turn one Swap log into alerts, and store the state they imply.

    No network and no delivery: the socket loop calls this and hands whatever
    comes back to the notifier, which is what lets the whole decision be tested
    without a node.
    """
    pool = str(log.get("address") or "").lower()
    pool_positions = by_pool(positions)
    if pool not in pool_positions:
        return [], None
    tick = swap_tick(log)
    if tick is None:
        return [], None

    when = observed_at or utc_now()
    events: list[Event] = []
    for pos in pool_positions[pool]:
        fresh = replace(pos, tick=tick, observed_at=when)
        found = range_events_for(cfg, store, fresh)
        events.extend(found)
        here = zone(cfg, fresh)
        # Store only a change. A row per swap would bury the poll's own history
        # for nothing, and the poll's next read compares against these rows: a
        # crossing recorded here is not announced a second time there.
        if found or fresh.was_in_range != fresh.in_range or fresh.prior_edge_zone != here:
            record(store, cfg, fresh, when)
            pos.was_in_range = fresh.in_range
            pos.prior_edge_zone = here
    return events, tick


def _subscribe_all(ws, subscriptions: list[list]) -> None:
    """Ask for each subscription, and refuse to run on a refused one.

    eth_subscribe is the only thing this module ever sends, and it is a read: it
    asks a node to push logs. Nothing here signs, approves or sends a
    transaction, and no key is read. Each request carries its own id; replies
    can come back in any order, and a log pushed before a reply is ignored.
    """
    pending = set(range(1, len(subscriptions) + 1))
    for sub_id, params in zip(sorted(pending), subscriptions):
        ws.send(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": sub_id,
                    "method": "eth_subscribe",
                    "params": params,
                }
            )
        )
    deadline = time.monotonic() + SUBSCRIBE_SECONDS
    while pending and time.monotonic() < deadline:
        ws.settimeout(5.0)
        try:
            message = json.loads(ws.recv())
        except WebSocketTimeoutException:
            continue
        except ValueError:
            raise StreamError("the node answered eth_subscribe with something that is not JSON") from None
        if not isinstance(message, dict) or message.get("id") not in pending:
            continue                      # a log can arrive before the reply
        pending.discard(message["id"])
        if message.get("error"):
            detail = message["error"]
            if isinstance(detail, dict):
                detail = detail.get("message") or detail
            raise StreamError(f"the node refused eth_subscribe: {detail}")
        if not message.get("result"):
            raise StreamError("eth_subscribe returned no subscription id")
    if pending:
        raise StreamError(f"no answer to eth_subscribe within {SUBSCRIBE_SECONDS:.0f}s")


def _subscribe(ws, pools: list[str]) -> None:
    """Ask for the pools' Swap logs, and refuse to run on a refused subscription."""
    _subscribe_all(ws, [["logs", {"address": pools, "topics": [SWAP_TOPIC]}]])


def _positions(cfg: Config, store: Store, out) -> list[Position]:
    """Read the bands once, and load each position's stored state with them."""
    try:
        positions, issues = fetch_positions(cfg)
    except LPFetchError as exc:
        raise StreamError(f"cannot read the positions: {exc}") from exc
    for issue in issues:
        out(f"stream  unavailable {issue}")
    for pos in positions:
        load_prior(store, pos)
    return positions


def _sleep(seconds: float, deadline: float | None) -> None:
    if deadline is not None:
        seconds = max(0.0, min(seconds, deadline - time.monotonic()))
    time.sleep(seconds)


def _consume(
    ws,
    cfg: Config,
    store: Store,
    notifier: Notifier,
    positions: list[Position],
    out,
    deadline: float | None,
    idle_seconds: float,
    refresh_at: float,
    clock=time.monotonic,
) -> bool:
    """Read frames until the socket fails, the deadline passes, or the bands are due.

    Returns True when the positions should be re-read (a band edited in the
    PancakeSwap app is not in any log), False when the deadline ended the run.

    `clock` is injectable so the two quiet-socket outcomes can be tested without
    waiting minutes for one of them.
    """
    last_frame = clock()
    while True:
        if clock() >= refresh_at:
            return True
        if deadline is not None:
            remaining = deadline - clock()
            if remaining <= 0:
                return False
            ws.settimeout(min(idle_seconds, remaining))
        else:
            ws.settimeout(idle_seconds)

        try:
            raw = ws.recv()
        except WebSocketTimeoutException:
            # One rule for both callers: every pool is subscribed at once and
            # one of them trades a few times a minute, so a socket quiet for the
            # whole idle window is dead — publicnode accepts a subscription and
            # then pushes nothing, which otherwise looks exactly like a calm
            # market. A `--for` window shorter than that window is the window
            # ending, not a dead socket; testing for the deadline first instead
            # cut a long window short at the idle timeout and called it success.
            silent = clock() - last_frame
            if silent >= idle_seconds:
                raise StreamError(
                    f"no frame in {silent:.0f}s; treating the socket as dead"
                ) from None
            if deadline is not None and clock() >= deadline:
                return False
            continue
        last_frame = clock()
        if not raw:
            raise StreamError("the node closed the subscription")

        try:
            message = json.loads(raw)
        except ValueError:
            raise StreamError("the node sent something that is not JSON") from None
        params = message.get("params") if isinstance(message, dict) else None
        if not isinstance(params, dict) or "result" not in params:
            continue                      # a reply, a notice, a ping echo

        events, tick = apply_swap(cfg, store, positions, params["result"])
        # One row, replaced in place: cheap enough to write on every swap, and
        # `monitor status` then shows how long ago the last swap really was
        # instead of rounding it to a minute.
        if tick is not None:
            store.replace_snapshot(SOURCE, "last_swap", tick, "TICK", utc_now())
        for event, delivery, note in notifier.deliver(events):
            suffix = f" ({note})" if note else ""
            out(f"  [{event.severity}] {event.rule}: {delivery}{suffix}")


def _fresh_positions(cfg: Config, out) -> list[Position]:
    """Bands from chain for the trigger lane: no stored state is read or written."""
    try:
        positions, issues = fetch_positions(cfg)
    except LPFetchError as exc:
        raise StreamError(f"cannot read the positions: {exc}") from exc
    for issue in issues:
        out(f"stream  unavailable {issue}")
    return positions


class EdgeTrigger:
    """Decides when a swap event is worth waking the poll for.

    Pure decision state: the socket loop owns the network, this owns the rule.
    Positions are reseeded on each band refresh. A swap that moves any position
    into a different in-range/edge-window state marks a wake-up pending, and one
    wake-up goes out at most once per `min_seconds`.
    """

    def __init__(
        self,
        cfg: Config,
        positions: list[Position],
        min_seconds: float = TRIGGER_MIN_SECONDS,
    ):
        self.cfg = cfg
        self.min_seconds = min_seconds
        self.positions = positions
        self.states = {pos.token_id: self._state(pos, pos.tick) for pos in positions}
        self.pending = False
        self.last_dispatch = float("-inf")

    def _state(self, pos: Position, tick: int) -> tuple[bool, int]:
        in_range = pos.tick_lower <= tick < pos.tick_upper
        return in_range, band_zone(
            tick, pos.tick_lower, pos.tick_upper,
            self.cfg.thresholds.lp_range_warn_fraction,
        )

    def reseed(self, positions: list[Position]) -> None:
        self.positions = positions
        self.states = {pos.token_id: self._state(pos, pos.tick) for pos in positions}

    def due(self, now: float) -> bool:
        return self.pending and now - self.last_dispatch >= self.min_seconds

    def on_swap(self, log: dict, now: float) -> bool:
        """Record one log; return True when a wake-up is due right now."""
        pool = str(log.get("address") or "").lower()
        tick = swap_tick(log)
        if tick is not None:
            for pos in self.positions:
                if pos.pool.lower() != pool:
                    continue
                state = self._state(pos, tick)
                if state != self.states.get(pos.token_id):
                    self.states[pos.token_id] = state
                    self.pending = True
        return self.due(now)

    def dispatched(self, now: float, ok: bool) -> None:
        self.last_dispatch = now
        if ok:
            self.pending = False


class StreamTrigger:
    """Both fast lanes' wake-up rule on one shared cooldown.

    The swap rule fires when a swap moves a position near or across a band
    edge. The wallet rule fires when an approval or transfer log has a new
    block past the poll's scan margin, so the woken poll reads it. One wake-up
    is a whole poll run, so both lanes share the same minimum interval.
    """

    def __init__(
        self,
        cfg: Config,
        positions: list[Position],
        min_seconds: float = TRIGGER_MIN_SECONDS,
        wallet: WalletTrigger | None = None,
    ):
        self.swap = EdgeTrigger(cfg, positions, min_seconds)
        self.wallet = wallet
        self.min_seconds = min_seconds
        self.last_dispatch = float("-inf")

    def on_swap(self, log: dict, now: float) -> None:
        self.swap.on_swap(log, now)

    def on_wallet(self, log: dict, now: float) -> None:
        if self.wallet is not None:
            self.wallet.on_wallet(log, now)

    def on_head(self, number: int, now: float) -> None:
        if self.wallet is not None:
            self.wallet.on_head(number, now)

    def due(self, now: float) -> bool:
        ready = self.swap.pending or (
            self.wallet is not None and self.wallet.ready(now)
        )
        return ready and now - self.last_dispatch >= self.min_seconds

    def dispatched(self, now: float, ok: bool) -> None:
        self.last_dispatch = now
        if ok:
            self.swap.pending = False
            if self.wallet is not None:
                self.wallet.clear()


def _consume_trigger(
    ws,
    trigger,
    dispatch,
    out,
    deadline: float | None,
    idle_seconds: float,
    refresh_at: float,
    clock=time.monotonic,
    on_swap=None,
    silence_check=None,
    on_head=None,
    on_wallet=None,
    classify=None,
) -> bool:
    """Read frames until the socket dies, the window ends or the bands are due.

    Returns True when the positions should be re-read, False when the window
    ended. `dispatch()` returns "" on success or a short failure reason.
    `on_swap(now)` is called for each decoded Swap log so the caller can show
    that the stream is delivering, and `silence_check(now)` is called on every
    pass so the caller can end a run that has gone silent for too long.
    `on_head(now)` sees each new block header and `on_wallet(kind, now)` sees
    each log `classify` names as a wallet event; both also feed the trigger.
    """
    last_frame = clock()
    while True:
        now = clock()
        if silence_check is not None:
            silence_check(now)
        if now >= refresh_at:
            return True
        if trigger.due(now):
            reason = dispatch()
            trigger.dispatched(now, reason == "")
            if reason == "":
                out(f"trigger woke the poll at {utc_now()}")
            else:
                out(
                    f"trigger could not wake the poll ({scrub(reason)});"
                    " will try again"
                )
        if deadline is not None:
            remaining = deadline - now
            if remaining <= 0:
                return False
            limit = min(idle_seconds, remaining)
        else:
            limit = idle_seconds
        ws.settimeout(min(limit, TRIGGER_TICK_SECONDS))
        try:
            raw = ws.recv()
        except WebSocketTimeoutException:
            silent = clock() - last_frame
            if silent >= idle_seconds:
                raise StreamError(
                    f"no frame in {silent:.0f}s; treating the socket as dead"
                ) from None
            if deadline is not None and clock() >= deadline:
                return False
            continue
        last_frame = clock()
        if not raw:
            raise StreamError("the node closed the subscription")
        try:
            message = json.loads(raw)
        except ValueError:
            raise StreamError("the node sent something that is not JSON") from None
        params = message.get("params") if isinstance(message, dict) else None
        if not isinstance(params, dict) or "result" not in params:
            continue                      # a reply, a notice, a ping echo
        result = params["result"]
        now = clock()
        number = header_number(result)
        if number is not None:
            if on_head is not None:
                on_head(now)
            if hasattr(trigger, "on_head"):
                trigger.on_head(number, now)
            continue
        kind = classify(result) if classify is not None else None
        if kind is not None:
            if on_wallet is not None:
                on_wallet(kind, now)
            if hasattr(trigger, "on_wallet"):
                trigger.on_wallet(result, now)
            continue
        if on_swap is not None and swap_tick(result) is not None:
            on_swap(now)
        trigger.on_swap(result, now)


def trigger_watch(
    cfg: Config,
    dispatch,
    out=print,
    seconds: float | None = None,
    clock=time.monotonic,
    min_seconds: float = TRIGGER_MIN_SECONDS,
) -> int:
    """Wake the poll on a swap near a band edge or a wallet approval or transfer.

    This lane never sends an alert and keeps no state of its own. The poll owns
    the alert log, cooldowns and the shared database, so firing it keeps every
    message identical to the poll's own and avoids a second copy of a crossing
    sent by two alert paths. A dead socket costs latency, not coverage: the
    30-minute poll still reads everything.

    The swap lane shows whether it is receiving Swap events, and a run that
    receives none for `lp_stream.silence_fail_minutes` ends with a failure. The
    wallet lane rides the same socket and wakes the poll on an approval or a
    transfer log; it shows the first wallet event and a run-end count, and
    fails when no subscription frame (new block or wallet event) arrives for
    `wallet_stream.silence_fail_minutes`. A stream that accepts a subscription
    and then pushes nothing looks healthy to a heartbeat otherwise, so it must
    report failure just like a crashed run.
    """
    settings = cfg.lp_stream
    watch_swaps = settings.enabled
    filters = wallet_filters(cfg) if cfg.wallet_stream.enabled else []
    watch_wallet = bool(filters)
    if not watch_swaps and not watch_wallet:
        raise StreamError(
            "lp_stream is disabled and wallet_stream is disabled or has no"
            " wallet log filter; enable one in config.yaml to run the stream"
        )
    deadline = clock() + seconds if seconds else None
    urls = settings.urls or list(DEFAULT_STREAM_URLS)
    positions: list[Position] = []
    pools: list[str] = []
    wallet_trigger = WalletTrigger() if watch_wallet else None
    trigger = StreamTrigger(cfg, [], min_seconds, wallet_trigger)
    refreshed = 0.0
    backoff = 1.0
    attempt = 0
    swap_silence_seconds = settings.silence_fail_minutes * 60
    wallet_silence_seconds = cfg.wallet_stream.silence_fail_minutes * 60
    swaps = 0
    last_swap = clock()
    announced = False
    wallet_events = 0
    last_wallet = last_swap
    wallet_proof = last_swap
    wallet_announced = False

    def on_swap_seen(now: float) -> None:
        nonlocal swaps, last_swap, announced
        swaps += 1
        last_swap = now
        if not announced:
            announced = True
            out(f"stream  Swap event received at {utc_now()} ({swaps} this run)")

    def on_wallet_seen(kind: str, now: float) -> None:
        nonlocal wallet_events, last_wallet, wallet_proof, wallet_announced
        wallet_events += 1
        last_wallet = now
        wallet_proof = now
        if not wallet_announced:
            wallet_announced = True
            out(
                f"stream  wallet event received at {utc_now()}"
                f" ({kind}; {wallet_events} this run)"
            )

    def on_head_seen(now: float) -> None:
        nonlocal wallet_proof
        wallet_proof = now

    def check_silence(now: float) -> None:
        if pools and now - last_swap >= swap_silence_seconds:
            raise StreamSilent(
                f"no Swap event in {settings.silence_fail_minutes:g} min"
                f" ({swaps} received); the stream is not working"
            )
        if watch_wallet and now - wallet_proof >= wallet_silence_seconds:
            raise StreamSilent(
                f"no wallet stream frame in"
                f" {cfg.wallet_stream.silence_fail_minutes:g} min"
                f" ({wallet_events} wallet event(s) received);"
                " the wallet stream is not working"
            )

    if watch_wallet:
        out(
            f"stream  wallet watching {len(filters)} log filter(s):"
            " approvals and transfers"
        )

    while deadline is None or clock() < deadline:
        try:
            check_silence(clock())
        except StreamSilent as exc:
            out(f"stream  {scrub(exc)}")
            return 1
        if watch_swaps and (
            not positions or clock() - refreshed > settings.refresh_minutes * 60
        ):
            try:
                positions = _fresh_positions(cfg, out)
            except StreamError as exc:
                out(f"stream  {scrub(exc)}; retrying in {backoff:.0f}s")
                _sleep(backoff, deadline)
                backoff = min(backoff * 2, MAX_BACKOFF)
                continue
            pools = sorted(by_pool(positions))
            trigger = StreamTrigger(cfg, positions, min_seconds, wallet_trigger)
            refreshed = clock()
            if not pools:
                if not watch_wallet:
                    out("stream  no lp position to watch; the poll is all there is")
                    return 1
                out("stream  no lp position to watch; watching wallet events only")
            else:
                out(
                    f"stream  trigger watching {len(pools)} pool(s) for"
                    f" {len(positions)} position(s)"
                )

        url = urls[attempt % len(urls)]
        ws = None
        refresh = False
        try:
            ws = websocket.create_connection(
                url,
                timeout=settings.connect_seconds,
                header=[f"User-Agent: {USER_AGENT}"],
            )
            subscriptions: list[list] = []
            if pools:
                subscriptions.append(
                    ["logs", {"address": pools, "topics": [SWAP_TOPIC]}]
                )
            subscriptions.extend(filters)
            if watch_wallet:
                subscriptions.append(["newHeads"])
            _subscribe_all(ws, subscriptions)
            announced = False
            wallet_announced = False
            out(f"stream  trigger subscribed at {utc_now()} via {safe_url(url)}")
            backoff = 1.0
            attempt = 0
            refresh = _consume_trigger(
                ws,
                trigger,
                dispatch,
                out,
                deadline,
                settings.idle_seconds,
                refreshed + settings.refresh_minutes * 60 if watch_swaps else float("inf"),
                clock,
                on_swap=on_swap_seen,
                silence_check=check_silence,
                on_head=on_head_seen if watch_wallet else None,
                on_wallet=on_wallet_seen if watch_wallet else None,
                classify=(
                    (lambda log: classify_wallet(log, cfg)) if watch_wallet else None
                ),
            )
        except StreamSilent as exc:
            out(f"stream  {scrub(exc)}")
            return 1
        except StreamError as exc:
            out(f"stream  {safe_url(url)}: {scrub(exc)}; next endpoint in {backoff:.0f}s")
            attempt += 1
        except Exception as exc:  # noqa: BLE001 - any transport failure is a reconnect
            out(
                f"stream  {safe_url(url)}: connection failed: {type(exc).__name__}:"
                f" {scrub(exc)}; next endpoint in {backoff:.0f}s"
            )
            attempt += 1
        finally:
            if ws is not None:
                try:
                    ws.close()
                except Exception:  # noqa: BLE001 - closing a dead socket may fail
                    pass

        if deadline is not None and clock() >= deadline:
            break
        if refresh:
            refreshed = 0.0
            continue
        _sleep(backoff, deadline)
        backoff = min(backoff * 2, MAX_BACKOFF)
    if watch_swaps:
        out(
            f"stream  received {swaps} Swap event(s) this run;"
            f" last {clock() - last_swap:.0f}s ago"
        )
    if watch_wallet:
        if wallet_events:
            out(
                f"stream  wallet received {wallet_events} wallet event(s) this run;"
                f" last {clock() - last_wallet:.0f}s ago"
            )
        else:
            out("stream  wallet received 0 wallet event(s) this run")
    return 0


def watch(
    cfg: Config,
    store: Store,
    out=print,
    seconds: float | None = None,
) -> int:
    """Keep the swap subscription open: subscribe, act, reconnect. Runs until killed.

    `seconds` is for a one-off check ("is this working?") and stops the loop
    cleanly; the daemon leaves it unset.
    """
    settings = cfg.lp_stream
    if not settings.enabled:
        raise StreamError(
            "lp_stream is disabled in config.yaml; set lp_stream.enabled: true to run it"
        )
    notifier = Notifier(cfg, store)
    deadline = time.monotonic() + seconds if seconds else None
    urls = settings.urls or list(DEFAULT_STREAM_URLS)
    positions: list[Position] = []
    pools: list[str] = []
    refreshed = 0.0
    backoff = 1.0
    attempt = 0

    while deadline is None or time.monotonic() < deadline:
        if not pools or time.monotonic() - refreshed > settings.refresh_minutes * 60:
            try:
                positions = _positions(cfg, store, out)
            except StreamError as exc:
                out(f"stream  {scrub(exc)}; retrying in {backoff:.0f}s")
                _sleep(backoff, deadline)
                backoff = min(backoff * 2, MAX_BACKOFF)
                continue
            pools = sorted(by_pool(positions))
            refreshed = time.monotonic()
            if not pools:
                out("stream  no lp position to watch; the poll is all there is")
                return 1
            out(
                f"stream  watching {len(pools)} pool(s) for {len(positions)}"
                f" position(s); a position is re-read every {settings.refresh_minutes:g}m"
            )

        url = urls[attempt % len(urls)]
        ws = None
        stopped = False
        refresh = False
        try:
            ws = websocket.create_connection(
                url,
                timeout=settings.connect_seconds,
                header=[f"User-Agent: {USER_AGENT}"],
            )
            _subscribe(ws, pools)
            store.replace_snapshot(SOURCE, "connected_at", 1, "BOOL", utc_now())
            out(f"stream  subscribed at {utc_now()} via {safe_url(url)}")
            backoff = 1.0
            attempt = 0                # this endpoint works; try it first again
            refresh = _consume(
                ws,
                cfg,
                store,
                notifier,
                positions,
                out,
                deadline,
                settings.idle_seconds,
                refreshed + settings.refresh_minutes * 60,
            )
            stopped = not refresh
        except StreamError as exc:
            out(f"stream  {safe_url(url)}: {scrub(exc)}; next endpoint in {backoff:.0f}s")
            attempt += 1
        except Exception as exc:  # noqa: BLE001 - any transport failure is a reconnect
            out(
                f"stream  {safe_url(url)}: connection failed: {type(exc).__name__}:"
                f" {scrub(exc)}; next endpoint in {backoff:.0f}s"
            )
            attempt += 1
        finally:
            if ws is not None:
                try:
                    ws.close()
                except Exception:  # noqa: BLE001 - closing a dead socket may fail
                    pass

        if stopped:
            return 0
        if refresh:
            # A healthy socket that is due a re-read: drop it and start again
            # with the bands as they are on chain now, without backing off.
            refreshed = 0.0
            continue
        _sleep(backoff, deadline)
        backoff = min(backoff * 2, MAX_BACKOFF)
    return 0
