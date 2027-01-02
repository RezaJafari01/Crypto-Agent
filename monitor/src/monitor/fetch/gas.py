"""Gas price on the chain the positions are on, expressed as the cost of one transaction.

One read: `eth_gasPrice` over the same public BSC endpoint the positions use. The
gas price comes back in wei; the cost in dollars needs the chain's own token
priced, so the caller passes the BNB quote it already fetched. A missing gas
price is reported unavailable, never filled with a default.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..config import Config
from . import rpc

SOURCE = "bsc_gas"
DEFAULT_GAS_UNITS = 150_000      # one swap on a v3 pool, including the approval-free path
DEFAULT_AMOUNT_USD = 100.0       # what a routine transaction would involve, until config says
WEI_PER_GWEI = 1e9       # for turning the node's wei answer into gwei
GWEI_PER_TOKEN = 1e-9    # ...and a gwei price into the chain's own token


class GasFetchError(Exception):
    """Raised when the gas price could not be read. Callers report it, never guess."""


@dataclass
class GasRead:
    chain: str
    gwei: float
    gas_units: int
    amount_usd: float
    token_price: float           # price of the chain's gas token, from this run's quotes
    observed_at: str
    token_symbol: str = "BNB"
    price_source: str = "defillama"

    @property
    def cost_usd(self) -> float:
        return self.gas_units * self.gwei * GWEI_PER_TOKEN * self.token_price

    @property
    def share(self) -> float:
        """The transaction's cost as a fraction of the amount involved."""
        return self.cost_usd / self.amount_usd if self.amount_usd > 0 else 0.0


def settings(cfg: Config) -> tuple[str, int, float]:
    """(chain, gas units, amount in dollars) from config, with defaults for the last two."""
    raw = cfg.gas or {}
    chain = str(raw.get("chain") or cfg.wallet.chain).lower()
    units = int(raw.get("gas_units") or DEFAULT_GAS_UNITS)
    amount = float(raw.get("amount_usd") or DEFAULT_AMOUNT_USD)
    return chain, units, amount


def fetch_gas_price(cfg: Config) -> float:
    """This moment's gas price in gwei. Raises GasFetchError if the node does not answer."""
    chain, _, _ = settings(cfg)
    if chain != "bsc":
        raise GasFetchError(f"gas for chain '{chain}' is not wired yet; only bsc is read")
    timeout = float(cfg.price_source["timeout_seconds"])
    retries = int(cfg.price_source["retries"])
    try:
        raw = rpc.call(rpc.endpoints(cfg), "eth_gasPrice", [], timeout, retries)
        wei = int(raw, 16)
    except (rpc.RpcError, ValueError) as exc:
        raise GasFetchError(str(exc)) from None
    if wei <= 0:
        raise GasFetchError(f"the node returned a gas price of {wei} wei")
    return wei / WEI_PER_GWEI


def gas_read(
    cfg: Config,
    gwei: float,
    observed_at: str,
    token_price: float | None,
    token_symbol: str = "BNB",
    price_source: str = "defillama",
) -> GasRead:
    """One transaction's cost, or a raised error when the gas token cannot be priced."""
    chain, units, amount = settings(cfg)
    if token_price is None or token_price <= 0:
        raise GasFetchError(f"no {chain} gas-token price this run, so the cost is unknown")
    return GasRead(
        chain=chain,
        gwei=gwei,
        gas_units=units,
        amount_usd=amount,
        token_price=token_price,
        observed_at=observed_at,
        token_symbol=token_symbol,
        price_source=price_source,
    )
