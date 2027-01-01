"""The wallet fast lane: approval and transfer filters, wake-up delay and silence.

No socket is opened here. The filters, the log classifier and the trigger are
pure functions of config, a log dict and a clock, and the full lane runs against
a scripted socket that answers subscriptions and pushes frames in order.
"""

from __future__ import annotations

import json

import pytest
from websocket import WebSocketTimeoutException

from monitor.fetch import lp_stream, wallet_stream
from monitor.fetch import wallet_events
from monitor.fetch.wallet_events import (
    APPROVAL_FOR_ALL_TOPIC,
    APPROVAL_TOPIC,
    NFPM,
    TRANSFER_TOPIC,
)


def owner_topic(cfg) -> str:
    return "0x" + cfg.wallet.address[2:].lower().rjust(64, "0")


def other_topic(hex_pair: str = "33") -> str:
    return "0x" + hex_pair * 32


def approval_log(cfg, block: int = 100) -> dict:
    return {
        "address": cfg.tokens[1].contract,
        "topics": [APPROVAL_TOPIC, owner_topic(cfg), other_topic("22")],
        "data": "0x" + format(1, "064x"),
        "blockNumber": hex(block),
        "transactionHash": "0xabc",
    }


def subscription_frame(result) -> str:
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "method": "eth_subscription",
            "params": {"subscription": "0x1", "result": result},
        }
    )


def ticking_clock(step: float):
    now = [0.0]

    def clock() -> float:
        now[0] += step
        return now[0]

    return clock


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


class ScriptSocket:
    """Answers every subscribe request, then pushes the scripted frames."""

    def __init__(self, frames):
        self.frames = list(frames)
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
        if self.frames:
            return self.frames.pop(0)
        raise WebSocketTimeoutException("timed out")

    def close(self):
        pass


# ------------------------------------------------------------------- filters
def test_filters_cover_approvals_and_transfers_for_the_configured_wallet(cfg):
    cfg.venues.append({"kind": "lp", "token_id": 4391533})

    built = wallet_stream.filters(cfg)

    assert len(built) == 6
    owner = owner_topic(cfg)
    contracts = [cfg.tokens[1].contract]
    assert built[0] == [
        "logs",
        {"address": contracts, "topics": [APPROVAL_TOPIC, owner]},
    ]
    assert built[1] == [
        "logs",
        {"address": contracts, "topics": [TRANSFER_TOPIC, owner]},
    ]
    assert built[2] == [
        "logs",
        {"address": contracts, "topics": [TRANSFER_TOPIC, None, owner]},
    ]
    assert built[3] == [
        "logs",
        {"address": [NFPM], "topics": [APPROVAL_TOPIC, owner]},
    ]
    assert built[4] == [
        "logs",
        {"address": [NFPM], "topics": [APPROVAL_FOR_ALL_TOPIC, owner]},
    ]
    assert built[5] == [
        "logs",
        {
            "address": [NFPM],
            "topics": [
                TRANSFER_TOPIC,
                None,
                None,
                "0x" + format(4391533, "064x"),
            ],
        },
    ]


def test_no_filters_when_wallet_history_is_off_or_the_wallet_is_unset(cfg):
    cfg.wallet_events.enabled = False
    assert wallet_stream.filters(cfg) == []

    cfg.wallet_events.enabled = True
    cfg.wallets[0].configured = False
    cfg.wallets[0].address = ""
    assert wallet_stream.filters(cfg) == []


# ---------------------------------------------------------------- classify
def test_token_approval_and_both_transfer_directions_are_recognised(cfg):
    owner = owner_topic(cfg)
    other = other_topic()
    contract = cfg.tokens[1].contract

    assert (
        wallet_stream.classify(
            {
                "address": contract,
                "topics": [APPROVAL_TOPIC, owner, other],
            },
            cfg,
        )
        == "token approval"
    )
    assert (
        wallet_stream.classify(
            {"address": contract, "topics": [TRANSFER_TOPIC, owner, other]},
            cfg,
        )
        == "token transfer out"
    )
    assert (
        wallet_stream.classify(
            {"address": contract, "topics": [TRANSFER_TOPIC, other, owner]},
            cfg,
        )
        == "token transfer in"
    )


def test_position_approvals_operator_approvals_and_position_transfers_are_recognised(
    cfg,
):
    cfg.venues.append({"kind": "lp", "token_id": 4391533})
    owner = owner_topic(cfg)
    other = other_topic()
    token_id_topic = "0x" + format(4391533, "064x")

    assert (
        wallet_stream.classify(
            {
                "address": NFPM,
                "topics": [APPROVAL_TOPIC, owner, other, token_id_topic],
            },
            cfg,
        )
        == "position approval"
    )
    assert (
        wallet_stream.classify(
            {
                "address": NFPM,
                "topics": [APPROVAL_FOR_ALL_TOPIC, owner, other],
            },
            cfg,
        )
        == "operator approval"
    )
    assert (
        wallet_stream.classify(
            {
                "address": NFPM,
                "topics": [TRANSFER_TOPIC, other, owner, token_id_topic],
            },
            cfg,
        )
        == "position transfer"
    )
    # A position id the program does not read is not one of our events.
    assert (
        wallet_stream.classify(
            {
                "address": NFPM,
                "topics": [
                    TRANSFER_TOPIC,
                    other,
                    owner,
                    "0x" + format(1, "064x"),
                ],
            },
            cfg,
        )
        is None
    )


def test_events_for_another_owner_and_self_transfers_are_not_wallet_events(cfg):
    owner = owner_topic(cfg)
    other = other_topic()
    contract = cfg.tokens[1].contract

    assert (
        wallet_stream.classify(
            {"address": contract, "topics": [APPROVAL_TOPIC, other, other]},
            cfg,
        )
        is None
    )
    assert (
        wallet_stream.classify(
            {"address": contract, "topics": [TRANSFER_TOPIC, owner, owner]},
            cfg,
        )
        is None
    )
    assert (
        wallet_stream.classify(
            {"address": "0x" + "44" * 20, "topics": [TRANSFER_TOPIC, owner, other]},
            cfg,
        )
        is None
    )


def test_a_new_head_is_read_as_a_block_number_not_a_wallet_event(cfg):
    assert wallet_stream.header_number({"number": "0xa4"}) == 164
    assert wallet_stream.header_number(approval_log(cfg)) is None
    assert wallet_stream.header_number({"number": "oops"}) is None
    assert wallet_stream.header_number("not a dict") is None


# ----------------------------------------------------------------- trigger
def test_a_wallet_event_waits_for_the_poll_scan_margin():
    trigger = wallet_stream.WalletTrigger()

    trigger.on_wallet({"blockNumber": hex(100)}, 0.0)

    assert trigger.ready(0.0) is False
    trigger.on_head(150, 0.0)
    assert trigger.ready(0.0) is False
    trigger.on_head(164, 0.0)
    assert trigger.ready(0.0) is True

    trigger.clear()
    assert trigger.ready(0.0) is False


def test_a_wallet_event_wakes_without_a_new_head_after_the_fallback():
    trigger = wallet_stream.WalletTrigger(fallback_seconds=90.0)

    trigger.on_wallet({"blockNumber": hex(100)}, 0.0)

    assert trigger.ready(89.0) is False
    assert trigger.ready(90.0) is True


def test_the_trigger_loop_wakes_once_for_a_wallet_event(cfg):
    approval = approval_log(cfg, block=100)
    head = {"number": hex(100 + wallet_events.HEAD_MARGIN)}
    wallet = wallet_stream.WalletTrigger()
    built = lp_stream.StreamTrigger(cfg, [], min_seconds=300.0, wallet=wallet)
    calls = []
    seen = []
    heads = []

    stopped = lp_stream._consume_trigger(
        FrameSocket([subscription_frame(approval), subscription_frame(head)]),
        built,
        lambda: (calls.append(1) or ""),
        lambda *_: None,
        deadline=20.0,
        idle_seconds=60.0,
        refresh_at=1e9,
        clock=ticking_clock(1.0),
        on_head=lambda now: heads.append(now),
        on_wallet=lambda kind, now: seen.append(kind),
        classify=lambda log: wallet_stream.classify(log, cfg),
    )

    assert stopped is False
    assert seen == ["token approval"]
    assert len(heads) == 1
    assert calls == [1]


# -------------------------------------------------------------- trigger_watch
def test_a_wallet_event_wakes_the_poll_and_is_shown(cfg, monkeypatch):
    cfg.lp_stream.enabled = False        # wallet lane only: no position read
    cfg.wallet_stream.silence_fail_minutes = 999.0
    cfg.lp_stream.idle_seconds = 1e9
    approval = approval_log(cfg, block=100)
    head = {"number": hex(100 + wallet_events.HEAD_MARGIN)}
    socket = ScriptSocket([subscription_frame(approval), subscription_frame(head)])
    monkeypatch.setattr(
        lp_stream.websocket, "create_connection", lambda *a, **k: socket
    )
    calls = []
    lines: list[str] = []

    result = lp_stream.trigger_watch(
        cfg,
        lambda: (calls.append(1) or ""),
        out=lines.append,
        seconds=100,
        clock=ticking_clock(0.1),
    )

    assert result == 0
    assert calls == [1]
    assert any(
        "wallet event received" in line and "token approval" in line
        for line in lines
    )
    assert any("wallet received 1 wallet event(s)" in line for line in lines)


def test_a_wallet_stream_that_sends_no_frame_fails(cfg, monkeypatch):
    cfg.lp_stream.enabled = False
    cfg.wallet_stream.silence_fail_minutes = 1.0
    socket = ScriptSocket([])
    monkeypatch.setattr(
        lp_stream.websocket, "create_connection", lambda *a, **k: socket
    )
    lines: list[str] = []

    result = lp_stream.trigger_watch(
        cfg,
        lambda: "",
        out=lines.append,
        seconds=600,
        clock=ticking_clock(31.0),
    )

    assert result == 1
    assert any("no wallet stream frame in 1 min" in line for line in lines)


def test_both_lanes_off_is_an_error(cfg):
    cfg.lp_stream.enabled = False
    cfg.wallet_events.enabled = False

    with pytest.raises(lp_stream.StreamError, match="wallet_stream is disabled"):
        lp_stream.trigger_watch(cfg, lambda: "")
