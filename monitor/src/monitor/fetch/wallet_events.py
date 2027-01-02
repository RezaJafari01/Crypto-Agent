"""The wallet's own token approvals, token transfers and position ownership.

Three kinds of history, all read with eth_getLogs:

* an approval on one of the token contracts in config.yaml, where the owner is
  the wallet. Every configured contract is queried separately because public
  endpoints refuse a network-wide scan; a token outside that list is therefore
  not watched, and the module does not imply otherwise.
* a transfer of a tracked token to or from the wallet, from the same contracts.
* a transfer of a position token the program already reads, so a position that
  leaves the address it was last seen under is visible.

History is not action: nothing here signs, approves or moves anything. The
block range starts where the previous scan stopped, so a poll reads only what
is new, and the first scan seeds the boundary instead of replaying old history
as if it had just happened.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from ..config import Config
from ..store import utc_now
from . import rpc
from .lp import short_id

SOURCE = "wallet_events"
NFPM = "0x46A15B0b27311cedF172AB29E4f4766fbE7F4364"      # nonfungible position manager
APPROVAL_TOPIC = "0x8c5be1e5ebec7d5bd14f71427d1e84f3dd0314c0f7b2291e5b200ac8c7c3b925"
APPROVAL_FOR_ALL_TOPIC = "0x17307eab39ab6107e8899845ad3d59bd9653f200f220920489ca2b5937696c31"
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
UNLIMITED = 1 << 255
# The configured log endpoint is load balanced, so a head read from one node
# can be ahead of the next. Every scan stops short of the head by this many
# blocks (about 48 seconds of BSC blocks) so its range is one the node
# answering the log query has already seen. The wallet fast lane uses the same
# margin before it wakes the poll, so the poll's scan reaches the event.
HEAD_MARGIN = 64


class WalletEventsError(Exception):
    """A scan that did not cover every contract it named. Callers report it."""


@dataclass
class Approval:
    symbol: str
    spender: str
    amount: float | None      # tokens, when the log carries a readable value
    unlimited: bool
    tx: str
    block: int
    observed_at: str


@dataclass
class PositionMove:
    token_id: int
    from_addr: str
    to_addr: str
    tx: str
    block: int
    observed_at: str


@dataclass
class PositionApproval:
    kind: str                # "token" (one NFT) or "operator" (all NFTs)
    token_id: int | None     # None for an operator approval
    operator: str
    approved: bool
    tx: str
    block: int
    observed_at: str


@dataclass
class TokenTransfer:
    symbol: str
    direction: str           # "out" (wallet is the sender) or "in"
    from_addr: str
    to_addr: str
    amount: float
    tx: str
    block: int
    log_index: int
    observed_at: str


def _word(value: int) -> str:
    return format(value, "064x")


def _owner_word(address: str) -> str:
    return "0x" + address[2:].lower().rjust(64, "0")


def _topic_address(topic: str) -> str:
    return "0x" + topic[-40:]


def endpoints(settings) -> list[str]:
    """The log-serving endpoints in order, with the configured URL first."""
    configured = [
        str(url).strip()
        for url in (getattr(settings, "rpc_urls", ()) or ())
        if str(url).strip()
    ]
    if configured:
        return configured
    return [settings.rpc_url]


def latest_block(settings) -> int:
    """The chain head this scan runs up to, as a number rather than a hex string."""
    urls = endpoints(settings)
    timeout = float(settings.timeout_seconds)
    retries = int(settings.retries)
    raw = rpc.call(urls, "eth_blockNumber", [], timeout, retries)
    return int(raw, 16)


def _block(row: dict) -> int:
    return int(str(row.get("blockNumber") or "0x0"), 16)


def _approval(token, row: dict, observed_at: str) -> Approval:
    topics = row.get("topics") or []
    data = str(row.get("data") or "")
    raw = int(data, 16) if data.startswith("0x") and len(data) > 2 else None
    return Approval(
        symbol=token.symbol,
        spender=_topic_address(topics[2]) if len(topics) > 2 else "unknown",
        amount=None if raw is None else raw / 10 ** token.decimals,
        unlimited=raw is not None and raw >= UNLIMITED,
        tx=str(row.get("transactionHash") or ""),
        block=_block(row),
        observed_at=observed_at,
    )


def _move(token_id: int, row: dict, observed_at: str) -> PositionMove:
    topics = row.get("topics") or []
    return PositionMove(
        token_id=token_id,
        from_addr=_topic_address(topics[1]) if len(topics) > 1 else "unknown",
        to_addr=_topic_address(topics[2]) if len(topics) > 2 else "unknown",
        tx=str(row.get("transactionHash") or ""),
        block=_block(row),
        observed_at=observed_at,
    )


def _hex(value: object, default: int = 0) -> int:
    try:
        return int(str(value), 16)
    except (TypeError, ValueError):
        return default


def _transfer(
    token, row: dict, direction: str, observed_at: str
) -> TokenTransfer | None:
    """Decode one ERC-20 Transfer log, or None when its shape is not one."""
    topics = row.get("topics") or []
    if len(topics) < 3:
        return None
    data = str(row.get("data") or "")
    try:
        raw = int(data, 16) if data.startswith("0x") and len(data) > 2 else 0
    except ValueError:
        return None
    from_addr = _topic_address(topics[1])
    to_addr = _topic_address(topics[2])
    # A wallet-to-wallet transfer leaves the balance unchanged and would match
    # both the out and the in query, so it is not a transfer leaving or entering.
    if from_addr.lower() == to_addr.lower():
        return None
    return TokenTransfer(
        symbol=token.symbol,
        direction=direction,
        from_addr=from_addr,
        to_addr=to_addr,
        amount=raw / 10 ** token.decimals,
        tx=str(row.get("transactionHash") or ""),
        block=_block(row),
        log_index=_hex(row.get("logIndex")),
        observed_at=observed_at,
    )


def _approved_flag(row: dict) -> bool:
    data = str(row.get("data") or "").strip()
    if data in ("", "0x"):
        return False
    try:
        return int(data, 16) != 0
    except ValueError:
        return True   # a malformed approval log is treated as an active permission


def _left(deadline: float | None) -> tuple[float | None, int | None]:
    """Remaining time for one rpc call, and retries allowed inside it."""
    if deadline is None:
        return None, None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise WalletEventsError("scan deadline reached before the range was read")
    return remaining, (1 if remaining > 10 else 0)


def _logs(
    urls: list[str], address: str, topics: list, from_block: int, to_block: int,
    timeout: float, retries: int, deadline: float | None,
) -> list:
    """One eth_getLogs call whose timeout and retry count fit the scan deadline."""
    left, calls = _left(deadline)
    return rpc.logs(
        urls, address, topics, from_block, to_block,
        timeout if left is None else min(timeout, left),
        retries if calls is None else min(retries, calls),
    )


def scan(
    cfg: Config,
    token_ids: list[int],
    from_block: int,
    to_block: int,
    deadline: float | None = None,
) -> tuple[list[Approval], list[PositionMove], list[PositionApproval], list[TokenTransfer]]:
    """Read approvals, position transfers, position approvals and token transfers.

    Any contract that does not answer fails the whole scan: a partial answer
    would let the program report "no new approvals" when it simply did not ask
    every token it promised to ask.
    """
    settings = cfg.wallet_events
    if not cfg.wallet.configured:
        raise WalletEventsError("wallet has no valid bsc address in config.yaml")

    urls = endpoints(settings)
    timeout = float(settings.timeout_seconds)
    retries = int(settings.retries)
    owner = _owner_word(cfg.wallet.address)
    observed_at = utc_now()
    issues: list[str] = []
    approvals: list[Approval] = []
    moves: list[PositionMove] = []
    position_approvals: list[PositionApproval] = []
    transfers: list[TokenTransfer] = []

    for token in cfg.tokens:
        if not token.contract:
            continue
        try:
            rows = _logs(
                urls, token.contract, [APPROVAL_TOPIC, owner],
                from_block, to_block, timeout, retries, deadline,
            )
        except rpc.RpcError as exc:
            issues.append(f"{token.symbol}: {exc}")
            continue
        approvals.extend(_approval(token, row, observed_at) for row in rows)

        # Transfers to and from the wallet on this same tracked contract. One
        # query each way, because topic position says which side is the wallet.
        for direction, topics in (
            ("out", [TRANSFER_TOPIC, owner]),
            ("in", [TRANSFER_TOPIC, None, owner]),
        ):
            try:
                rows = _logs(
                    urls, token.contract, topics,
                    from_block, to_block, timeout, retries, deadline,
                )
            except rpc.RpcError as exc:
                issues.append(f"{token.symbol} transfers: {exc}")
                continue
            for row in rows:
                decoded = _transfer(token, row, direction, observed_at)
                if decoded is not None:
                    transfers.append(decoded)

    # A single position approval on the position manager, where the wallet owns
    # the NFT. ERC-721 Approval uses the same signature topic as ERC-20 Approval,
    # but carries the token id as the fourth topic instead of a value in data.
    try:
        rows = _logs(
            urls, NFPM, [APPROVAL_TOPIC, owner],
            from_block, to_block, timeout, retries, deadline,
        )
    except rpc.RpcError as exc:
        issues.append(f"position approvals: {exc}")
    else:
        for row in rows:
            topics = row.get("topics") or []
            if len(topics) < 4:
                continue
            position_approvals.append(
                PositionApproval(
                    kind="token",
                    token_id=int(topics[3], 16),
                    operator=_topic_address(topics[2]),
                    approved=True,
                    tx=str(row.get("transactionHash") or ""),
                    block=_block(row),
                    observed_at=observed_at,
                )
            )

    # ApprovalForAll lets one operator move every position NFT the wallet owns.
    try:
        rows = _logs(
            urls, NFPM, [APPROVAL_FOR_ALL_TOPIC, owner],
            from_block, to_block, timeout, retries, deadline,
        )
    except rpc.RpcError as exc:
        issues.append(f"position operator approvals: {exc}")
    else:
        for row in rows:
            topics = row.get("topics") or []
            if len(topics) < 3:
                continue
            position_approvals.append(
                PositionApproval(
                    kind="operator",
                    token_id=None,
                    operator=_topic_address(topics[2]),
                    approved=_approved_flag(row),
                    tx=str(row.get("transactionHash") or ""),
                    block=_block(row),
                    observed_at=observed_at,
                )
            )

    for token_id in token_ids:
        try:
            rows = _logs(
                urls, NFPM, [TRANSFER_TOPIC, None, None, "0x" + _word(token_id)],
                from_block, to_block, timeout, retries, deadline,
            )
        except rpc.RpcError as exc:
            issues.append(f"#{short_id(token_id)}: {exc}")
            continue
        moves.extend(_move(token_id, row, observed_at) for row in rows)

    if issues:
        raise WalletEventsError("; ".join(issues))
    return approvals, moves, position_approvals, transfers
