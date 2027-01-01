"""The websocket fast lane: the Swap payload, and the alerts it implies.

No socket is opened here. `swap_tick` and `apply_swap` are the two places a
bug would put a wrong tick or a duplicated alert in front of the user, and both
are pure functions of a log dict and the stored state.
"""

from __future__ import annotations

import json

import pytest
from websocket import WebSocketTimeoutException

from monitor.fetch.lp_stream import (
    SOURCE,
    SWAP_TOPIC,
    StreamError,
    _consume,
    apply_swap,
    by_pool,
    swap_tick,
)
from monitor.rules import RULE_RANGE, RULE_RANGE_NEAR
from monitor.store import Store

POOL = "0x7f51c8aaa6b0599abd16674e2b17fec7a9f674a1"
OTHER_POOL = "0xaead6bd31dd66eb3a6216aaf271d0e661585b0b1"


def _word(value: int) -> str:
    return format(value & ((1 << 256) - 1), "064x")


def swap_log(tick: int, pool: str = POOL, topic: str = SWAP_TOPIC) -> dict:
    """A Swap log shaped like the ones the live pools emit: 3 topics, 7 words."""
    data = "0x" + "".join(
        [
            _word(1),                       # amount0
            _word(2),                       # amount1
            _word(1 << 96),                 # sqrtPriceX96
            _word(10**18),                  # liquidity
            _word(tick),                    # tick (sign-extended int24)
            _word(0),                       # protocolFeesToken0
            _word(0),                       # protocolFeesToken1
        ]
    )
    return {
        "address": pool,
        "topics": [topic, "0x" + "00" * 32, "0x" + "11" * 32],
        "data": data,
        "blockNumber": "0x1",
        "transactionHash": "0x" + "22" * 32,
    }


def test_the_tick_is_read_from_the_fifth_data_word():
    assert swap_tick(swap_log(3106)) == 3106


def test_a_negative_tick_survives_the_int24_decode():
    # #4511486's pool was at tick -9314 when this was checked on chain.
    assert swap_tick(swap_log(-9314, pool=OTHER_POOL)) == -9314


def test_another_event_from_the_same_pool_is_not_a_swap():
    mint = "0x7a53080ba414158be7ec69b987b5fb7d07dee101fe85488f0853ae16239d0bde"
    assert swap_tick(swap_log(3106, topic=mint)) is None


def test_a_swap_in_a_pool_we_do_not_hold_changes_nothing(cfg, store, position):
    pos = position(tick=4391)
    pos.was_in_range = True
    pos.prior_edge_zone = 0

    events, tick = apply_swap(cfg, store, [pos], swap_log(6800, pool=OTHER_POOL))

    assert (events, tick) == ([], None)
    assert pos.was_in_range is True


def test_truncated_data_is_ignored_rather_than_guessed():
    log = swap_log(3106)
    log["data"] = log["data"][: 2 + 4 * 64]
    assert swap_tick(log) is None


def test_positions_are_grouped_by_pool(position):
    one = position(token_id=1)
    two = position(token_id=2, tick_lower=2250, tick_upper=13250)
    other = position(token_id=3, pool=OTHER_POOL)
    grouped = by_pool([one, two, other])
    assert grouped[POOL] == [one, two]
    assert grouped[OTHER_POOL] == [other]


def test_a_swap_inside_the_edge_window_warns_once(cfg, store, position):
    pos = position(tick=4391)
    pos.was_in_range = True
    pos.prior_edge_zone = 0

    # 6950 against a 6900 lower edge is ~0.5% away, inside the 5% window.
    events, tick = apply_swap(cfg, store, [pos], swap_log(6950))

    assert tick == 6950
    assert [e.rule for e in events] == [RULE_RANGE_NEAR]
    assert events[0].severity == "warn"
    assert events[0].fingerprint == "lp_near:4391533:low"
    assert "above its lower edge" in events[0].message

    # The state is written back, so the same price does not speak twice.
    again, _ = apply_swap(cfg, store, [pos], swap_log(6950))
    assert again == []
    assert pos.prior_edge_zone == -1


def test_a_swap_that_leaves_the_band_is_announced_once(cfg, store, position):
    pos = position(tick=4391)
    pos.was_in_range = True
    pos.prior_edge_zone = 0

    events, _ = apply_swap(cfg, store, [pos], swap_log(6800))

    assert [e.rule for e in events] == [RULE_RANGE]
    assert events[0].fingerprint == "lp_range:4391533:out"
    assert "left its range" in events[0].message

    # The poll reads the stored in_range next, so it must not say it again.
    again, _ = apply_swap(cfg, store, [pos], swap_log(6800))
    assert again == []
    stored = store.latest_snapshot("in_range", source=f"lp:{POOL}:4391533")
    assert int(stored["value"]) == 0


def test_only_the_positions_in_that_pool_are_evaluated(cfg, store, position):
    held = position(tick=4391)
    held.was_in_range = True
    held.prior_edge_zone = 0
    elsewhere = position(token_id=4511486, pool=OTHER_POOL, tick=0, tick_lower=-5700, tick_upper=5300)
    elsewhere.was_in_range = True
    elsewhere.prior_edge_zone = 0

    events, _ = apply_swap(cfg, store, [held, elsewhere], swap_log(6800))

    assert [e.rule for e in events] == [RULE_RANGE]
    assert events[0].fingerprint == "lp_range:4391533:out"
    assert elsewhere.was_in_range is True


def test_a_non_swap_log_changes_nothing(cfg, store, position):
    pos = position(tick=4391)
    pos.was_in_range = True
    pos.prior_edge_zone = 0
    mint = "0x7a53080ba414158be7ec69b987b5fb7d07dee101fe85488f0853ae16239d0bde"

    events, tick = apply_swap(cfg, store, [pos], swap_log(6800, topic=mint))

    assert (events, tick) == ([], None)
    assert pos.was_in_range is True
    assert store.latest_snapshot("in_range", source=f"lp:{POOL}:4391533") is None


class QuietSocket:
    """A subscription the node accepts and then never speaks on.

    That is publicnode's actual behaviour, and it is indistinguishable from a
    calm market without a timeout.
    """

    def __init__(self):
        self.timeouts = []

    def settimeout(self, seconds):
        self.timeouts.append(seconds)

    def recv(self):
        raise WebSocketTimeoutException("timed out")


def ticking_clock(step: float):
    now = [0.0]

    def clock() -> float:
        now[0] += step
        return now[0]

    return clock


class OneFrameSocket:
    """Delivers one subscription push, then goes quiet."""

    def __init__(self, frame: str):
        self.frame = frame

    def settimeout(self, seconds):
        pass

    def recv(self):
        if self.frame is None:
            raise WebSocketTimeoutException("timed out")
        frame, self.frame = self.frame, None
        return frame


class RecordingNotifier:
    """Stands in for the notifier: records what would have been sent."""

    def __init__(self):
        self.events = []

    def deliver(self, events):
        self.events.extend(events)
        return [(event, "sent", "") for event in events]


def test_a_frame_is_decided_stored_and_delivered(cfg, store, position):
    # The whole socket path short of the socket: one real push, one crossing.
    # This is the case the timeout tests cannot see, and it is where a leftover
    # variable once turned every swap into a NameError.
    pos = position(tick=4391)
    pos.was_in_range = True
    pos.prior_edge_zone = 0
    notifier = RecordingNotifier()
    frame = json.dumps(
        {
            "jsonrpc": "2.0",
            "method": "eth_subscription",
            "params": {"subscription": "0x1", "result": swap_log(6800)},
        }
    )

    stopped = _consume(
        OneFrameSocket(frame), cfg, store, notifier, [pos], lambda *_: None,
        deadline=4.0,
        idle_seconds=300.0,
        refresh_at=1e9,
        clock=ticking_clock(1.0),
    )

    assert stopped is False                    # the window ended, not the socket
    assert [event.rule for event in notifier.events] == [RULE_RANGE]
    stored = store.latest_snapshot("last_swap", source=SOURCE)
    assert int(stored["value"]) == 6800


def test_a_silent_socket_is_dead_even_inside_a_longer_window(cfg, store):
    # 300s of silence with 1000s still to run on `--for` is a dead node, not the
    # window ending. Reporting success there ended a long run 700s early.
    with pytest.raises(StreamError, match="treating the socket as dead"):
        _consume(
            QuietSocket(), cfg, store, None, [], lambda *_: None,
            deadline=1000.0,
            idle_seconds=300.0,
            refresh_at=1e9,
            clock=ticking_clock(200.0),
        )


def test_a_window_shorter_than_the_idle_timeout_ends_cleanly(cfg, store):
    # The other side of that rule: a `--for` window that runs out first is the
    # window ending, and must not be reported as a dead socket.
    stopped_refresh = _consume(
        QuietSocket(), cfg, store, None, [], lambda *_: None,
        deadline=6.0,
        idle_seconds=300.0,
        refresh_at=1e9,
        clock=ticking_clock(1.0),
    )
    assert stopped_refresh is False


def test_the_first_swap_records_state_even_with_nothing_to_say(cfg, store, position):
    # 4391 sits below the 6900 edge, so there is nothing to announce on a first
    # read (a crossing needs a previous state), but the state must be recorded
    # or the next poll would treat it as a first read again.
    pos = position(tick=4391)
    events, _ = apply_swap(cfg, store, [pos], swap_log(4391))

    assert events == []
    stored = store.latest_snapshot("in_range", source=f"lp:{POOL}:4391533")
    assert int(stored["value"]) == 0
    assert pos.was_in_range is False
    assert pos.prior_edge_zone == 0


# --------------------------------------------------------- trigger fast lane
class FrameSocket:
    """Delivers the given frames in order, then times out."""

    def __init__(self, frames):
        self.frames = list(frames)

    def settimeout(self, seconds):
        pass

    def recv(self):
        if not self.frames:
            raise WebSocketTimeoutException("timed out")
        return self.frames.pop(0)


def subscription_frame(log: dict) -> str:
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "method": "eth_subscription",
            "params": {"subscription": "0x1", "result": log},
        }
    )


def test_the_trigger_marks_a_pending_wakeup_only_on_a_state_change(cfg, position):
    from monitor.fetch.lp_stream import EdgeTrigger

    pos = position(tick=8000)                      # in band, clear of both edges
    trigger = EdgeTrigger(cfg, [pos], min_seconds=300.0)

    assert trigger.on_swap(swap_log(8000), 0.0) is False     # no change
    assert trigger.pending is False
    assert trigger.on_swap(swap_log(6950), 10.0) is True    # into lower window
    assert trigger.pending is True

    # One wake-up is a whole poll run: no second one inside the cooldown.
    trigger.dispatched(10.0, ok=True)
    assert trigger.pending is False
    assert trigger.last_dispatch == 10.0
    assert trigger.on_swap(swap_log(6800), 20.0) is False   # now out of range
    assert trigger.pending is True
    assert trigger.on_swap(swap_log(6800), 25.0) is False   # same state, no wake
    assert trigger.due(309.0) is False
    assert trigger.due(310.0) is True


def test_a_failed_wakeup_stays_pending_until_it_goes_out(cfg, position):
    from monitor.fetch.lp_stream import EdgeTrigger

    pos = position(tick=8000)
    trigger = EdgeTrigger(cfg, [pos], min_seconds=300.0)
    assert trigger.on_swap(swap_log(6800), 0.0) is True
    trigger.dispatched(0.0, ok=False)
    assert trigger.pending is True
    assert trigger.due(1.0) is False
    assert trigger.due(300.0) is True


def test_the_trigger_loop_dispatches_once_for_one_crossing(cfg):
    from monitor.fetch.lp_stream import EdgeTrigger, _consume_trigger
    from monitor.store import utc_now as _utc_now

    pos = dict(
        token_id=1, pair="CAKE/USDT", pool=POOL, fee=2500,
        symbol0="CAKE", symbol1="USDT", tick_lower=6900, tick_upper=10950,
        tick=8000, liquidity=10**18, amount0=1.0, amount1=1.0,
        fees0=0.0, fees1=0.0, observed_at=_utc_now(),
    )
    from monitor.fetch.lp import Position

    built = Position(**pos)
    trigger = EdgeTrigger(cfg, [built], min_seconds=300.0)
    calls = []
    frames = [
        subscription_frame(swap_log(6800)),
        subscription_frame(swap_log(6800)),
    ]
    stopped = _consume_trigger(
        FrameSocket(frames), trigger,
        lambda: (calls.append(1) or ""),
        lambda *_: None,
        deadline=10.0,
        idle_seconds=60.0,
        refresh_at=1e9,
        clock=ticking_clock(1.0),
    )
    assert stopped is False
    assert calls == [1]


def test_the_trigger_loop_counts_swap_frames_and_not_notices(cfg, position):
    from monitor.fetch.lp_stream import EdgeTrigger, _consume_trigger

    pos = position(tick=8000)
    trigger = EdgeTrigger(cfg, [pos], min_seconds=300.0)
    seen = []
    notice = json.dumps({"jsonrpc": "2.0", "id": 1, "result": "0x1"})
    frames = [
        notice,
        subscription_frame(swap_log(8000)),
    ]
    _consume_trigger(
        FrameSocket(frames), trigger,
        lambda: "",
        lambda *_: None,
        deadline=10.0,
        idle_seconds=60.0,
        refresh_at=1e9,
        clock=ticking_clock(1.0),
        on_swap=seen.append,
    )
    assert len(seen) == 1


def test_the_trigger_loop_raises_when_no_swap_arrives_for_too_long(cfg, position):
    from monitor.fetch.lp_stream import EdgeTrigger, StreamSilent, _consume_trigger

    pos = position(tick=8000)
    trigger = EdgeTrigger(cfg, [pos], min_seconds=300.0)

    def silence_check(now):
        if now >= 120.0:
            raise StreamSilent("no Swap event in 2 min (0 received)")

    with pytest.raises(StreamSilent, match="no Swap event"):
        _consume_trigger(
            FrameSocket([]), trigger,
            lambda: "",
            lambda *_: None,
            deadline=1000.0,
            idle_seconds=300.0,
            refresh_at=1e9,
            clock=ticking_clock(30.0),
            silence_check=silence_check,
        )


class SubscribingQuietSocket:
    """Answers every subscribe request, then pushes nothing at all."""

    def __init__(self):
        self.replies = []

    def send(self, data):
        message = json.loads(data)
        if message.get("method") == "eth_subscribe":
            self.replies.append(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": message.get("id"),
                        "result": f"0x{message.get('id')}",
                    }
                )
            )

    def settimeout(self, seconds):
        pass

    def recv(self):
        if self.replies:
            return self.replies.pop(0)
        raise WebSocketTimeoutException("timed out")

    def close(self):
        pass


def test_a_silent_trigger_run_ends_with_failure(cfg, position, monkeypatch):
    """A stream that gets no Swap event must fail, not ping the check green."""
    from monitor.fetch import lp_stream

    cfg.lp_stream.silence_fail_minutes = 1.0
    pos = position(tick=8000)
    monkeypatch.setattr(
        lp_stream.websocket, "create_connection",
        lambda *a, **k: SubscribingQuietSocket(),
    )
    monkeypatch.setattr(lp_stream, "fetch_positions", lambda _cfg: ([pos], []))
    lines: list[str] = []
    result = lp_stream.trigger_watch(
        cfg, lambda: "", out=lines.append, seconds=600,
        clock=ticking_clock(31.0),
    )
    assert result == 1
    assert any("no Swap event in 1 min" in line for line in lines)


def test_a_keyed_url_is_never_printed(cfg, capsys, monkeypatch):
    from monitor import cli
    from monitor.fetch import lp_stream

    key = "supersecretkey1234567890"
    url = f"wss://bsc-mainnet.nodereal.io/ws/v1/{key}"
    cfg.lp_stream.urls = [url]

    class RefusingSocket:
        def __init__(self, *a, **k):
            pass

        def send(self, data):
            pass

        def settimeout(self, seconds):
            pass

        def recv(self):
            raise RuntimeError(f"handshake failed for {url}?token={key}")

        def close(self):
            pass

    monkeypatch.setattr(lp_stream.websocket, "create_connection", RefusingSocket)
    monkeypatch.setattr(lp_stream, "fetch_positions", lambda _cfg: ([], []))
    assert cli.cmd_watch(cfg, seconds=0.5, trigger=True) in (0, 1)
    # A loop that never got a position returns before connecting; either way
    # nothing printed may carry the key.
    out = capsys.readouterr().out
    assert key not in out
    assert lp_stream.safe_url(url) == "wss://bsc-mainnet.nodereal.io"
    assert key not in lp_stream.scrub(f"boom {url} more")


def test_dispatch_polls_monitor_alerts_with_the_workflow_token(monkeypatch):
    from monitor import cli

    seen = {}

    class Resp:
        status_code = 204

    def fake_post(url, json=None, timeout=None, headers=None):
        seen.update(url=url, json=json, headers=headers)
        return Resp()

    monkeypatch.setenv("GITHUB_TOKEN", "wf-token-not-real")
    monkeypatch.setenv("GITHUB_REPOSITORY", "RezaJafari01/Crypto-Agent")
    monkeypatch.setenv("GITHUB_REF_NAME", "main")
    monkeypatch.setattr(cli.requests, "post", fake_post)

    assert cli._dispatch_poll() == ""
    assert seen["url"].endswith("/actions/workflows/monitor-alerts.yml/dispatches")
    assert seen["json"] == {"ref": "main"}
    assert seen["headers"]["Authorization"] == "Bearer wf-token-not-real"

    seen.clear()
    class Bad(Resp):
        status_code = 503

    monkeypatch.setattr(cli.requests, "post", lambda *a, **k: Bad())
    assert cli._dispatch_poll() == "GitHub answered HTTP 503"
    monkeypatch.delenv("GITHUB_TOKEN")
    assert "not set" in cli._dispatch_poll()
