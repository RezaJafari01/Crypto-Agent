"""The wallet fast lane: approvals and transfers over a websocket, between polls.

The 30-minute poll reads the wallet's log range with eth_getLogs. This lane
asks a node for those same logs as they arrive and wakes the poll when one
shows up, so an approval or a transfer is read at the next poll run instead of
at the next tick. The poll still owns the alert rules, the cooldowns and the
state database: nothing here sends a Telegram message.

The subscriptions cover what ``wallet_events.scan`` reads: a token approval
where the wallet is the owner, a token transfer to or from the wallet, an
approval on the position NFT, an operator approval for every position NFT, and
a transfer of a configured position token. A ``newHeads`` subscription runs
beside them. It proves the socket is alive and tells the lane when a new block
has reached the poll's scan head margin, so the poll it wakes actually reads
the event.

Why newHeads: a wallet can go days without an approval or a transfer, so "no
wallet event" cannot mean "the stream is broken". A new block arrives every
few seconds, so a socket that sends neither a new block nor a wallet event for
the silence window really is silent.
"""

from __future__ import annotations

from ..config import Config
from .wallet_events import (
    APPROVAL_FOR_ALL_TOPIC,
    APPROVAL_TOPIC,
    HEAD_MARGIN,
    NFPM,
    TRANSFER_TOPIC,
    _owner_word,
    _topic_address,
    _word,
)

# How long the lane waits for a new block after a wallet event before it wakes
# the poll anyway. A node that stops sending newHeads still gets the event
# looked at instead of waiting for the silence rule.
HEAD_FALLBACK_SECONDS = 90.0


def position_ids(cfg: Config) -> list[int]:
    """Every configured lp position id, sorted, for the position-transfer filter."""
    return sorted(
        {
            int(venue["token_id"])
            for venue in cfg.venues
            if str(venue.get("kind", "")).lower() == "lp" and venue.get("token_id")
        }
    )


def token_contracts(cfg: Config) -> list[str]:
    """The tracked token contracts the approval and transfer watch reads."""
    return [str(token.contract) for token in cfg.tokens if token.contract]


def filters(cfg: Config) -> list[list]:
    """eth_subscribe params for the wallet's approvals and transfers.

    Empty when wallet history is off or the wallet address is not configured:
    a lane cannot filter for an owner it does not have. The newHeads
    subscription is added by the stream loop, beside these.
    """
    if not cfg.wallet_events.enabled or not cfg.wallet.configured:
        return []
    owner = _owner_word(cfg.wallet.address)
    contracts = token_contracts(cfg)
    params: list[list] = []
    if contracts:
        params.append(
            ["logs", {"address": contracts, "topics": [APPROVAL_TOPIC, owner]}]
        )
        params.append(
            ["logs", {"address": contracts, "topics": [TRANSFER_TOPIC, owner]}]
        )
        params.append(
            ["logs", {"address": contracts, "topics": [TRANSFER_TOPIC, None, owner]}]
        )
    params.append(
        ["logs", {"address": [NFPM], "topics": [APPROVAL_TOPIC, owner]}]
    )
    params.append(
        ["logs", {"address": [NFPM], "topics": [APPROVAL_FOR_ALL_TOPIC, owner]}]
    )
    for token_id in position_ids(cfg):
        params.append(
            [
                "logs",
                {
                    "address": [NFPM],
                    "topics": [
                        TRANSFER_TOPIC,
                        None,
                        None,
                        "0x" + _word(token_id),
                    ],
                },
            ]
        )
    return params


def header_number(result) -> int | None:
    """The block number of a newHeads push, or None for any log or bad shape."""
    if not isinstance(result, dict) or "topics" in result or "number" not in result:
        return None
    try:
        return int(str(result["number"]), 16)
    except (TypeError, ValueError):
        return None


def classify(log: dict, cfg: Config) -> str | None:
    """Name the wallet event a log carries, or None when it is none of ours.

    The subscription filters already restrict what the node pushes. This check
    repeats the ownership and token-id rules so a node that ignores a filter,
    or a provider that pushes an extra log, cannot wake the poll or be counted
    as a wallet event.
    """
    if not isinstance(log, dict) or not cfg.wallet.configured:
        return None
    address = str(log.get("address") or "").lower()
    topics = log.get("topics") or []
    if not topics:
        return None
    topic0 = str(topics[0] or "").lower()
    owner = cfg.wallet.address.lower()
    contracts = {contract.lower() for contract in token_contracts(cfg)}
    if address == NFPM.lower():
        if (
            topic0 == APPROVAL_TOPIC
            and len(topics) >= 4
            and _topic_address(topics[1]).lower() == owner
        ):
            return "position approval"
        if (
            topic0 == APPROVAL_FOR_ALL_TOPIC
            and len(topics) >= 3
            and _topic_address(topics[1]).lower() == owner
        ):
            return "operator approval"
        if topic0 == TRANSFER_TOPIC and len(topics) >= 4:
            try:
                token_id = int(str(topics[3]), 16)
            except (TypeError, ValueError):
                return None
            return "position transfer" if token_id in position_ids(cfg) else None
        return None
    if address in contracts:
        if (
            topic0 == APPROVAL_TOPIC
            and len(topics) >= 3
            and _topic_address(topics[1]).lower() == owner
        ):
            return "token approval"
        if topic0 == TRANSFER_TOPIC and len(topics) >= 3:
            sender = _topic_address(topics[1]).lower()
            receiver = _topic_address(topics[2]).lower()
            if sender == receiver:
                return None        # a self-transfer is not a movement in or out
            if sender == owner:
                return "token transfer out"
            if receiver == owner:
                return "token transfer in"
    return None


class WalletTrigger:
    """Decides when a wallet event should wake the poll.

    Pure decision state: the socket loop owns the network, this owns the rule.
    An event at block N stays pending until the chain head reaches N +
    HEAD_MARGIN, the same stop-short the poll's own scan uses. Without that
    wait the woken poll could scan a range that ends before the event's block
    and the approval would wait for the next 30-minute poll. When no head
    arrives, the wake goes out after HEAD_FALLBACK_SECONDS.
    """

    def __init__(
        self,
        margin: int = HEAD_MARGIN,
        fallback_seconds: float = HEAD_FALLBACK_SECONDS,
    ):
        self.margin = margin
        self.fallback_seconds = fallback_seconds
        self.pending_block: int | None = None
        self.pending_since: float | None = None
        self.head: int | None = None

    def on_wallet(self, log: dict, now: float) -> None:
        try:
            block = int(str(log.get("blockNumber") or ""), 16)
        except (AttributeError, TypeError, ValueError):
            return
        if self.pending_block is None or block > self.pending_block:
            self.pending_block = block
        if self.pending_since is None:
            self.pending_since = now

    def on_head(self, number: int, now: float) -> None:
        if self.head is None or number > self.head:
            self.head = number

    def ready(self, now: float | None = None) -> bool:
        if self.pending_block is None:
            return False
        if (
            self.head is not None
            and self.head >= self.pending_block + self.margin
        ):
            return True
        if now is not None and self.pending_since is not None:
            return now - self.pending_since >= self.fallback_seconds
        return False

    def clear(self) -> None:
        self.pending_block = None
        self.pending_since = None
