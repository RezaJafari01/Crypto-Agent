"""Read-only PancakeSwap v3 LP positions on BNB Smart Chain.

Every call here is an eth_call: positions(), ownerOf(), getPool(), slot0(),
ticks() and the pool's two fee-growth globals. No key, no signature, no
transaction — the program cannot move or approve anything.

Two numbers matter and neither is in the position record:

* Token amounts, from the position's liquidity against the pool's current
  sqrt price (the NFT stores liquidity, not amounts).
* Uncollected fees, from fee growth inside the position's band. tokensOwed is
  only written when something else touches the position, so a position that
  has quietly earned fees usually shows zero there.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..config import Config
from ..store import utc_now
from . import rpc

NFPM = "0x46A15B0b27311cedF172AB29E4f4766fbE7F4364"      # nonfungible position manager
FACTORY = "0x0BFbCF9fa4f9C56B0F40a671Ad40E0805A091865"   # PancakeSwap v3 factory

SEL_POSITIONS = "0x99fbab88"      # positions(uint256)
SEL_OWNER_OF = "0x6352211e"       # ownerOf(uint256)
SEL_GET_POOL = "0x1698ee82"       # getPool(address,address,uint24)
SEL_SLOT0 = "0x3850c7bd"          # slot0()
SEL_TICKS = "0xf30dba93"          # ticks(int24)
SEL_FEE_GROWTH_0 = "0xf3058399"   # feeGrowthGlobal0X128()
SEL_FEE_GROWTH_1 = "0x46141319"   # feeGrowthGlobal1X128()
SEL_DECIMALS = "0x313ce567"       # decimals()

MASK = (1 << 256) - 1
Q128 = 1 << 128


class LPFetchError(Exception):
    """Raised when no position could be read. Callers report it, never guess."""


def short_id(token_id: int) -> str:
    """Last four digits only: these lines end up in a public Actions log.

    The address mask keeps a head and a tail, but a seven-digit id is too
    short for that: head and tail would show almost all of it.
    """
    return f"…{token_id % 10000:04d}"


@dataclass
class Position:
    token_id: int
    pair: str
    pool: str
    fee: int
    symbol0: str | None
    symbol1: str | None
    tick_lower: int
    tick_upper: int
    tick: int
    liquidity: int
    amount0: float
    amount1: float
    fees0: float
    fees1: float
    observed_at: str
    held_by: str | None = None         # set when a contract holds the NFT, e.g. a farm
    value_usd: float | None = None
    fees_usd: float | None = None
    was_in_range: bool | None = None   # filled from the last stored read
    prior_edge_zone: int | None = None  # ditto, for the near-edge warning

    @property
    def in_range(self) -> bool:
        return self.tick_lower <= self.tick < self.tick_upper


def band_distance(tick: int, tick_lower: int, tick_upper: int) -> tuple[float, float]:
    """How far the price is from each band edge, as fractions of the price now.

    Measured the way a pool's position page shows it: 0.05 for the lower edge
    means the price would have to fall 5% to reach it. Negative means the price
    is already past that edge. The pair price is token1 per token0, the same
    convention the pool-price rule reads ticks with.
    """
    return 1 - 1.0001 ** (tick_lower - tick), 1.0001 ** (tick_upper - tick) - 1


def band_zone(tick: int, tick_lower: int, tick_upper: int, warn_fraction: float) -> int:
    """-1 inside the lower warning window, 1 inside the upper one, 0 otherwise.

    Outside the band is always 0: the crossing rule owns that state, and a
    warning about an edge already passed would only repeat it.
    """
    if warn_fraction <= 0 or not tick_lower <= tick < tick_upper:
        return 0
    lower, upper = band_distance(tick, tick_lower, tick_upper)
    if lower <= warn_fraction and lower <= upper:
        return -1
    if upper <= warn_fraction:
        return 1
    return 0


# ---------------------------------------------------------------- maths
def _word(value: int) -> str:
    return format(value & MASK, "064x")


def _uint(raw: str, index: int) -> int:
    return int(raw[index * 64:(index + 1) * 64], 16)


def _int24(raw: str, index: int) -> int:
    value = _uint(raw, index) & 0xFFFFFF
    return value - (1 << 24) if value >= (1 << 23) else value


def _address(raw: str, index: int) -> str:
    return "0x" + raw[index * 64 + 24:(index + 1) * 64]


def _sqrt_at(tick: int) -> float:
    return 1.0001 ** (tick / 2)


def amounts_from_liquidity(
    liquidity: int,
    tick: int,
    tick_lower: int,
    tick_upper: int,
    sqrt_price: float | None = None,
) -> tuple[float, float]:
    """Raw token amounts the position holds at the pool's current price."""
    if liquidity <= 0:
        return 0.0, 0.0
    sqrt_p = sqrt_price if sqrt_price and sqrt_price > 0 else _sqrt_at(tick)
    sqrt_l, sqrt_u = _sqrt_at(tick_lower), _sqrt_at(tick_upper)
    if tick < tick_lower:
        return liquidity * (1 / sqrt_l - 1 / sqrt_u), 0.0
    if tick >= tick_upper:
        return 0.0, liquidity * (sqrt_u - sqrt_l)
    return liquidity * (1 / sqrt_p - 1 / sqrt_u), liquidity * (sqrt_p - sqrt_l)


def fee_growth_inside(
    global_x128: int,
    outside_lower: int,
    outside_upper: int,
    tick: int,
    tick_lower: int,
    tick_upper: int,
) -> int:
    """Fee growth per unit of liquidity that accrued inside [lower, upper).

    All three inputs are modulo 2**256 accumulators, so the subtraction wraps.
    """
    below = (global_x128 - outside_lower) & MASK if tick < tick_lower else outside_lower
    above = (global_x128 - outside_upper) & MASK if tick >= tick_upper else outside_upper
    return (global_x128 - below - above) & MASK


def fees_owed(liquidity: int, inside_x128: int, inside_last_x128: int) -> float:
    """Tokens earned since the position was last touched."""
    delta = (inside_x128 - inside_last_x128) & MASK
    if delta >= (1 << 255):        # wrapped: nothing observable, not a huge number
        return 0.0
    return liquidity * delta / Q128


# ---------------------------------------------------------------- reads
def _symbols(cfg: Config) -> dict[str, str]:
    return {t.contract.lower(): t.symbol for t in cfg.tokens if t.contract}


def _tick_outside(urls: list[str], pool: str, tick: int, timeout: float, retries: int) -> tuple[int, int]:
    raw = rpc.call(
        urls, "eth_call", [{"to": pool, "data": SEL_TICKS + _word(tick)}, "latest"], timeout, retries
    )[2:]
    return _uint(raw, 2), _uint(raw, 3)


def _read_position(cfg: Config, venue: dict, symbols: dict[str, str], urls: list[str],
                   timeout: float, retries: int) -> Position:
    token_id = int(venue["token_id"])
    call = lambda to, data: rpc.call(  # noqa: E731 - one-liner keeps the reads readable
        urls, "eth_call", [{"to": to, "data": data}, "latest"], timeout, retries
    )

    # config.yaml names the positions, so a different owner is information, not an
    # error: positions staked in a farm are held by the farm, not by the wallet.
    owner = "0x" + call(NFPM, SEL_OWNER_OF + _word(token_id))[2 + 24:]  # 0x + 32-byte word
    held_by = None if owner.lower() == cfg.wallet.address.lower() else owner

    raw = call(NFPM, SEL_POSITIONS + _word(token_id))[2:]
    token0, token1 = _address(raw, 2), _address(raw, 3)
    fee, lower, upper = _uint(raw, 4), _int24(raw, 5), _int24(raw, 6)
    liquidity = _uint(raw, 7)
    growth_last0, growth_last1 = _uint(raw, 8), _uint(raw, 9)

    pool = "0x" + call(
        FACTORY, SEL_GET_POOL + _word(int(token0, 16)) + _word(int(token1, 16)) + _word(fee)
    )[2:][-40:]

    slot0 = call(pool, SEL_SLOT0)[2:]
    sqrt_price_x96, tick = _uint(slot0, 0), _int24(slot0, 1)
    global0 = int(call(pool, SEL_FEE_GROWTH_0), 16)
    global1 = int(call(pool, SEL_FEE_GROWTH_1), 16)
    out_low0, out_low1 = _tick_outside(urls, pool, lower, timeout, retries)
    out_high0, out_high1 = _tick_outside(urls, pool, upper, timeout, retries)

    inside0 = fee_growth_inside(global0, out_low0, out_high0, tick, lower, upper)
    inside1 = fee_growth_inside(global1, out_low1, out_high1, tick, lower, upper)

    # Liquidity is in raw units, so amounts and fees come back in raw units too.
    decimals0 = _uint(call(token0, SEL_DECIMALS)[2:], 0)
    decimals1 = _uint(call(token1, SEL_DECIMALS)[2:], 0)
    raw_amount0, raw_amount1 = amounts_from_liquidity(
        liquidity, tick, lower, upper, sqrt_price_x96 / (1 << 96)
    )

    return Position(
        token_id=token_id,
        pair=str(venue.get("pair") or f"{symbols.get(token0, '?')}/{symbols.get(token1, '?')}"),
        pool=pool,
        fee=fee,
        symbol0=symbols.get(token0),
        symbol1=symbols.get(token1),
        tick_lower=lower,
        tick_upper=upper,
        tick=tick,
        liquidity=liquidity,
        amount0=raw_amount0 / 10**decimals0,
        amount1=raw_amount1 / 10**decimals1,
        fees0=fees_owed(liquidity, inside0, growth_last0) / 10**decimals0,
        fees1=fees_owed(liquidity, inside1, growth_last1) / 10**decimals1,
        observed_at=utc_now(),
        held_by=held_by,
    )


def fetch_positions(cfg: Config) -> tuple[list[Position], list[str]]:
    """Return (positions, issues). Raises LPFetchError only if nothing could be read."""
    urls = rpc.endpoints(cfg)
    timeout = float(cfg.price_source["timeout_seconds"])
    retries = int(cfg.price_source["retries"])
    symbols = _symbols(cfg)

    venues = [v for v in cfg.venues if str(v.get("kind", "")).lower() == "lp"]
    positions: list[Position] = []
    issues: list[str] = []

    for venue in venues:
        try:
            positions.append(_read_position(cfg, venue, symbols, urls, timeout, retries))
        except rpc.RpcError as exc:
            issues.append(f"#{short_id(int(venue['token_id']))} unavailable as of {utc_now()}: {exc}")
        except LPFetchError as exc:
            issues.append(str(exc))

    if venues and not positions:
        raise LPFetchError("; ".join(issues) or "no lp position could be read")
    return positions, issues


def apply_prices(positions: list[Position], quotes: list) -> list[str]:
    """Set value_usd and fees_usd. A token without a price leaves the position unvalued."""
    by_symbol = {q.symbol: q for q in quotes}
    issues: list[str] = []

    for pos in positions:
        quote0 = by_symbol.get(pos.symbol0) if pos.symbol0 else None
        quote1 = by_symbol.get(pos.symbol1) if pos.symbol1 else None
        if quote0 is None or quote1 is None:
            missing = []
            if pos.symbol0 is None:
                missing.append("token0 not in config tokens")
            elif quote0 is None:
                missing.append(f"no USD price for {pos.symbol0}")
            if pos.symbol1 is None:
                missing.append("token1 not in config tokens")
            elif quote1 is None:
                missing.append(f"no USD price for {pos.symbol1}")
            issues.append(f"#{short_id(pos.token_id)} not valued: " + ", ".join(missing))
            continue  # value_usd stays None: no zero, no guess
        pos.value_usd = pos.amount0 * quote0.price + pos.amount1 * quote1.price
        pos.fees_usd = pos.fees0 * quote0.price + pos.fees1 * quote1.price

    return issues
