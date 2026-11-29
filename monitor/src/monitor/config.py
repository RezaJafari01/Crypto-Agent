"""Load and validate config. Fail loudly; never fill a gap with a guess."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

PKG_DIR = Path(__file__).resolve().parent      # monitor/src/monitor
MONITOR_DIR = PKG_DIR.parents[1]               # monitor/
DEFAULT_CONFIG_PATH = MONITOR_DIR / "config.yaml"
DEFAULT_DB_PATH = MONITOR_DIR / "data" / "monitor.db"
ENV_PATH = MONITOR_DIR / ".env"

ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
# A key named like this in config.yaml is a hard error: secrets belong in .env.
SECRET_KEY_RE = re.compile(
    r"(api[_-]?key|apikey|secret|private[_-]?key|passphrase|mnemonic|seed[_-]?phrase|bot[_-]?token)",
    re.I,
)


class ConfigError(Exception):
    pass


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
    lp_apr_drop_fraction: float = 0.5  # collapse: fee apr at most half its 7-day median
    lp_apr_drop_points: float = 0.005  # ...and at least 0.5 points (0.5%) below it
    lp_apr_hold_reads: int = 4         # consecutive poll reads before it speaks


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
        lp_apr_drop_fraction=float(th.get("lp_apr_drop_fraction", 0.5)),
        lp_apr_drop_points=float(th.get("lp_apr_drop_points", 0.005)),
        lp_apr_hold_reads=int(th.get("lp_apr_hold_reads", 4)),
    )
    if thresholds.lp_range_margin_ticks < 0:
        raise ConfigError("thresholds.lp_range_margin_ticks must not be negative")
    if not 0 < thresholds.lp_apr_drop_fraction < 1:
        raise ConfigError("thresholds.lp_apr_drop_fraction must be between 0 and 1")
    if thresholds.lp_apr_drop_points <= 0:
        raise ConfigError("thresholds.lp_apr_drop_points must be a positive fraction")
    if thresholds.lp_apr_hold_reads < 1:
        raise ConfigError("thresholds.lp_apr_hold_reads must be at least 1")
    if thresholds.peg_critical <= thresholds.peg_warn:
        raise ConfigError("thresholds.peg_critical must be greater than thresholds.peg_warn")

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
            if not isinstance(token_id, int) or isinstance(token_id, bool) or token_id <= 0:
                raise ConfigError(f"{where}.token_id must be a positive integer for an lp venue")
            venue["token_id"] = token_id
        venues.append(venue)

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
        watchlist=list(raw.get("watchlist") or []),
        db_path=db_path,
    )
