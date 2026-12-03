"""New governance proposals for the protocols holding the money.

Snapshot's public hub answers one GraphQL query per space, no key. Proposals are
read for the digest only: the spec puts them in a weekly summary, never in an
alert, so nothing here raises or decides.

A space that does not answer is reported as an issue; the other spaces still
return what they have.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import requests

from .. import __version__
from ..config import Config
from ..store import Store, iso, utc_now

SOURCE = "snapshot_governance"
HUB = "https://hub.snapshot.org/graphql"
USER_AGENT = f"crypto-monitor/{__version__} (read-only)"
QUERY = """
query Proposals($space: String!, $created: Int!, $first: Int!) {
  proposals(
    first: $first
    where: {space: $space, created_gte: $created}
    orderBy: "created"
    orderDirection: desc
  ) {
    id
    title
    state
    created
  }
}
"""


class GovernanceFetchError(Exception):
    """Raised when a space could not be read. Callers report it, never guess."""


@dataclass
class Proposal:
    space: str
    name: str
    id: str
    title: str
    state: str
    created: str            # UTC ISO8601, from the hub's own unix timestamp

    @property
    def url(self) -> str:
        return f"https://snapshot.org/#/{self.space}/proposal/{self.id}"


def _post(cfg: Config, space: str, created_since: int, first: int) -> list[dict]:
    timeout = float(cfg.price_source["timeout_seconds"])
    retries = int(cfg.price_source["retries"])
    headers = {"User-Agent": USER_AGENT, "Content-Type": "application/json"}
    body = {"query": QUERY, "variables": {"space": space, "created": created_since, "first": first}}
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            resp = requests.post(cfg.governance_url or HUB, json=body, timeout=timeout, headers=headers)
            resp.raise_for_status()
            payload = resp.json()
        except Exception as exc:  # noqa: BLE001 - a transport failure is a missing read
            last = exc
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
            continue

        if not isinstance(payload, dict):
            raise GovernanceFetchError(f"{space}: response is not an object")
        if payload.get("errors"):
            detail = payload["errors"][0].get("message") if payload["errors"] else "unknown error"
            raise GovernanceFetchError(f"{space}: hub returned an error ({detail})")
        rows = (payload.get("data") or {}).get("proposals")
        if not isinstance(rows, list):
            raise GovernanceFetchError(f"{space}: response has no proposals list")
        return rows

    raise GovernanceFetchError(
        f"{space} unreachable after {retries + 1} attempts: {type(last).__name__}: {last}"
    )


def fetch_proposals(
    cfg: Config, days: int = 7, first: int = 20
) -> tuple[list[Proposal], list[str]]:
    """Proposals created in the last `days` days, newest first, plus per-space issues."""
    since = int((datetime.now(timezone.utc) - timedelta(days=days)).timestamp())
    proposals: list[Proposal] = []
    issues: list[str] = []
    for space in cfg.governance_spaces:
        try:
            rows = _post(cfg, space.space, since, first)
        except GovernanceFetchError as exc:
            issues.append(str(exc))
            continue
        for row in rows:
            try:
                created = datetime.fromtimestamp(int(row["created"]), tz=timezone.utc)
                proposals.append(
                    Proposal(
                        space=space.space,
                        name=space.name,
                        id=str(row["id"]),
                        title=str(row["title"]).strip() or "(untitled)",
                        state=str(row.get("state") or "unknown"),
                        created=iso(created),
                    )
                )
            except (KeyError, TypeError, ValueError):
                issues.append(f"{space.space}: a proposal row is malformed")
    proposals.sort(key=lambda p: p.created, reverse=True)
    return proposals, issues


def _seen(store: Store, proposal: Proposal) -> bool:
    row = store.conn.execute(
        "SELECT 1 FROM snapshots WHERE source=? AND key=? LIMIT 1",
        (f"{SOURCE}:{proposal.space}", proposal.id),
    ).fetchone()
    return row is not None


def new_proposals(
    cfg: Config, store: Store, days: int = 7
) -> tuple[list[Proposal], list[str]]:
    """Proposals not already written down as seen, with any space that did not answer."""
    if not cfg.governance_spaces:
        return [], []
    proposals, issues = fetch_proposals(cfg, days=days)
    return [p for p in proposals if not _seen(store, p)], issues


def mark_seen(store: Store, proposals: list[Proposal]) -> None:
    """Record proposals so the next weekly digest does not repeat them."""
    stamp = utc_now()
    for proposal in proposals:
        created = datetime.strptime(proposal.created, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        )
        store.record_snapshot(
            f"{SOURCE}:{proposal.space}",
            proposal.id,
            created.timestamp(),
            "UNIXTS",
            proposal.created,
        )
    # The stamp is not used as a fact; it exists so an empty weekly section can say
    # when the hub was last read without claiming it was read now.
    store.record_snapshot(SOURCE, "last_read", 1, "BOOL", stamp)
