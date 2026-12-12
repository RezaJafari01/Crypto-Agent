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
