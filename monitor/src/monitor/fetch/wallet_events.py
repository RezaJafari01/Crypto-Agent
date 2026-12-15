"""The wallet's own token approvals and the ownership of its tracked positions.

Two kinds of history, both read with eth_getLogs:

* an approval on one of the token contracts in config.yaml, where the owner is
  the wallet. Every configured contract is queried separately because public
  endpoints refuse a network-wide scan; a token outside that list is therefore
  not watched, and the module does not imply otherwise.
* a transfer of a position token the program already reads, so a position that
  leaves the address it was last seen under is visible.

History is not action: nothing here signs, approves or moves anything. The
block range starts where the previous scan stopped, so a poll reads only what
is new, and the first scan seeds the boundary instead of replaying old history
as if it had just happened.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..config import Config
from ..store import utc_now
from . import rpc
from .lp import short_id

SOURCE = "wallet_events"
NFPM = "0x46A15B0b27311cedF172AB29E4f4766fbE7F4364"      # nonfungible position manager
APPROVAL_TOPIC = "0x8c5be1e5ebec7d5bd14f71427d1e84f3dd0314c0f7b2291e5b200ac8c7c3b925"
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
UNLIMITED = 1 << 255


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


def _word(value: int) -> str:
    return format(value, "064x")


def _owner_word(address: str) -> str:
    return "0x" + address[2:].lower().rjust(64, "0")


def _topic_address(topic: str) -> str:
    return "0x" + topic[-40:]


def latest_block(settings) -> int:
    """The chain head this scan runs up to, as a number rather than a hex string."""
    url = settings.rpc_url
    timeout = float(settings.timeout_seconds)
    retries = int(settings.retries)
    raw = rpc.call(url, "eth_blockNumber", [], timeout, retries)
    return int(raw, 16)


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
        block=int(str(row.get("blockNumber") or "0x0"), 16),
        observed_at=observed_at,
    )


def _move(token_id: int, row: dict, observed_at: str) -> PositionMove:
    topics = row.get("topics") or []
    return PositionMove(
        token_id=token_id,
        from_addr=_topic_address(topics[1]) if len(topics) > 1 else "unknown",
        to_addr=_topic_address(topics[2]) if len(topics) > 2 else "unknown",
        tx=str(row.get("transactionHash") or ""),
        block=int(str(row.get("blockNumber") or "0x0"), 16),
        observed_at=observed_at,
    )


def scan(
    cfg: Config, token_ids: list[int], from_block: int, to_block: int
) -> tuple[list[Approval], list[PositionMove]]:
    """Read approvals and position transfers in one block range.

    Any contract that does not answer fails the whole scan: a partial answer
    would let the program report "no new approvals" when it simply did not ask
    every token it promised to ask.
    """
    settings = cfg.wallet_events
    if not cfg.wallet.configured:
        raise WalletEventsError("wallet has no valid bsc address in config.yaml")

    url = settings.rpc_url
    timeout = float(settings.timeout_seconds)
    retries = int(settings.retries)
    owner = _owner_word(cfg.wallet.address)
    observed_at = utc_now()
    issues: list[str] = []
    approvals: list[Approval] = []
    moves: list[PositionMove] = []

    for token in cfg.tokens:
        if not token.contract:
            continue
        try:
            rows = rpc.logs(
                url,
                token.contract,
                [APPROVAL_TOPIC, owner],
                from_block,
                to_block,
                timeout,
                retries,
            )
        except rpc.RpcError as exc:
            issues.append(f"{token.symbol}: {exc}")
            continue
        approvals.extend(_approval(token, row, observed_at) for row in rows)

    for token_id in token_ids:
        try:
            rows = rpc.logs(
                url,
                NFPM,
                [TRANSFER_TOPIC, None, None, "0x" + _word(token_id)],
                from_block,
                to_block,
                timeout,
                retries,
            )
        except rpc.RpcError as exc:
            issues.append(f"#{short_id(token_id)}: {exc}")
            continue
        moves.extend(_move(token_id, row, observed_at) for row in rows)

    if issues:
        raise WalletEventsError("; ".join(issues))
    return approvals, moves
