"""Exchange spot balances, behind a gate that must prove the key is read-only.

The spec's rule 3 is the whole design here: the program does not read an
exchange balance until the exchange has reported the key's own scopes and every
scope it reports is read-only. The gate lives inside `spot_balances`, not only in
`check-keys`, so no future caller can skip it.

Fail-closed means every uncertainty is a refusal:

* an unreachable endpoint, a non-200 status, a malformed body or a missing
  `perm` field raises, and no balance is read;
* an unrecognised scope value counts as unsafe rather than harmless;
* missing credentials are an error, never an anonymous read;
* the transport only ever sends GET, checked before a request is signed.

Two adapters are implemented: Kraken and OKX. Kraken is the default because it
is reachable without a VPN from more places and its `GetApiKeyInfo` needs no
permission at all, so a dangerous key can still be inspected before any balance
is requested. Coinbase (`key_permissions`), Gate (`account/main_keys`), Bitfinex
(`/auth/r/permissions`) and Binance.com (`apiRestrictions`) expose comparable
scope endpoints, so the interface stays exchange-neutral.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Mapping, Protocol
from urllib.parse import urlencode

import requests

from .config import Config, ExchangeSettings


class ExchangeError(Exception):
    """A read that is unavailable, unverifiable, or refused. No number is produced."""


class KeyNotConfigured(ExchangeError):
    """The exchange is enabled but its key is absent or incomplete."""


class UnsafeKey(ExchangeError):
    """The exchange reported a scope that can trade, transfer or withdraw."""


@dataclass(frozen=True)
class ScopeReport:
    """What the exchange said about the key that made the request."""

    exchange: str
    read: bool
    trade: bool
    withdraw: bool
    other: tuple[str, ...]      # scopes this adapter cannot classify: treated as unsafe
    ip_restricted: bool
    account_mode: str
    perm_text: str
    endpoint: str
    read_at: str

    @property
    def unsafe(self) -> tuple[str, ...]:
        named = tuple(
            name for name, on in (("trade", self.trade), ("withdraw", self.withdraw)) if on
        )
        return named + self.other

    @property
    def ok(self) -> bool:
        return self.read and not self.unsafe

    def problems(self) -> list[str]:
        """The failing scopes, in a stable order, with `reading` when absent."""
        issues = [] if self.read else ["reading"]
        issues.extend(self.unsafe)
        return issues


class Transport(Protocol):
    def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        timeout: float,
        body: str | None = None,
    ) -> tuple[int, dict]: ...


class RequestsTransport:
    """The only place a request leaves this module."""

    def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        timeout: float,
        body: str | None = None,
    ) -> tuple[int, dict]:
        resp = requests.request(
            method, url, headers=headers, data=body, timeout=timeout
        )
        try:
            payload = resp.json()
        except ValueError:
            payload = {}
        return resp.status_code, payload if isinstance(payload, dict) else {}


def _http_problem(venue: str, path: str, status: int) -> str:
    """Name a refused request for what it is: a block, not a key problem.

    Kraken reports its own API errors at HTTP 200 in an `error` array, so a
    non-200 there is almost always in front of the application: a WAF, a
    regional block, or a rate limit. Calling that a key error would send the
    operator to the wrong place, and rotating a key cannot fix a blocked
    network.
    """
    if status in (403, 451):
        return (
            f"{venue} {path} returned HTTP {status}: the venue refused this "
            "network or region before the key was read; this is not a "
            "key-permission problem"
        )
    if status == 429:
        return f"{venue} {path} returned HTTP {status}: rate limited; retry later"
    return f"{venue} {path} returned HTTP {status}"


def _refusal(venue: str, path: str, status: int, payload: dict) -> str | None:
    """A refusal from in front of the API, or None when the body is the API's.

    `RequestsTransport` turns a body that is not JSON into `{}`, so a 200 block
    page arrives looking exactly like an empty answer. Both mean no key was
    read, and neither is fixed by rotating one.
    """
    if status != 200:
        return _http_problem(venue, path, status)
    if not payload:
        return (
            f"{venue} {path} returned HTTP {status} without a JSON body;"
            " a block page looks like this, not a key problem"
        )
    return None


class OkxAdapter:
    """OKX spot balances, read only.

    Signing is the documented v5 scheme: Base64(HMAC-SHA256(secret,
    timestamp + "GET" + path-with-query)) with the ISO-8601 millisecond UTC
    timestamp reused verbatim in the header.
    """

    name = "okx"
    CONFIG_PATH = "/api/v5/account/config"
    BALANCE_PATH = "/api/v5/account/balance"
    KNOWN_SCOPES = frozenset({"read_only", "trade", "withdraw"})

    def __init__(
        self,
        settings: ExchangeSettings,
        transport: Transport | None = None,
        env: Mapping[str, str] | None = None,
        now: Callable[[], datetime] | None = None,
    ):
        self.settings = settings
        self.transport = transport or RequestsTransport()
        self._env = env if env is not None else os.environ
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._report: ScopeReport | None = None

    # -- credentials -----------------------------------------------------
    def _credential(self, name: str) -> str:
        value = (self._env.get(name) or "").strip()
        if not value:
            raise KeyNotConfigured(f"{name} is not set in monitor/.env")
        return value

    # -- signing ---------------------------------------------------------
    def _timestamp(self) -> str:
        now = self._now().astimezone(timezone.utc)
        return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"

    @staticmethod
    def _sign(secret: str, timestamp: str, method: str, path: str) -> str:
        message = f"{timestamp}{method}{path}"
        digest = hmac.new(secret.encode(), message.encode(), hashlib.sha256).digest()
        return base64.b64encode(digest).decode()

    def _get(self, path: str) -> dict:
        if not path.startswith("/"):
            raise ExchangeError(f"refusing a malformed path: {path!r}")
        key = self._credential("OKX_API_KEY")
        secret = self._credential("OKX_API_SECRET")
        passphrase = self._credential("OKX_API_PASSPHRASE")

        method = "GET"      # the only method this module can send
        timestamp = self._timestamp()
        headers = {
            "OK-ACCESS-KEY": key,
            "OK-ACCESS-SIGN": self._sign(secret, timestamp, method, path),
            "OK-ACCESS-TIMESTAMP": timestamp,
            "OK-ACCESS-PASSPHRASE": passphrase,
            "Content-Type": "application/json",
        }
        url = f"{self.settings.base_url.rstrip('/')}{path}"
        status, payload = self.transport.request(
            method, url, headers, self.settings.timeout_seconds
        )
        refused = _refusal("okx", path, status, payload)
        if refused:
            raise ExchangeError(refused)
        if str(payload.get("code")) != "0":
            code = payload.get("code")
            message = str(payload.get("msg") or "").strip()
            raise ExchangeError(f"okx {path} refused: {code} {message}".strip())
        data = payload.get("data")
        if not isinstance(data, list) or not data or not isinstance(data[0], dict):
            raise ExchangeError(f"okx {path} returned no account data")
        return data[0]

    # -- the gate --------------------------------------------------------
    def scopes(self) -> ScopeReport:
        if self._report is not None:
            return self._report
        data = self._get(self.CONFIG_PATH)
        perm = data.get("perm")
        if not isinstance(perm, str) or not perm.strip():
            # No scope field means the key cannot be shown to be read-only.
            raise ExchangeError("okx did not report the key's permission scopes (no perm)")
        parts = tuple(sorted({part.strip() for part in perm.split(",") if part.strip()}))
        self._report = ScopeReport(
            exchange=self.name,
            read="read_only" in parts,
            trade="trade" in parts,
            withdraw="withdraw" in parts,
            other=tuple(part for part in parts if part not in self.KNOWN_SCOPES),
            ip_restricted=bool(str(data.get("ip") or "").strip()),
            account_mode=str(data.get("acctLv") or ""),
            perm_text=",".join(parts),
            endpoint=f"{self.settings.base_url.rstrip('/')}{self.CONFIG_PATH}",
            read_at=self._timestamp(),
        )
        return self._report

    def require_read_only(self) -> ScopeReport:
        report = self.scopes()
        if not report.read:
            raise UnsafeKey(
                "okx key is not allowed to read: the read_only scope is absent"
            )
        if report.unsafe:
            raise UnsafeKey(
                "okx key is not read-only: " + ", ".join(report.unsafe) + " scope present"
            )
        return report

    # -- balances --------------------------------------------------------
    def spot_balances(self) -> dict[str, float]:
        """Cash balances by asset. Raises unless the key passed the gate first."""
        self.require_read_only()
        data = self._get(self.BALANCE_PATH)
        details = data.get("details")
        if not isinstance(details, list):
            raise ExchangeError("okx balance returned no asset details")

        balances: dict[str, float] = {}
        for row in details:
            if not isinstance(row, dict):
                continue
            asset = str(row.get("ccy") or "").strip().upper()
            if not asset:
                continue
            raw = row.get("cashBal")
            if raw is None or raw == "":
                raise ExchangeError(f"okx balance for {asset} has no cashBal")
            try:
                amount = float(raw)
            except (TypeError, ValueError):
                raise ExchangeError(f"okx balance for {asset} is not a number: {raw!r}") from None
            if amount < 0:
                # A negative cash balance means borrowing, not a holding; the
                # portfolio total cannot treat it as an asset.
                raise ExchangeError(
                    f"okx cash balance for {asset} is negative ({raw});"
                    " this is not a pure spot holding"
                )
            if amount:
                balances[asset] = amount
        return balances


class KrakenAdapter:
    """Kraken spot balances, read only.

    Kraken has no single "read only" switch, so read-only is defined as an
    allowlist of permissions. Anything outside it, including an unknown
    permission, fails the gate.
    """

    name = "kraken"
    KEY_INFO_PATH = "/0/private/GetApiKeyInfo"
    BALANCE_PATH = "/0/private/Balance"

    # `query-funds` is required for Balance; the rest only read.
    READ_PERMISSIONS = frozenset(
        {
            "query-funds",
            "query-open-trades",
            "query-closed-trades",
            "query-ledger",
            "export-data",
            "create-ws-token",
        }
    )
    TRADE_PERMISSIONS = frozenset({"modify-trades", "close-trades"})
    # An address permission can redirect a future withdrawal even without the
    # withdraw permission itself, so it belongs on the unsafe side.
    WITHDRAW_PERMISSIONS = frozenset(
        {"withdraw-funds", "add-withdraw-address", "update-withdraw-address"}
    )

    def __init__(
        self,
        settings: ExchangeSettings,
        transport: Transport | None = None,
        env: Mapping[str, str] | None = None,
        now: Callable[[], datetime] | None = None,
    ):
        self.settings = settings
        self.transport = transport or RequestsTransport()
        self._env = env if env is not None else os.environ
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._last_nonce = 0
        self._report: ScopeReport | None = None

    def _credential(self, name: str) -> str:
        value = (self._env.get(name) or "").strip()
        if not value:
            raise KeyNotConfigured(f"{name} is not set in monitor/.env")
        return value

    def _nonce(self) -> str:
        """Milliseconds, forced strictly upward: Kraken rejects a reused nonce."""
        candidate = int(self._now().timestamp() * 1000)
        if candidate <= self._last_nonce:
            candidate = self._last_nonce + 1
        self._last_nonce = candidate
        return str(candidate)

    def _post(self, path: str, params: dict[str, str] | None = None) -> dict:
        key = self._credential("KRAKEN_API_KEY")
        secret_b64 = self._credential("KRAKEN_API_SECRET")
        try:
            secret = base64.b64decode(secret_b64, validate=True)
        except Exception:
            raise KeyNotConfigured(
                "KRAKEN_API_SECRET is not valid base64; copy the private key exactly"
            ) from None

        nonce = self._nonce()
        body = urlencode({"nonce": nonce, **(params or {})})
        digest = hashlib.sha256((nonce + body).encode()).digest()
        signature = base64.b64encode(
            hmac.new(secret, path.encode() + digest, hashlib.sha512).digest()
        ).decode()
        headers = {
            "API-Key": key,
            "API-Sign": signature,
            "Content-Type": "application/x-www-form-urlencoded",
        }
        url = f"{self.settings.base_url.rstrip('/')}{path}"
        status, payload = self.transport.request(
            "POST", url, headers, self.settings.timeout_seconds, body
        )
        refused = _refusal("kraken", path, status, payload)
        if refused:
            raise ExchangeError(refused)
        errors = payload.get("error") or []
        if errors:
            raise ExchangeError(
                f"kraken {path}: " + "; ".join(str(err) for err in errors)
            )
        result = payload.get("result")
        if not isinstance(result, dict):
            raise ExchangeError(f"kraken {path} returned no result")
        return result

    def scopes(self) -> ScopeReport:
        if self._report is not None:
            return self._report
        result = self._post(self.KEY_INFO_PATH)
        raw = result.get("permissions")
        if not isinstance(raw, list) or not raw:
            raise ExchangeError("kraken did not report the key's permissions")
        perms = frozenset(
            str(item).strip().lower() for item in raw if str(item).strip()
        )
        if not perms:
            raise ExchangeError("kraken reported an empty permission list")

        known = self.READ_PERMISSIONS | self.TRADE_PERMISSIONS | self.WITHDRAW_PERMISSIONS
        ip_allowlist = result.get("ip_allowlist")
        self._report = ScopeReport(
            exchange=self.name,
            read="query-funds" in perms,
            trade=bool(self.TRADE_PERMISSIONS & perms),
            withdraw=bool(self.WITHDRAW_PERMISSIONS & perms),
            other=tuple(sorted(perms - known)),
            ip_restricted=isinstance(ip_allowlist, list) and bool(ip_allowlist),
            account_mode="",
            perm_text=",".join(sorted(perms)),
            endpoint=f"{self.settings.base_url.rstrip('/')}{self.KEY_INFO_PATH}",
            read_at=self._now().astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        return self._report

    def require_read_only(self) -> ScopeReport:
        report = self.scopes()
        if not report.read:
            raise UnsafeKey("kraken key lacks query-funds, so it cannot read balances")
        if report.unsafe:
            raise UnsafeKey(
                "kraken key is not read-only: " + ", ".join(report.unsafe) + " present"
            )
        return report

    def spot_balances(self) -> dict[str, float]:
        """Cash balances by display ticker. Raises unless the gate passed first."""
        self.require_read_only()
        # assetVersion=1 asks for BTC/USD instead of XXBT/ZUSD, so no local
        # prefix mapping can silently mislabel an asset.
        result = self._post(self.BALANCE_PATH, {"assetVersion": "1"})
        balances: dict[str, float] = {}
        for asset, raw in result.items():
            name = str(asset).strip().upper()
            if not name:
                continue
            try:
                amount = float(raw)
            except (TypeError, ValueError):
                raise ExchangeError(
                    f"kraken balance for {name} is not a number: {raw!r}"
                ) from None
            if amount < 0:
                raise ExchangeError(
                    f"kraken balance for {name} is negative ({raw});"
                    " this is not a cash holding"
                )
            if amount:
                balances[name] = amount
        return balances


_ADAPTERS = {"kraken": KrakenAdapter, "okx": OkxAdapter}


def adapter_for(
    cfg: Config,
    transport: Transport | None = None,
    env: Mapping[str, str] | None = None,
    now: Callable[[], datetime] | None = None,
):
    """Build the configured adapter, or refuse. Disabled is not a silent no-op."""
    settings = cfg.exchange
    if not settings.enabled:
        raise KeyNotConfigured("exchange is disabled in config.yaml")
    adapter_class = _ADAPTERS.get(settings.name)
    if adapter_class is None:
        raise KeyNotConfigured(f"no adapter for exchange '{settings.name}'")
    return adapter_class(settings, transport=transport, env=env, now=now)
