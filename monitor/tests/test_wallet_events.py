"""Wallet-history rules: approvals and position ownership, seeded and bounded."""

from __future__ import annotations

import pytest

from monitor import cli
from monitor.digest import gaps_from_status
from monitor.fetch import rpc
from monitor.fetch.prices import Quote
from monitor.fetch.wallet_events import (
    APPROVAL_FOR_ALL_TOPIC,
    APPROVAL_TOPIC,
    SOURCE,
    TRANSFER_TOPIC,
    Approval,
    PositionApproval,
    PositionMove,
    WalletEventsError,
    scan,
)
from monitor.rules import (
    RULE_APPROVAL,
    RULE_LP_APPROVAL,
    RULE_POSITION_MOVED,
    evaluate,
    wallet_events_status,
)
from monitor.store import Store, utc_now

POOL = "0x7f51c8aaa6b0599abd16674e2b17fec7a9f674a1"
WALLET = "0x1111111111111111111111111111111111111111"
SPENDER = "0x1111111254EEB25477B68fb85Ed929f73A960582"


def approval(unlimited: bool = True, tx: str = "0xabc") -> Approval:
    return Approval(
        symbol="USDT",
        spender=SPENDER,
        amount=None if unlimited else 12.5,
        unlimited=unlimited,
        tx=tx,
        block=100,
        observed_at=utc_now(),
    )


def move(tx: str = "0xdef") -> PositionMove:
    return PositionMove(
        token_id=4391533,
        from_addr=WALLET,
        to_addr="0x2222222222222222222222222222222222222222",
        tx=tx,
        block=101,
        observed_at=utc_now(),
    )


# ------------------------------------------------------------------ decode
def test_scan_names_the_token_and_decodes_the_spender(monkeypatch, cfg):
    calls = []

    def fake_logs(url, address, topics, from_block, to_block, timeout, retries=1):
        calls.append((address, topics, from_block, to_block))
        if address.lower() == cfg.tokens[1].contract.lower():
            if topics[0] != APPROVAL_TOPIC:
                return []
            return [
                {
                    "topics": [
                        APPROVAL_TOPIC,
                        "0x" + WALLET[2:].lower().rjust(64, "0"),
                        "0x" + SPENDER[2:].lower().rjust(64, "0"),
                    ],
                    "data": "0x" + format((1 << 256) - 1, "064x"),
                    "transactionHash": "0xabc",
                    "blockNumber": hex(100),
                }
            ]
        if topics[0] in (APPROVAL_TOPIC, APPROVAL_FOR_ALL_TOPIC):
            return []
        return [
            {
                "topics": [
                    TRANSFER_TOPIC,
                    "0x" + WALLET[2:].lower().rjust(64, "0"),
                    "0x" + "22" * 20,
                    "0x" + format(4391533, "064x"),
                ],
                "data": "0x",
                "transactionHash": "0xdef",
                "blockNumber": hex(101),
            }
        ]

    monkeypatch.setattr("monitor.fetch.wallet_events.rpc.logs", fake_logs)
    approvals, moves, position_approvals, transfers = scan(cfg, [4391533], 10, 20)

    assert len(approvals) == 1 and approvals[0].symbol == "USDT"
    assert approvals[0].unlimited and approvals[0].spender.lower() == SPENDER.lower()
    assert len(moves) == 1 and moves[0].token_id == 4391533
    assert moves[0].from_addr.lower() == WALLET.lower()
    assert position_approvals == []
    assert transfers == []
    # Token approval, token transfer out and in, two position-manager approval
    # queries, and one position transfer.
    assert len(calls) == 6
    assert all(c[2:] == (10, 20) for c in calls)
    assert calls[0][0].lower() == cfg.tokens[1].contract.lower()


def test_a_contract_that_does_not_answer_fails_the_whole_scan(monkeypatch, cfg):
    monkeypatch.setattr(
        "monitor.fetch.wallet_events.rpc.logs",
        lambda *a, **k: (_ for _ in ()).throw(rpc.RpcError("limit exceeded")),
    )
    with pytest.raises(WalletEventsError, match="limit exceeded"):
        scan(cfg, [], 10, 20)


# ------------------------------------------------------------------- rules
def test_an_unlimited_approval_is_critical_and_speaks_once(cfg, store):
    events, _ = evaluate(cfg, store, [], None, approvals=[approval()])
    assert [(e.rule, e.severity) for e in events] == [(RULE_APPROVAL, "critical")]
    assert "unlimited" in events[0].message
    assert SPENDER.lower() in events[0].message.lower()
    # Recording is what the send path does; the cooldown reads the alert log.
    store.record_alert(
        events[0].rule, events[0].severity, events[0].message, events[0].fingerprint
    )

    again, _ = evaluate(cfg, store, [], None, approvals=[approval()])
    assert again == [], "the same approval inside the cooldown is not news twice"


def test_a_bounded_token_approval_stays_digest_tier(cfg, store):
    events, _ = evaluate(cfg, store, [], None, approvals=[approval(unlimited=False)])
    assert [(e.rule, e.severity) for e in events] == [(RULE_APPROVAL, "digest")]


def test_position_nft_approvals_are_reported(cfg, store):
    token_approval = PositionApproval(
        kind="token", token_id=4391533, operator=SPENDER, approved=True,
        tx="0xaaa", block=102, observed_at=utc_now(),
    )
    operator_approval = PositionApproval(
        kind="operator", token_id=None, operator=SPENDER, approved=True,
        tx="0xbbb", block=103, observed_at=utc_now(),
    )
    events, _ = evaluate(
        cfg, store, [], None,
        position_approvals=[token_approval, operator_approval],
    )
    assert [(e.rule, e.severity) for e in events] == [
        (RULE_LP_APPROVAL, "critical"),
        (RULE_LP_APPROVAL, "critical"),
    ]
    assert "LP #4391533 approved" in events[0].message
    assert "may move all your LP positions" in events[1].message
    for event in events:
        store.record_alert(event.rule, event.severity, event.message, event.fingerprint)
    again, _ = evaluate(
        cfg, store, [], None,
        position_approvals=[token_approval, operator_approval],
    )
    assert again == []


def test_a_position_owner_change_is_reported_without_claiming_it_was_mine(cfg, store):
    events, _ = evaluate(cfg, store, [], None, position_moves=[move()])
    assert [e.rule for e in events] == [RULE_POSITION_MOVED]
    assert "cannot tell whether this was your transaction" in events[0].message
    store.record_alert(
        events[0].rule, events[0].severity, events[0].message, events[0].fingerprint
    )

    again, _ = evaluate(cfg, store, [], None, position_moves=[move()])
    assert again == []


def test_wallet_rules_are_disarmed_until_a_scan_is_stored(cfg, store):
    states = wallet_events_status(cfg, store)
    assert [s.armed for s in states] == [False, False, False, False]
    assert "no log scan yet" in states[0].reason

    store.record_snapshot(SOURCE, "scan_block", 100, "BLOCK", utc_now())
    assert [s.armed for s in wallet_events_status(cfg, store)] == [
        True, True, True, True
    ]

    store.mark_failure(SOURCE, "rpc down")
    assert [s.armed for s in wallet_events_status(cfg, store)] == [
        False, False, False, False
    ]


def test_a_disabled_scan_disarms_both_rules(cfg, store):
    cfg.wallet_events.enabled = False
    events, states = evaluate(cfg, store, [], None, wallet_scan=(False, "disabled"))
    assert events == []
    from monitor.rules import RULE_TOKEN_TRANSFER

    wallet_states = [
        s for s in states if s.rule in (
            RULE_APPROVAL, RULE_POSITION_MOVED, RULE_LP_APPROVAL, RULE_TOKEN_TRANSFER
        )
    ]
    assert {s.rule for s in wallet_states} == {
        RULE_APPROVAL, RULE_POSITION_MOVED, RULE_LP_APPROVAL, RULE_TOKEN_TRANSFER
    }
    assert all("disabled" in s.reason for s in wallet_states)


# --------------------------------------------------------------------- cli
def test_the_first_scan_seeds_the_boundary_instead_of_replaying_history(monkeypatch, cfg, store):
    monkeypatch.setattr(cli, "latest_block", lambda settings: 500)
    monkeypatch.setattr(
        cli, "scan_wallet_events", lambda *a: pytest.fail("the seeding scan must not query")
    )

    approvals, moves, position_approvals, transfers, ok, reason, pending, scanned_to = (
        cli._scan_wallet_events(store, cfg, [])
    )
    assert (approvals, moves, position_approvals, transfers, ok, reason, pending, scanned_to) == (
        [], [], [], [], True, "", 0, None
    )
    seeded = 500 - cli.HEAD_MARGIN
    assert store.latest_snapshot("scan_block", source=SOURCE)["value"] == seeded


def test_the_next_scan_reads_only_what_is_new(monkeypatch, cfg, store):
    store.record_snapshot(SOURCE, "scan_block", 500, "BLOCK", utc_now())
    monkeypatch.setattr(cli, "latest_block", lambda settings: 600)
    seen = {}

    def fake_scan(_cfg, token_ids, first, head, deadline=None):
        seen["range"] = (first, head)
        return [approval()], [], []

    monkeypatch.setattr(cli, "scan_wallet_events", fake_scan)
    approvals, _, _, _, ok, _, pending, scanned_to = cli._scan_wallet_events(store, cfg, [])
    assert ok and len(approvals) == 1 and pending == 0
    # The range stops short of the head for the load-balanced endpoint.
    assert seen["range"] == (501, 600 - cli.HEAD_MARGIN)
    assert scanned_to == 600 - cli.HEAD_MARGIN
    # The boundary is not stored until the caller has delivered the events.
    assert store.latest_snapshot("scan_block", source=SOURCE)["value"] == 500
    cli._commit_wallet_scan(store, scanned_to)
    assert (
        store.latest_snapshot("scan_block", source=SOURCE)["value"]
        == 600 - cli.HEAD_MARGIN
    )


def test_a_long_gap_is_read_in_chunks_instead_of_clamped(monkeypatch, cfg, store):
    store.record_snapshot(SOURCE, "scan_block", 100, "BLOCK", utc_now())
    cfg.wallet_events.lookback_blocks = 500
    monkeypatch.setattr(cli, "latest_block", lambda settings: 2000)
    seen = []

    def fake_scan(_cfg, token_ids, first, head, deadline=None):
        seen.append((first, head))
        return [], [], []

    monkeypatch.setattr(cli, "scan_wallet_events", fake_scan)
    _, _, _, _, ok, _, pending, scanned_to = cli._scan_wallet_events(store, cfg, [])
    stop = 2000 - cli.HEAD_MARGIN
    assert ok and pending == 0 and scanned_to == stop
    cli._commit_wallet_scan(store, scanned_to)
    assert seen == [(101, 600), (601, 1100), (1101, 1600), (1601, stop)]
    assert store.latest_snapshot("scan_block", source=SOURCE)["value"] == stop
    # Nothing was clamped away, so there is no gap to report.
    marker = store.latest_snapshot("scan_gap", source=SOURCE)
    assert marker is not None and int(marker["value"]) == 0
    assert not any("not scanned" in gap for gap in gaps_from_status(store))


def test_a_backlog_past_the_per_poll_cap_is_reported_and_resumed(
    monkeypatch, capsys, cfg, store
):
    store.record_snapshot(SOURCE, "scan_block", 100, "BLOCK", utc_now())
    cfg.wallet_events.lookback_blocks = 500
    monkeypatch.setattr(cli, "latest_block", lambda settings: 2000)
    monkeypatch.setattr(cli, "MAX_CHUNKS_PER_POLL", 2)
    seen = []

    def fake_scan(_cfg, token_ids, first, head, deadline=None):
        seen.append((first, head))
        return [], [], []

    monkeypatch.setattr(cli, "scan_wallet_events", fake_scan)
    _, _, _, _, ok, _, pending, scanned_to = cli._scan_wallet_events(store, cfg, [])
    out = capsys.readouterr().out
    assert ok and seen == [(101, 600), (601, 1100)]
    assert pending == (2000 - cli.HEAD_MARGIN) - 1100
    cli._commit_wallet_scan(store, scanned_to)
    assert store.latest_snapshot("scan_block", source=SOURCE)["value"] == 1100
    assert f"{pending} block(s)" in out
    marker = store.latest_snapshot("scan_gap", source=SOURCE)
    assert marker is not None and int(marker["value"]) == pending
    assert f"{pending} block(s) not scanned" in " ".join(gaps_from_status(store))

    # The next poll starts at the first block that was left, not at the head,
    # and clearing the backlog records zero pending.
    monkeypatch.setattr(cli, "MAX_CHUNKS_PER_POLL", 10)
    _, _, _, _, ok, _, pending, scanned_to = cli._scan_wallet_events(store, cfg, [])
    cli._commit_wallet_scan(store, scanned_to)
    assert ok and pending == 0 and seen[2] == (1101, 1600)
    assert store.latest_snapshot("scan_gap", source=SOURCE)["value"] == 0
    assert not any("not scanned" in gap for gap in gaps_from_status(store))


def test_the_default_poll_cap_bounds_a_large_backlog(monkeypatch, cfg, store):
    """The unfixed cap of 30 chunks sent up to 330 log requests in one poll."""
    store.record_snapshot(SOURCE, "scan_block", 100, "BLOCK", utc_now())
    cfg.wallet_events.lookback_blocks = 500
    monkeypatch.setattr(cli, "latest_block", lambda settings: 100_000)
    seen = []

    def fake_scan(_cfg, token_ids, first, head, deadline=None):
        seen.append((first, head))
        return [], [], []

    monkeypatch.setattr(cli, "scan_wallet_events", fake_scan)
    _, _, _, _, ok, _, pending, scanned_to = cli._scan_wallet_events(store, cfg, [])
    cli._commit_wallet_scan(store, scanned_to)
    assert cli.MAX_CHUNKS_PER_POLL == 10
    assert ok and len(seen) == 10
    assert store.latest_snapshot("scan_block", source=SOURCE)["value"] == 5100
    assert pending == (100_000 - cli.HEAD_MARGIN) - 5100


def test_a_failed_chunk_keeps_what_was_read_and_resumes_at_the_unread_block(
    monkeypatch, cfg, store
):
    store.record_snapshot(SOURCE, "scan_block", 100, "BLOCK", utc_now())
    cfg.wallet_events.lookback_blocks = 500
    monkeypatch.setattr(cli, "latest_block", lambda settings: 2000)
    seen = []

    def flaky(_cfg, token_ids, first, head, deadline=None):
        seen.append((first, head))
        if first == 601:
            raise WalletEventsError("publicnode unreachable")
        return [approval()], [], []

    monkeypatch.setattr(cli, "scan_wallet_events", flaky)
    approvals, _, _, _, ok, reason, pending, scanned_to = cli._scan_wallet_events(store, cfg, [])
    assert not ok and "unreachable" in reason and pending == 0
    assert len(approvals) == 1, "what the first chunk read is still reported"
    assert scanned_to == 600
    cli._commit_wallet_scan(store, scanned_to)
    assert store.latest_snapshot("scan_block", source=SOURCE)["value"] == 600
    assert store.failures(SOURCE) == 1

    # The next poll asks for the unread chunk, not the whole range again.
    monkeypatch.setattr(
        cli, "scan_wallet_events", lambda _cfg, _ids, first, head, deadline=None: (seen.append((first, head)) or ([], [], []))
    )
    _, _, _, _, ok, _, _, _ = cli._scan_wallet_events(store, cfg, [])
    assert ok and seen[2] == (601, 1100)


def test_a_failed_scan_does_not_move_the_boundary_and_the_next_poll_retries_it(
    monkeypatch, cfg, store
):
    store.record_snapshot(SOURCE, "scan_block", 500, "BLOCK", utc_now())
    monkeypatch.setattr(cli, "latest_block", lambda settings: 600)

    def down(*_a, **_k):
        raise WalletEventsError("publicnode unreachable")

    monkeypatch.setattr(cli, "scan_wallet_events", down)
    _, _, _, _, ok, reason, _, scanned_to = cli._scan_wallet_events(store, cfg, [])
    assert not ok and "unreachable" in reason and scanned_to is None
    assert store.failures(SOURCE) == 1
    assert store.latest_snapshot("scan_block", source=SOURCE)["value"] == 500

    # Nothing was read, so the next poll asks for the same range.
    seen = []

    def fake_scan(_cfg, token_ids, first, head, deadline=None):
        seen.append((first, head))
        return [], [], []

    monkeypatch.setattr(cli, "scan_wallet_events", fake_scan)
    _, _, _, _, ok, _, _, scanned_to = cli._scan_wallet_events(store, cfg, [])
    cli._commit_wallet_scan(store, scanned_to)
    assert ok and seen == [(501, 600 - cli.HEAD_MARGIN)]


def test_an_aged_gap_stops_being_named_by_the_digest(cfg, store):
    """It stays for the next daily digest, not forever."""
    from datetime import timedelta

    from monitor.store import iso, parse_iso

    old = iso(parse_iso(utc_now()) - timedelta(hours=30))
    store.record_snapshot(SOURCE, "scan_gap", 1400, "BLOCK", old)
    assert not any("not scanned" in gap for gap in gaps_from_status(store))


def test_a_capped_scan_fails_the_run_and_is_named_in_the_digest(monkeypatch, cfg):
    """The whole path: poll log, heartbeat, and the digest's gap sentence."""
    cfg.wallet_events.lookback_blocks = 500
    monkeypatch.setattr(cli, "MAX_CHUNKS_PER_POLL", 1)
    from datetime import timedelta

    from monitor.store import iso, parse_iso

    with Store(cfg.db_path) as store:
        store.replace_snapshot(SOURCE, "scan_block", 100, "BLOCK", utc_now())
        old = iso(parse_iso(utc_now()) - timedelta(hours=25))
        store.replace_snapshot(SOURCE, "scan_gap_since", 1, "STAMP", old)

    monkeypatch.setattr(cli, "latest_block", lambda settings: 2000)
    monkeypatch.setattr(cli, "scan_wallet_events", lambda *a, **k: ([], [], []))
    monkeypatch.setattr(cli, "fetch_prices", lambda _cfg: (
        [Quote(symbol="USDT", price=1.0, observed_at=utc_now()),
         Quote(symbol="BNB", price=600.0, observed_at=utc_now())],
        [],
    ))
    monkeypatch.setattr(cli, "fetch_balances", lambda _cfg: {"USDT": 10.0})
    monkeypatch.setattr(cli, "fetch_positions", lambda _cfg: ([], []))
    monkeypatch.setattr(cli, "fetch_gas_price", lambda _cfg: 0.05)

    pinged = {}
    monkeypatch.setattr(
        cli.heartbeat,
        "ping",
        lambda failed=False: (pinged.update(failed=failed) or None),
    )

    assert cli.cmd_once(cfg) == 0
    assert pinged.get("failed") is True, "an unread range must not ping as healthy"

    with Store(cfg.db_path) as store:
        gaps = gaps_from_status(store)
    pending = (2000 - cli.HEAD_MARGIN) - 600
    assert any(
        gap.startswith(f"wallet logs ({pending} block(s) not scanned") for gap in gaps
    )


# ------------------------------------------------------------ concentration
def test_status_shows_each_positions_share_of_the_portfolio(cfg, capsys):
    cfg.venues.append(
        {"kind": "lp", "name": "pancake_v3", "pair": "CAKE/USDT", "token_id": 4391533}
    )
    with Store(cfg.db_path) as store:
        now = utc_now()
        store.record_snapshot(f"lp:{POOL}:4391533", "tick", 4391, "TICK", now)
        store.record_snapshot(f"lp:{POOL}:4391533", "in_range", 1, "BOOL", now)
        store.record_snapshot(f"lp:{POOL}:4391533", "value_usd", 400.0, "USD", now)
        store.record_snapshot("portfolio", "total_value_usd", 1000.0, "USD", now)
        store.record_snapshot("pancake_v3", "positions_complete", 1, "BOOL", now)

    assert cli.cmd_status(cfg) == 0
    out = capsys.readouterr().out
    assert "40.0% of portfolio" in out


# ------------------------------------------------------------ token transfers
def transfer_log(direction: str, amount: int, tx: str = "0xfeed", log_index: int = 7) -> dict:
    other = "0x" + "33" * 20
    sender = WALLET if direction == "out" else other
    receiver = other if direction == "out" else WALLET
    return {
        "topics": [
            TRANSFER_TOPIC,
            "0x" + sender[2:].lower().rjust(64, "0"),
            "0x" + receiver[2:].lower().rjust(64, "0"),
        ],
        "data": "0x" + format(amount, "064x"),
        "transactionHash": tx,
        "blockNumber": hex(200),
        "logIndex": hex(log_index),
    }


def test_scan_reads_tracked_token_transfers_both_ways(monkeypatch, cfg):
    def fake_logs(url, address, topics, from_block, to_block, timeout, retries=1):
        if address.lower() != cfg.tokens[1].contract.lower():
            return []
        if topics[0] != TRANSFER_TOPIC:
            return []
        if len(topics) == 2:
            return [transfer_log("out", 5 * 10**18)]
        if len(topics) == 3 and topics[1] is None:
            return [transfer_log("in", 2 * 10**18, tx="0xbeef", log_index=3)]
        return []

    monkeypatch.setattr("monitor.fetch.wallet_events.rpc.logs", fake_logs)
    approvals, moves, position_approvals, transfers = scan(cfg, [], 10, 20)

    assert (approvals, moves, position_approvals) == ([], [], [])
    assert [(t.symbol, t.direction, t.amount) for t in transfers] == [
        ("USDT", "out", 5.0),
        ("USDT", "in", 2.0),
    ]
    assert transfers[0].tx == "0xfeed" and transfers[0].log_index == 7
    assert transfers[0].from_addr.lower() == WALLET.lower()
    assert transfers[1].to_addr.lower() == WALLET.lower()


def test_an_outgoing_transfer_is_critical_and_dust_is_ignored(cfg, store):
    from monitor.fetch.wallet_events import TokenTransfer
    from monitor.rules import RULE_TOKEN_TRANSFER

    built = lambda amount, direction="out": TokenTransfer(  # noqa: E731
        symbol="USDT", direction=direction, from_addr=WALLET,
        to_addr=SPENDER, amount=amount, tx="0xabc", block=1, log_index=0,
        observed_at=utc_now(),
    )
    quotes = [Quote(symbol="USDT", price=1.0, observed_at=utc_now())]
    events, _ = evaluate(
        cfg, store, quotes, None, transfers=[built(0.5), built(5.0)]
    )
    assert [(e.rule, e.severity) for e in events] == [(RULE_TOKEN_TRANSFER, "critical")]
    assert "sent 5 USDT" in events[0].message
    assert "cannot tell whether this was your transaction" in events[0].message

    store.record_alert(
        events[0].rule, events[0].severity, events[0].message, events[0].fingerprint
    )
    again, _ = evaluate(cfg, store, quotes, None, transfers=[built(5.0)])
    assert again == [], "the same transfer is not news twice"

    incoming, _ = evaluate(
        cfg, store, quotes, None, transfers=[built(3.0, "in")]
    )
    assert [(e.rule, e.severity) for e in incoming] == [
        (RULE_TOKEN_TRANSFER, "digest")
    ]
    assert "received 3 USDT" in incoming[0].message


def test_an_outgoing_transfer_explains_a_balance_drop_once(cfg, store):
    from monitor.fetch.wallet_events import TokenTransfer
    from monitor.rules import RULE_TOKEN_TRANSFER, RULE_WALLET_BALANCE_DROP

    quotes = [Quote(symbol="USDT", price=1.0, observed_at=utc_now())]
    sent = TokenTransfer(
        symbol="USDT", direction="out", from_addr=WALLET, to_addr=SPENDER,
        amount=10.0, tx="0xabc", block=1, log_index=0, observed_at=utc_now(),
    )
    events, _ = evaluate(
        cfg, store, quotes, None,
        balances={"USDT": 90.0},
        previous_balances={"USDT": (100.0, utc_now())},
        transfers=[sent],
    )
    rules = [e.rule for e in events]
    assert RULE_TOKEN_TRANSFER in rules
    assert RULE_WALLET_BALANCE_DROP not in rules
