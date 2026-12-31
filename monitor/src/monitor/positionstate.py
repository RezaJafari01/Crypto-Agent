"""The state a position carries between reads.

Two things decide whether an LP rule speaks: where the position stood on the
last read, and where it stands now. The 15-minute poll and the websocket fast
lane (fetch/lp_stream.py) both make that comparison, and if they wrote it even
slightly differently, one would re-announce what the other had already said.
So the source name, the two prior values and the three rows live here, once.
"""

from __future__ import annotations

from .config import Config
from .fetch.lp import Position, band_zone
from .store import Store


def source(pos: Position) -> str:
    """A position's own snapshot source, naming its pool so the pool's facts are a lookup away."""
    return f"lp:{pos.pool.lower()}:{pos.token_id}"


def zone(cfg: Config, pos: Position) -> int:
    """Where this read sits against the band edges: -1 lower, 1 upper, 0 clear.

    The fast lane compares a fresh zone with the stored one to decide whether to
    speak, and `record` writes the zone it stored. One definition, because two
    callers computing it separately is how a warning gets repeated.
    """
    return band_zone(
        pos.tick, pos.tick_lower, pos.tick_upper, cfg.thresholds.lp_range_warn_fraction
    )


def load_prior(store: Store, pos: Position) -> None:
    """Fill `was_in_range` and `prior_edge_zone` from what was stored last.

    Both stay None when nothing was ever stored, which is how the range rules
    tell "this is the first read" from "it was outside and has come back".
    """
    prev = store.latest_snapshot("in_range", source=source(pos))
    pos.was_in_range = bool(prev["value"]) if prev else None
    prev_zone = store.latest_snapshot("edge_zone", source=source(pos))
    pos.prior_edge_zone = int(prev_zone["value"]) if prev_zone else None


def record(store: Store, cfg: Config, pos: Position, observed_at: str) -> None:
    """Write the three rows the range rules read back on their next run.

    `edge_zone` is stored alongside the tick and the in-range bit because the
    near-edge warning is decided by comparing it with the previous read, not by
    the tick on its own.
    """
    row_source = source(pos)
    store.record_snapshot(row_source, "tick", pos.tick, "TICK", observed_at)
    store.record_snapshot(
        row_source, "in_range", 1 if pos.in_range else 0, "BOOL", observed_at
    )
    store.record_snapshot(row_source, "edge_zone", zone(cfg, pos), "ZONE", observed_at)
    # The band edges ride along so the dry-run report can say how close a
    # position came to an edge, not only whether it crossed one.
    store.record_snapshot(row_source, "tick_lower", pos.tick_lower, "TICK", observed_at)
    store.record_snapshot(row_source, "tick_upper", pos.tick_upper, "TICK", observed_at)
