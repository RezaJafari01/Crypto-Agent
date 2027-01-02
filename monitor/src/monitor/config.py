"""Load and validate config. Fail loudly; never fill a gap with a guess."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml
from dotenv import load_dotenv

PKG_DIR = Path(__file__).resolve().parent      # monitor/src/monitor
MONITOR_DIR = PKG_DIR.parents[1]               # monitor/
DEFAULT_CONFIG_PATH = MONITOR_DIR / "config.yaml"
DEFAULT_DB_PATH = MONITOR_DIR / "data" / "monitor.db"
ENV_PATH = MONITOR_DIR / ".env"

ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
# Two settings identify what is watched, so a public repository cannot hold them:
# the wallet address and the position token ids. Each comes from the environment
# (monitor/.env locally, a repository secret in GitHub Actions) and fills the
# empty slot config.yaml leaves for it.
WALLET_ADDRESS_ENV = "MONITOR_WALLET_ADDRESS"
LP_TOKEN_IDS_ENV = "MONITOR_LP_TOKEN_IDS"
# A keyed RPC endpoint for the wallet-log watch. The key lives in the URL on
# most providers, so this comes from the environment and replaces the plain
# public URL in config.yaml when set.
WALLET_EVENTS_RPC_ENV = "MONITOR_WALLET_EVENTS_RPC_URL"
# Optional keyed websocket endpoints for the swap fast lane, comma separated.
# When unset, a NodeReal https log endpoint in WALLET_EVENTS_RPC_ENV is turned
# into its websocket twin (same key, wss://.../ws/v1/<key>) and tried first.
LP_STREAM_URLS_ENV = "MONITOR_LP_STREAM_URLS"
# Plain public BSC endpoints for balances, positions and gas, tried in order.
# A dead or overloaded endpoint moves to the next one instead of failing the poll.
DEFAULT_RPC_URLS = (
    "https://bsc-dataseed.binance.org",
    "https://bsc-dataseed1.defibit.io",
    "https://bsc-rpc.publicnode.com",
)
# The existing single endpoint override, and a comma-separated list. Both go
# in front of the config list, so a keyed endpoint is asked first.
RPC_URL_ENV = "BSC_RPC_URL"
RPC_URLS_ENV = "BSC_RPC_URLS"
# Log-serving endpoints for the wallet event scan, tried in order after any
# keyed URL from the environment.
DEFAULT_WALLET_LOG_URLS = (
    "https://bsc.publicnode.com",
    "https://bsc-rpc.publicnode.com",
    "https://bsc.blockrazor.xyz",
)
# A key named like this in config.yaml is a hard error: secrets belong in .env.
SECRET_KEY_RE = re.compile(
    r"(api[_-]?key|apikey|secret|private[_-]?key|passphrase|mnemonic|seed[_-]?phrase|bot[_-]?token)",
    re.I,
)


class ConfigError(Exception):
    pass


# Endpoints that answer eth_subscribe, tried in order. No free BSC endpoint is
# dependable for this: dRPC serves subscriptions but rate-limits a burst
# ("upgrade to paid plan"), and publicnode accepts the subscription and then
# pushes nothing. A keyed URL from either belongs first in the list.
# The 3-month bill's sources, in the order tried when config.yaml names none.
# FRED is the fuller series; yieldwatch is the second source for networks where
# FRED does not answer at all, such as the GitHub runner.
TBILL_SOURCES = ("fred", "yieldwatch")
DEFAULT_STREAM_URLS = ("wss://bsc.drpc.org", "wss://bsc-rpc.publicnode.com")


def derived_stream_url(events_url: str) -> str:
    """NodeReal's websocket endpoint for an https endpoint, or "" for others.

    NodeReal publishes both forms with the same key in the path:
    https://<net>.nodereal.io/v1/<key> and wss://<net>.nodereal.io/ws/v1/<key>.
    Only that exact shape is rewritten; anything else is left alone, so no other
    provider's keyed URL is guessed at.
    """
    if not events_url:
        return ""
    try:
        parts = urlsplit(events_url)
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not host.endswith(".nodereal.io"):
        return ""
    segments = [segment for segment in parts.path.split("/") if segment]
    if (
        parts.query
        or parts.username
        or parts.password
        or len(segments) != 2
        or segments[0] != "v1"
        or not segments[1]
    ):
        return ""
    return f"wss://{parts.netloc}/ws/v1/{segments[1]}"


@dataclass
class Wallet:
    chain: str
    address: str
    label: str
    configured: bool


@dataclass
class Token:
    symbol: str
    price_id: str
    decimals: int = 18
    contract: str | None = None
    stable: bool = False


@dataclass
class Thresholds:
    peg_warn: float
    peg_critical: float
    portfolio_move_24h: float
    balance_failures_to_alert: int
    max_alerts_per_hour: int
    cooldown_minutes: int
    lp_range_margin_ticks: int = 100   # re-entry must clear the band edge by this much
    lp_range_warn_fraction: float = 0.05  # warn this far from an edge, as a share of price
    lp_apr_drop_fraction: float = 0.5  # collapse: fee apr at most half its 7-day median
    lp_apr_drop_points: float = 0.005  # ...and at least 0.5 points (0.5%) below it
    lp_apr_hold_reads: int = 4         # consecutive poll reads before it speaks
    tvl_drop_24h: float = 0.25         # pool tvl down this much in 24h is critical
    oracle_deviation: float = 0.02     # pool price this far from spot is critical
    yield_drop_points: float = 0.01    # apy 1 point below its 30-day average
    better_venue_points: float = 0.015 # an alternative 1.5 points better, 7 days running
    yield_suspicious_apy: float = 0.15 # 15% on a stablecoin is a risk signal
    tbill_days: int = 14               # days below the bill before it speaks
    gas_cost_share: float = 0.005      # one transaction costing this share of the amount
    lp_value_drop_24h: float = 0.25    # lp value drop in 24h not explained by fees
    wallet_balance_drop_fraction: float = 0.10  # token balance drop between polls
    wallet_transfer_min_usd: float = 1.0  # ignore token transfers below this value


@dataclass
class GovernanceSpace:
    """One governance forum to read, and the name to show for it."""

    name: str
    space: str


@dataclass
class DigestSettings:
    """How the digest is written: a model if one is reachable, a template if not."""

    model: str = "gpt-5.4-mini"
    api_url: str = "https://api.openai.com/v1/chat/completions"
    timeout_seconds: float = 45.0
    weekly_day: int = 1                # ISO weekday the weekly review and proposals go out


@dataclass
class WalletEvents:
    """Where the wallet's approval and position-ownership logs are read.

    A separate endpoint because the default RPC refuses eth_getLogs outright.
    A keyless endpoint serves only a recent window of blocks; a keyed or archive
    URL set in MONITOR_WALLET_EVENTS_RPC_URL replaces this value and can read
    an older boundary again.
    """

    enabled: bool = True
    rpc_url: str = "https://bsc.publicnode.com"
    rpc_urls: list[str] = field(default_factory=lambda: list(DEFAULT_WALLET_LOG_URLS))
    lookback_blocks: int = 2000
    timeout_seconds: float = 20.0
    retries: int = 1


@dataclass
class LpStream:
    """The websocket fast lane: each pool's own Swap events, between polls.

    Off until `monitor watch` (or bin/stream) is started, so nothing connects
    on a poll. `refresh_minutes` is how often the bands are re-read from the
    chain, because an edge edited in the PancakeSwap app is not in a log.
    """

    enabled: bool = True
    urls: list[str] = field(default_factory=lambda: list(DEFAULT_STREAM_URLS))
    connect_seconds: float = 15.0
    idle_seconds: float = 300.0
    refresh_minutes: float = 30.0
    silence_fail_minutes: float = 30.0


@dataclass
class WalletStream:
    """The websocket fast lane for wallet approvals and transfers.

    Runs beside the swap lane on the same socket and wakes the poll when one of
    the wallet's approval or transfer logs arrives. Silence is measured on
    frames from the subscription (new blocks included), because a wallet can go
    a long time without an approval or a transfer.
    """

    enabled: bool = True
    silence_fail_minutes: float = 30.0


@dataclass
class ExchangeSettings:
    """An exchange spot account to read, disabled until a read-only key exists.

    `base_url` is not cosmetic: OKX requires the host of the region the account
    was registered in (openapi for global, us for US/AU, eea for the EU).
    """

    enabled: bool = False
    name: str = "kraken"
    base_url: str = "https://api.kraken.com"
    timeout_seconds: float = 20.0
    retries: int = 1


@dataclass
class YieldVenue:
    """One rate to follow. `held` separates a venue the money is in from a benchmark."""

    name: str
    pool_id: str
    chain: str = ""
    asset: str = ""
    stable: bool = False
    held: bool = False


@dataclass
class Schedule:
    poll_minutes: int
    digest_at: str
    digest_timezone: str
    quiet_hours: str


@dataclass
class Config:
    path: Path
    base_currency: str
    wallets: list[Wallet]
    venues: list[dict[str, Any]]
    tokens: list[Token]
    thresholds: Thresholds
    schedule: Schedule
    price_source: dict[str, Any]
    watchlist: list[dict[str, Any]] = field(default_factory=list)
    yield_venues: list[YieldVenue] = field(default_factory=list)
    governance_spaces: list[GovernanceSpace] = field(default_factory=list)
    governance_url: str = "https://hub.snapshot.org/graphql"
    gas: dict[str, Any] = field(default_factory=dict)
    rpc_urls: list[str] = field(default_factory=lambda: list(DEFAULT_RPC_URLS))
    wallet_events: WalletEvents = field(default_factory=WalletEvents)
    lp_stream: LpStream = field(default_factory=LpStream)
    wallet_stream: WalletStream = field(default_factory=WalletStream)
    exchange: ExchangeSettings = field(default_factory=ExchangeSettings)
    digest: DigestSettings = field(default_factory=DigestSettings)
    tbill_url: str = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DTB3"
    # Which source to ask first for the 3-month bill. FRED is the better series
    # (every business day, one place); yieldwatch answers where FRED is blocked.
    tbill_sources: list[str] = field(default_factory=lambda: list(TBILL_SOURCES))
    db_path: Path = DEFAULT_DB_PATH

    @property
    def wallet(self) -> Wallet:
        return self.wallets[0]

    def token(self, symbol: str) -> Token | None:
        for t in self.tokens:
            if t.symbol.upper() == symbol.upper():
                return t
        return None


def _require(mapping: dict, key: str, where: str) -> Any:
    if key not in mapping:
        raise ConfigError(f"{where}: missing required key '{key}'")
    return mapping[key]


def _find_secrets(node: Any, trail: str = "config") -> list[str]:
    found: list[str] = []
    if isinstance(node, dict):
        for k, v in node.items():
            here = f"{trail}.{k}"
            if SECRET_KEY_RE.search(str(k)):
                found.append(here)
            found.extend(_find_secrets(v, here))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            found.extend(_find_secrets(v, f"{trail}[{i}]"))
    return found


def _env_urls(name: str, *, multiple: bool = False) -> list[str]:
    """http(s) URLs from an environment variable, without echoing its value."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return []
    parts = raw.split(",") if multiple else [raw]
    urls: list[str] = []
    for part in parts:
        candidate = part.strip()
        if not candidate:
            continue
        if not re.match(r"^https?://", candidate):
            raise ConfigError(f"{name} must be an http(s) URL")
        urls.append(candidate)
    if multiple and not urls:
        raise ConfigError(f"{name} is set but names no URL")
    return urls


def _fraction(raw: dict, key: str, where: str) -> float:
    value = float(_require(raw, key, where))
    if not 0 < value < 1:
        raise ConfigError(f"{where}.{key} must be between 0 and 1, got {value}")
    return value


def load_config(path: str | os.PathLike | None = None) -> Config:
    load_dotenv(ENV_PATH, override=False)

    resolved = Path(path or os.environ.get("MONITOR_CONFIG") or DEFAULT_CONFIG_PATH).expanduser()
    if not resolved.is_absolute():
        resolved = (Path.cwd() / resolved).resolve()
    if not resolved.exists():
        raise ConfigError(
            f"no config at {resolved}. Expected monitor/config.yaml, "
            f"or set MONITOR_CONFIG in monitor/.env."
        )

    try:
        raw = yaml.safe_load(resolved.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"{resolved} is not valid YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{resolved} must be a YAML mapping at the top level")

    secrets = _find_secrets(raw)
    if secrets:
        raise ConfigError(
            "config.yaml must not contain credentials; found "
            + ", ".join(secrets)
            + ". Move them to monitor/.env."
        )

    # Wallets ------------------------------------------------------------
    wallets: list[Wallet] = []
    for i, entry in enumerate(_require(raw, "wallets", "config")):
        where = f"wallets[{i}]"
        chain = str(_require(entry, "chain", where)).lower()
        if chain != "bsc":
            raise ConfigError(f"{where}.chain: phase 1 only reads bsc, got '{chain}'")
        address = str(entry.get("address", "")).strip()
        wallets.append(
            Wallet(
                chain=chain,
                address=address,
                label=str(entry.get("label") or f"wallet_{i}"),
                configured=bool(ADDRESS_RE.match(address)),
            )
        )
    if not wallets:
        raise ConfigError("wallets: at least one entry is required")

    env_address = os.environ.get(WALLET_ADDRESS_ENV, "").strip()
    if env_address:
        if not ADDRESS_RE.match(env_address):
            raise ConfigError(
                f"{WALLET_ADDRESS_ENV} is not a 0x address: {env_address!r}"
            )
        # Phase 1 reads one wallet, so the environment replaces the first entry.
        wallets[0].address = env_address
        wallets[0].configured = True

    # Tokens -------------------------------------------------------------
    tokens: list[Token] = []
    for i, entry in enumerate(_require(raw, "tokens", "config")):
        where = f"tokens[{i}]"
        contract = entry.get("contract")
        if contract is not None and not ADDRESS_RE.match(str(contract)):
            raise ConfigError(f"{where}.contract is not a 0x address: {contract}")
        tokens.append(
            Token(
                symbol=str(_require(entry, "symbol", where)).upper(),
                price_id=str(_require(entry, "price_id", where)),
                decimals=int(entry.get("decimals", 18)),
                contract=str(contract) if contract else None,
                stable=bool(entry.get("stable", False)),
            )
        )

    # Thresholds ---------------------------------------------------------
    th = _require(raw, "thresholds", "config")
    thresholds = Thresholds(
        peg_warn=_fraction(th, "peg_warn", "thresholds"),
        peg_critical=_fraction(th, "peg_critical", "thresholds"),
        portfolio_move_24h=_fraction(th, "portfolio_move_24h", "thresholds"),
        balance_failures_to_alert=int(_require(th, "balance_failures_to_alert", "thresholds")),
        max_alerts_per_hour=int(_require(th, "max_alerts_per_hour", "thresholds")),
        cooldown_minutes=int(_require(th, "cooldown_minutes", "thresholds")),
        lp_range_margin_ticks=int(th.get("lp_range_margin_ticks", 100)),
        lp_range_warn_fraction=float(th.get("lp_range_warn_fraction", 0.05)),
        lp_apr_drop_fraction=float(th.get("lp_apr_drop_fraction", 0.5)),
        lp_apr_drop_points=float(th.get("lp_apr_drop_points", 0.005)),
        lp_apr_hold_reads=int(th.get("lp_apr_hold_reads", 4)),
        tvl_drop_24h=float(th.get("tvl_drop_24h", 0.25)),
        oracle_deviation=float(th.get("oracle_deviation", 0.02)),
        yield_drop_points=float(th.get("yield_drop_points", 0.01)),
        better_venue_points=float(th.get("better_venue_points", 0.015)),
        yield_suspicious_apy=float(th.get("yield_suspicious_apy", 0.15)),
        tbill_days=int(th.get("tbill_days", 14)),
        gas_cost_share=float(th.get("gas_cost_share", 0.005)),
        lp_value_drop_24h=float(th.get("lp_value_drop_24h", 0.25)),
        wallet_balance_drop_fraction=float(
            th.get("wallet_balance_drop_fraction", 0.10)
        ),
        wallet_transfer_min_usd=float(th.get("wallet_transfer_min_usd", 1.0)),
    )
    if thresholds.wallet_transfer_min_usd < 0:
        raise ConfigError("thresholds.wallet_transfer_min_usd must not be negative")
    if thresholds.lp_range_margin_ticks < 0:
        raise ConfigError("thresholds.lp_range_margin_ticks must not be negative")
    if not 0 < thresholds.lp_range_warn_fraction < 0.5:
        raise ConfigError("thresholds.lp_range_warn_fraction must be between 0 and 0.5")
    if not 0 < thresholds.lp_apr_drop_fraction < 1:
        raise ConfigError("thresholds.lp_apr_drop_fraction must be between 0 and 1")
    if thresholds.lp_apr_drop_points <= 0:
        raise ConfigError("thresholds.lp_apr_drop_points must be a positive fraction")
    if thresholds.lp_apr_hold_reads < 1:
        raise ConfigError("thresholds.lp_apr_hold_reads must be at least 1")
    if thresholds.peg_critical <= thresholds.peg_warn:
        raise ConfigError("thresholds.peg_critical must be greater than thresholds.peg_warn")
    if not 0 < thresholds.tvl_drop_24h < 1:
        raise ConfigError("thresholds.tvl_drop_24h must be between 0 and 1")
    if not 0 < thresholds.oracle_deviation < 1:
        raise ConfigError("thresholds.oracle_deviation must be between 0 and 1")
    for key in ("yield_drop_points", "better_venue_points", "yield_suspicious_apy"):
        if not 0 < getattr(thresholds, key) < 1:
            raise ConfigError(f"thresholds.{key} must be between 0 and 1")
    if thresholds.tbill_days < 1:
        raise ConfigError("thresholds.tbill_days must be at least 1")
    if not 0 < thresholds.gas_cost_share < 1:
        raise ConfigError("thresholds.gas_cost_share must be between 0 and 1")
    for key in ("lp_value_drop_24h", "wallet_balance_drop_fraction"):
        if not 0 < getattr(thresholds, key) < 1:
            raise ConfigError(f"thresholds.{key} must be between 0 and 1")

    # Schedule -----------------------------------------------------------
    sc = _require(raw, "schedule", "config")
    schedule = Schedule(
        poll_minutes=int(_require(sc, "poll_minutes", "schedule")),
        digest_at=str(_require(sc, "digest_at", "schedule")),
        digest_timezone=str(_require(sc, "digest_timezone", "schedule")),
        quiet_hours=str(sc.get("quiet_hours", "")),
    )
    if schedule.poll_minutes < 1:
        raise ConfigError("schedule.poll_minutes must be a positive integer")

    # Venues -------------------------------------------------------------
    venues: list[dict[str, Any]] = []
    for i, entry in enumerate(raw.get("venues") or []):
        where = f"venues[{i}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"{where} must be a mapping")
        venue = dict(entry)
        venue["kind"] = str(entry.get("kind", "")).lower()
        if venue["kind"] == "lp":
            token_id = entry.get("token_id")
            if token_id is None:
                venue["token_id"] = None        # filled from the environment below
            elif isinstance(token_id, bool) or not isinstance(token_id, int) or token_id <= 0:
                raise ConfigError(f"{where}.token_id must be a positive integer for an lp venue")
            else:
                venue["token_id"] = token_id
        venues.append(venue)

    # One id per lp venue, in the order the venues appear. A count that does not
    # match is a hard error: a shifted list would read a stranger's position and
    # report it as yours.
    lp_venues = [v for v in venues if v["kind"] == "lp"]
    env_ids = os.environ.get(LP_TOKEN_IDS_ENV, "").strip()
    if env_ids:
        listed = [part for part in re.split(r"[,\s]+", env_ids) if part]
        if len(listed) != len(lp_venues):
            raise ConfigError(
                f"{LP_TOKEN_IDS_ENV} lists {len(listed)} id(s), but config.yaml has "
                f"{len(lp_venues)} lp venue(s); give one id per venue, in the same order"
            )
        for venue, part in zip(lp_venues, listed):
            if not part.isdigit() or int(part) <= 0:
                raise ConfigError(f"{LP_TOKEN_IDS_ENV}: '{part}' is not a positive integer")
            venue["token_id"] = int(part)
    unset = [
        str(v.get("pair") or f"lp venue {i}")
        for i, v in enumerate(lp_venues)
        if not v.get("token_id")
    ]
    if unset:
        raise ConfigError(
            f"venues: no token_id for {', '.join(unset)}; set {LP_TOKEN_IDS_ENV} "
            "to one id per lp venue in order, or put token_id back in config.yaml"
        )

    # Watchlist ----------------------------------------------------------
    # Levels are user-set, so a typo is a hard error rather than a rule that
    # silently watches a symbol the program cannot price.
    known = {t.symbol for t in tokens}
    watchlist: list[dict[str, Any]] = []
    for i, entry in enumerate(raw.get("watchlist") or []):
        where = f"watchlist[{i}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"{where} must be a mapping")
        symbol = str(_require(entry, "symbol", where)).upper()
        if symbol not in known:
            raise ConfigError(f"{where}.symbol '{symbol}' is not in tokens")
        levels: dict[str, float] = {}
        for key in ("above", "below"):
            if entry.get(key) is None:
                continue
            try:
                value = float(entry[key])
            except (TypeError, ValueError):
                raise ConfigError(f"{where}.{key} is not a number: {entry[key]!r}") from None
            if value <= 0:
                raise ConfigError(f"{where}.{key} must be a positive price")
            levels[key] = value
        if not levels:
            raise ConfigError(f"{where} needs 'above' or 'below'")
        if "above" in levels and "below" in levels and levels["below"] >= levels["above"]:
            raise ConfigError(f"{where}.below must be lower than {where}.above")
        watchlist.append({"symbol": symbol, **levels})

    # Yields -------------------------------------------------------------
    # Each venue names its DefiLlama pool outright: a project/chain/asset lookup
    # matches several pools (aave-v3 alone lists three Ethereum USDC markets),
    # and picking one of them for the user would be a guess.
    yield_raw = raw.get("yields") or {}
    if not isinstance(yield_raw, dict):
        raise ConfigError("yields must be a mapping")
    # The order the bill's two sources are tried in. A typo here would quietly
    # drop a source, so an unknown name is a hard error.
    listed_sources = yield_raw.get("tbill_sources")
    if listed_sources is None:
        tbill_sources = list(TBILL_SOURCES)
    elif isinstance(listed_sources, str) or not isinstance(listed_sources, list):
        raise ConfigError("yields.tbill_sources must be a list")
    else:
        tbill_sources = [str(s).strip().lower() for s in listed_sources]
    if not tbill_sources:
        raise ConfigError("yields.tbill_sources must name at least one source")
    unknown = [s for s in tbill_sources if s not in TBILL_SOURCES]
    if unknown:
        raise ConfigError(
            f"yields.tbill_sources: {', '.join(unknown)} is not one of"
            f" {', '.join(TBILL_SOURCES)}"
        )
    if len(set(tbill_sources)) != len(tbill_sources):
        raise ConfigError("yields.tbill_sources names the same source twice")
    yield_venues: list[YieldVenue] = []
    for i, entry in enumerate(yield_raw.get("venues") or []):
        where = f"yields.venues[{i}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"{where} must be a mapping")
        name = str(_require(entry, "name", where))
        if any(v.name == name for v in yield_venues):
            raise ConfigError(f"{where}.name '{name}' is used twice")
        yield_venues.append(
            YieldVenue(
                name=name,
                pool_id=str(_require(entry, "pool_id", where)),
                chain=str(entry.get("chain") or ""),
                asset=str(entry.get("asset") or "").upper(),
                stable=bool(entry.get("stable", False)),
                held=bool(entry.get("held", False)),
            )
        )

    # Gas ----------------------------------------------------------------
    # A missing block is not an error: the defaults are one swap's worth of gas
    # against a $100 action, both written in fetch/gas.py and replaced here when
    # config says otherwise.
    gas = raw.get("gas") or {}
    if not isinstance(gas, dict):
        raise ConfigError("gas must be a mapping")
    if gas.get("gas_units") is not None and int(gas["gas_units"]) <= 0:
        raise ConfigError("gas.gas_units must be a positive integer")
    if gas.get("amount_usd") is not None and float(gas["amount_usd"]) <= 0:
        raise ConfigError("gas.amount_usd must be a positive amount")

    # Wallet events -------------------------------------------------------
    # Absent means default-on with the endpoint that serves log queries: the
    # capability is part of the spec, so silence in config must not disable it.
    events_raw = raw.get("wallet_events") or {}
    if not isinstance(events_raw, dict):
        raise ConfigError("wallet_events must be a mapping")
    raw_event_urls = events_raw.get("rpc_urls")
    if raw_event_urls is not None:
        if isinstance(raw_event_urls, str):
            raw_event_urls = [raw_event_urls]
        if not isinstance(raw_event_urls, list) or not raw_event_urls:
            raise ConfigError("wallet_events.rpc_urls must be a list of http(s) URLs")
        public_event_urls = [str(entry).strip() for entry in raw_event_urls]
    else:
        configured_event_url = events_raw.get("rpc_url")
        public_event_urls = (
            [str(configured_event_url).strip()]
            if configured_event_url is not None
            else list(DEFAULT_WALLET_LOG_URLS)
        )
    cleaned_event_urls: list[str] = []
    for candidate in public_event_urls:
        if not re.match(r"^https?://", candidate):
            raise ConfigError("wallet_events.rpc_url must be an http(s) URL")
        # config.yaml is public. A query string, user info or a long path segment
        # (where providers put keys) is refused there; a plain path such as
        # /bnb/public stays allowed. A keyed URL belongs in the environment secret.
        parts = urlsplit(candidate)
        if (
            parts.username
            or parts.password
            or parts.query
            or any(len(segment) >= 20 for segment in parts.path.split("/"))
        ):
            raise ConfigError(
                "wallet_events.rpc_url in config.yaml must not carry a key; "
                f"set the keyed URL in {WALLET_EVENTS_RPC_ENV} instead"
            )
        if candidate not in cleaned_event_urls:
            cleaned_event_urls.append(candidate)
    env_events_urls = _env_urls(WALLET_EVENTS_RPC_ENV)
    env_events_url = env_events_urls[0] if env_events_urls else ""
    event_urls = env_events_urls + [
        url for url in cleaned_event_urls if url not in env_events_urls
    ]
    events_url = event_urls[0]
    lookback = int(events_raw.get("lookback_blocks") or WalletEvents.lookback_blocks)
    if not 50 <= lookback <= 100_000:
        raise ConfigError("wallet_events.lookback_blocks must be between 50 and 100000")
    events_timeout = float(
        events_raw.get("timeout_seconds") or WalletEvents.timeout_seconds
    )
    if events_timeout <= 0:
        raise ConfigError("wallet_events.timeout_seconds must be positive")
    wallet_events = WalletEvents(
        enabled=bool(events_raw.get("enabled", True)),
        rpc_url=events_url,
        rpc_urls=event_urls,
        lookback_blocks=lookback,
        timeout_seconds=events_timeout,
        retries=max(0, int(events_raw.get("retries", WalletEvents.retries))),
    )

    # BSC JSON-RPC endpoints ----------------------------------------------
    # The first endpoint that answers serves the read; a dead one moves the
    # poll to the next instead of failing every chain read. Plain public URLs
    # live in config.yaml; keyed URLs come from the environment and go first.
    rpc_raw = raw.get("rpc") or {}
    if not isinstance(rpc_raw, dict):
        raise ConfigError("rpc must be a mapping")
    rpc_list = rpc_raw.get("urls", rpc_raw.get("url"))
    if isinstance(rpc_list, str):
        rpc_list = [rpc_list]
    if rpc_list is None:
        rpc_list = list(DEFAULT_RPC_URLS)
    if not isinstance(rpc_list, list) or not rpc_list:
        raise ConfigError("rpc.urls must be a list of http(s) URLs")
    cleaned_rpc_urls: list[str] = []
    for entry in rpc_list:
        candidate = str(entry).strip()
        if not re.match(r"^https?://", candidate):
            raise ConfigError("rpc.urls: each entry must be an http(s) URL")
        parts = urlsplit(candidate)
        if (
            parts.username
            or parts.password
            or parts.query
            or any(len(segment) >= 20 for segment in parts.path.split("/"))
        ):
            raise ConfigError(
                "rpc.urls in config.yaml must not carry a key; set it in "
                f"{RPC_URL_ENV} or {RPC_URLS_ENV} instead"
            )
        if candidate not in cleaned_rpc_urls:
            cleaned_rpc_urls.append(candidate)
    env_rpc_urls = _env_urls(RPC_URL_ENV)
    for candidate in _env_urls(RPC_URLS_ENV, multiple=True):
        if candidate not in env_rpc_urls:
            env_rpc_urls.append(candidate)
    rpc_urls = env_rpc_urls + [
        url for url in cleaned_rpc_urls if url not in env_rpc_urls
    ]

    # The swap fast lane ------------------------------------------------
    # A websocket subscription to each pool's own Swap events. Its endpoint is
    # separate from the http one because not every http endpoint serves
    # eth_subscribe, and the one that does is named here rather than guessed.
    stream_raw = raw.get("lp_stream") or {}
    if not isinstance(stream_raw, dict):
        raise ConfigError("lp_stream must be a mapping")
    # One URL or a list of them: the lane moves to the next after a refusal or
    # a socket that has gone quiet, because none of the public ones is reliable.
    stream_urls = stream_raw.get("urls", stream_raw.get("url"))
    if isinstance(stream_urls, str):
        stream_urls = [stream_urls]
    if stream_urls is None:
        stream_urls = list(DEFAULT_STREAM_URLS)
    if not isinstance(stream_urls, list) or not stream_urls:
        raise ConfigError("lp_stream.url must be a ws(s) URL, or a list of them")
    cleaned_urls: list[str] = []
    for entry in stream_urls:
        candidate = str(entry).strip()
        if not re.match(r"^wss?://", candidate):
            # Never echo the value: a keyed URL may have landed in config by
            # mistake, and the error ends up in a public Actions log.
            raise ConfigError("lp_stream.urls: each entry must be a ws:// or wss:// URL")
        cleaned_urls.append(candidate)
    # The environment can name keyed websocket endpoints. A keyed NodeReal https
    # log endpoint already in WALLET_EVENTS_RPC_ENV is tried first as its
    # websocket twin, so one secret can serve both lanes when no stream URL is
    # set. Neither form is ever printed; only the host is, in lp_stream.
    env_stream = os.environ.get(LP_STREAM_URLS_ENV, "").strip()
    if env_stream:
        from_env: list[str] = []
        for entry in env_stream.split(","):
            candidate = entry.strip()
            if not candidate:
                continue
            if not re.match(r"^wss?://", candidate):
                raise ConfigError(
                    f"{LP_STREAM_URLS_ENV} must be ws:// or wss:// URLs, comma separated"
                )
            from_env.append(candidate)
        if not from_env:
            raise ConfigError(f"{LP_STREAM_URLS_ENV} is set but names no URL")
        cleaned_urls = from_env + [u for u in cleaned_urls if u not in from_env]
    else:
        derived = derived_stream_url(env_events_url)
        if derived and derived not in cleaned_urls:
            cleaned_urls.insert(0, derived)
    stream_idle = float(stream_raw.get("idle_seconds") or LpStream.idle_seconds)
    if stream_idle <= 0:
        raise ConfigError("lp_stream.idle_seconds must be positive")
    stream_refresh = float(
        stream_raw.get("refresh_minutes") or LpStream.refresh_minutes
    )
    if stream_refresh <= 0:
        raise ConfigError("lp_stream.refresh_minutes must be positive")
    stream_silence = float(
        stream_raw.get("silence_fail_minutes") or LpStream.silence_fail_minutes
    )
    if stream_silence <= 0:
        raise ConfigError("lp_stream.silence_fail_minutes must be positive")
    lp_stream = LpStream(
        enabled=bool(stream_raw.get("enabled", True)),
        urls=cleaned_urls,
        connect_seconds=float(
            stream_raw.get("connect_seconds") or LpStream.connect_seconds
        ),
        idle_seconds=stream_idle,
        refresh_minutes=stream_refresh,
        silence_fail_minutes=stream_silence,
    )

    # The wallet fast lane ------------------------------------------------
    # Shares the swap lane's websocket URLs; it only adds its own silence rule.
    wallet_stream_raw = raw.get("wallet_stream") or {}
    if not isinstance(wallet_stream_raw, dict):
        raise ConfigError("wallet_stream must be a mapping")
    raw_wallet_silence = wallet_stream_raw.get("silence_fail_minutes")
    wallet_stream_silence = float(
        WalletStream.silence_fail_minutes
        if raw_wallet_silence is None
        else raw_wallet_silence
    )
    if wallet_stream_silence <= 0:
        raise ConfigError("wallet_stream.silence_fail_minutes must be positive")
    wallet_stream = WalletStream(
        enabled=bool(wallet_stream_raw.get("enabled", True)),
        silence_fail_minutes=wallet_stream_silence,
    )

    # Exchange ------------------------------------------------------------
    # Off by default: without a read-only key there is nothing to read, and an
    # enabled-but-misconfigured exchange must fail loudly rather than vanish.
    exchange_raw = raw.get("exchange") or {}
    if not isinstance(exchange_raw, dict):
        raise ConfigError("exchange must be a mapping")
    exchange_name = str(exchange_raw.get("name") or "kraken").strip().lower()
    exchange_hosts = {
        "kraken": "https://api.kraken.com",
        # OKX requires the host of the region the account was registered in.
        "okx": "https://openapi.okx.com",
    }
    if exchange_name not in exchange_hosts:
        raise ConfigError(
            f"exchange.name: '{exchange_name}' has no adapter; "
            f"choose one of {', '.join(sorted(exchange_hosts))}"
        )
    exchange_base = str(
        exchange_raw.get("base_url") or exchange_hosts[exchange_name]
    ).strip().rstrip("/")
    if not re.match(r"^https://", exchange_base):
        raise ConfigError("exchange.base_url must be an https URL")
    exchange_timeout = float(
        exchange_raw.get("timeout_seconds") or ExchangeSettings.timeout_seconds
    )
    if exchange_timeout <= 0:
        raise ConfigError("exchange.timeout_seconds must be positive")
    exchange = ExchangeSettings(
        enabled=bool(exchange_raw.get("enabled", False)),
        name=exchange_name,
        base_url=exchange_base,
        timeout_seconds=exchange_timeout,
        retries=max(0, int(exchange_raw.get("retries", ExchangeSettings.retries))),
    )

    # Governance ----------------------------------------------------------
    # A named forum, read for the weekly digest. Proposals are never alerts.
    gov_raw = raw.get("governance") or {}
    if not isinstance(gov_raw, dict):
        raise ConfigError("governance must be a mapping")
    governance_spaces: list[GovernanceSpace] = []
    for i, entry in enumerate(gov_raw.get("spaces") or []):
        where = f"governance.spaces[{i}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"{where} must be a mapping")
        name = str(_require(entry, "name", where))
        space = str(_require(entry, "space", where)).strip()
        if not space:
            raise ConfigError(f"{where}.space is empty")
        governance_spaces.append(GovernanceSpace(name=name, space=space))

    # Digest --------------------------------------------------------------
    digest_raw = raw.get("digest") or {}
    if not isinstance(digest_raw, dict):
        raise ConfigError("digest must be a mapping")
    digest = DigestSettings(
        model=str(digest_raw.get("model") or DigestSettings.model),
        api_url=str(digest_raw.get("api_url") or DigestSettings.api_url),
        timeout_seconds=float(digest_raw.get("timeout_seconds") or 45),
        weekly_day=int(digest_raw.get("weekly_day") or 1),
    )
    if not 1 <= digest.weekly_day <= 7:
        raise ConfigError("digest.weekly_day must be an ISO weekday between 1 and 7")
    if digest.timeout_seconds <= 0:
        raise ConfigError("digest.timeout_seconds must be positive")

    price_source = dict(_require(raw, "price_source", "config"))
    for key in ("name", "url", "timeout_seconds", "retries"):
        _require(price_source, key, "price_source")

    db_env = os.environ.get("MONITOR_DB", "").strip()
    db_path = Path(db_env).expanduser() if db_env else DEFAULT_DB_PATH

    return Config(
        path=resolved,
        base_currency=str(raw.get("base_currency", "USD")),
        wallets=wallets,
        venues=venues,
        tokens=tokens,
        thresholds=thresholds,
        schedule=schedule,
        price_source=price_source,
        watchlist=watchlist,
        yield_venues=yield_venues,
        governance_spaces=governance_spaces,
        governance_url=str(gov_raw.get("url") or Config.governance_url),
        gas=dict(gas),
        rpc_urls=rpc_urls,
        wallet_events=wallet_events,
        lp_stream=lp_stream,
        wallet_stream=wallet_stream,
        exchange=exchange,
        digest=digest,
        tbill_url=str(yield_raw.get("tbill_url") or Config.tbill_url),
        tbill_sources=tbill_sources,
        db_path=db_path,
    )
