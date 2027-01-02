"""The daily live check: what counts as a warning, and what counts as a failure.

One delisted token must not keep the job red, so its missing price is a WARN and
the job exits 0. A price source that answers nothing is a FAIL and exits 1. Every
failed check also puts one ::error:: line on the run page.

The t-bill and the lp position count must both answer: a source that stopped
answering in the expected shape is seen here, before a poll needs it.

No network: every check that reads a live endpoint is replaced here.
"""

from __future__ import annotations

import dataclasses
import json

import pytest
import websocket

from monitor import livecheck
from monitor.fetch.lp import LPFetchError
from monitor.fetch.prices import PriceFetchError, Quote
from monitor.fetch.yields import YieldFetchError

ONE_PRICE = [Quote(symbol="WBNB", price=600.5, observed_at="2026-12-12T00:00:00Z")]
ONE_BILL = ("2026-12-12", 0.0385)   # 3.85%, a plain 3-month bill reading


def state_of(report: str, name: str) -> str:
    """The state word for one check, whatever the rest of the column layout is."""
    states = set(livecheck.DISPLAY.values())
    for line in report.splitlines():
        if line.startswith(name + " "):
            word = next((w for w in line[len(name) :].split() if w in states), None)
            if word:
                return word
    raise AssertionError(f"no summary line for {name!r}: {report!r}")


@pytest.fixture
def summary(tmp_path, monkeypatch):
    """A step summary file this test can read back, as GitHub would write it."""
    path = tmp_path / "step-summary.md"
    path.write_text("", encoding="utf-8")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(path))
    return path


@pytest.fixture
def quiet_checks(monkeypatch, cfg):
    """The reads that are not under test: they answer, and say nothing.

    A test that overrides one of them does so after this fixture has run.
    """
    monkeypatch.setattr(livecheck, "load_config", lambda: cfg)
    monkeypatch.setattr(livecheck, "fetch_prices", lambda _cfg: (ONE_PRICE, []))
    monkeypatch.setattr(livecheck, "check_rpc", lambda _cfg: ("ok", "chain 56 at block 1"))
    monkeypatch.setattr(livecheck, "check_wallet_logs", lambda _cfg: ("ok", "0 logs"))
    monkeypatch.setattr(livecheck, "check_tbill", lambda _cfg: ("ok", "3-month bill 3.85%"))
    monkeypatch.setattr(livecheck, "check_positions", lambda _cfg: ("ok", "4 of 4 lp positions read"))
    monkeypatch.setattr(livecheck, "check_stream", lambda _cfg: ("ok", "stream ok"))
    monkeypatch.setattr(livecheck, "check_telegram", lambda: ("skip", "no token"))


def test_a_missing_token_price_is_a_warning_not_a_failure(
    monkeypatch, quiet_checks, summary, capsys
):
    """DefiLlama still answers; one token left its list. The job must stay green."""
    monkeypatch.setattr(livecheck, "fetch_prices", lambda _cfg: (ONE_PRICE, ["DEADCOIN"]))

    assert livecheck.main() == 0

    printed = capsys.readouterr().out
    assert "::warning::prices:" in printed
    assert "DEADCOIN" in printed
    assert "::error::" not in printed
    report = summary.read_text(encoding="utf-8")
    assert state_of(report, "prices") == "WARN"
    assert "FAIL" not in report


def test_a_total_price_failure_is_a_failure(monkeypatch, quiet_checks, summary, capsys):
    def no_prices(_cfg):
        raise PriceFetchError("defillama returned no usable prices for 9 tokens")

    monkeypatch.setattr(livecheck, "fetch_prices", no_prices)

    assert livecheck.main() == 1

    printed = capsys.readouterr().out
    assert "::error::prices: defillama failed: defillama returned no usable prices" in printed
    report = summary.read_text(encoding="utf-8")
    assert state_of(report, "prices") == "FAIL"


def test_each_failed_check_prints_one_error_line(monkeypatch, quiet_checks, summary, capsys):
    """Two red checks, two annotations, one line each: the run page names both."""
    monkeypatch.setattr(livecheck, "check_rpc", lambda _cfg: ("fail", "rpc answered chain 1"))
    monkeypatch.setattr(
        livecheck, "check_wallet_logs", lambda _cfg: ("fail", "eth_getLogs refused")
    )

    assert livecheck.main() == 1

    errors = [line for line in capsys.readouterr().out.splitlines() if line.startswith("::error::")]
    assert errors == [
        "::error::bsc rpc: rpc answered chain 1",
        "::error::wallet logs: eth_getLogs refused",
    ]
    assert state_of(summary.read_text(encoding="utf-8"), "prices") == "ok"


# ------------------------------------------------------------------ t-bill
def test_tbill_from_the_first_source_is_ok(cfg, monkeypatch):
    first = cfg.tbill_sources[0]
    monkeypatch.setattr(livecheck, "latest_tbill", lambda _cfg: (first, *ONE_BILL))

    state, detail = livecheck.check_tbill(cfg)

    assert state == "ok"
    assert detail == f"3-month bill 3.85% for 2026-12-12 from {first}"


def test_tbill_from_the_fallback_source_is_a_warning(cfg, monkeypatch):
    first = cfg.tbill_sources[0]
    other = "fred" if first != "fred" else "yieldwatch"
    monkeypatch.setattr(livecheck, "latest_tbill", lambda _cfg: (other, *ONE_BILL))

    state, detail = livecheck.check_tbill(cfg)

    assert state == "warn"
    assert f"from {other}" in detail
    assert f"{first} was tried first" in detail


def test_a_tbill_that_no_source_answers_is_a_failure(cfg, monkeypatch):
    def down(_cfg):
        raise YieldFetchError("yieldwatch: 503; fred: 503")

    monkeypatch.setattr(livecheck, "latest_tbill", down)

    state, detail = livecheck.check_tbill(cfg)

    assert state == "fail"
    assert detail.startswith("t-bill failed: ")
    assert "yieldwatch: 503" in detail


def test_a_tbill_failure_turns_the_job_red(monkeypatch, quiet_checks, capsys):
    monkeypatch.setattr(
        livecheck, "check_tbill", lambda _cfg: ("fail", "t-bill failed: all sources down")
    )

    assert livecheck.main() == 1
    assert "::error::t-bill: t-bill failed: all sources down" in capsys.readouterr().out


# ------------------------------------------------------------ lp positions
def test_every_lp_venue_read_is_ok(cfg, monkeypatch, position):
    cfg = dataclasses.replace(cfg, venues=[{"kind": "lp"}, {"kind": "lp"}])
    monkeypatch.setattr(
        livecheck,
        "fetch_positions",
        lambda _cfg: ([position(token_id=4392016), position(token_id=4391533)], []),
    )

    state, detail = livecheck.check_positions(cfg)

    assert state == "ok"
    assert detail == "2 of 2 lp positions read"


def test_a_short_position_count_is_a_failure(cfg, monkeypatch, position):
    cfg = dataclasses.replace(
        cfg, venues=[{"kind": "lp", "token_id": 4392016}, {"kind": "lp", "token_id": 4391533}]
    )
    issue = "#…2016 unavailable as of 2026-12-15T00:00:00Z: rpc timeout"
    monkeypatch.setattr(livecheck, "fetch_positions", lambda _cfg: ([position()], [issue]))

    state, detail = livecheck.check_positions(cfg)

    assert state == "fail"
    assert detail.startswith("1 of 2 lp positions read: ")
    assert issue in detail
    assert "4392016" not in detail


def test_no_position_read_is_a_failure(cfg, monkeypatch):
    cfg = dataclasses.replace(cfg, venues=[{"kind": "lp", "token_id": 4392016}])

    def none_read(_cfg):
        raise LPFetchError("#…2016 unavailable as of 2026-12-15T00:00:00Z: rpc timeout")

    monkeypatch.setattr(livecheck, "fetch_positions", none_read)

    state, detail = livecheck.check_positions(cfg)

    assert state == "fail"
    assert detail.startswith("lp read failed: #…2016")
    assert "4392016" not in detail


def test_no_lp_venue_is_a_skip(cfg, monkeypatch):
    def should_not_run(_cfg):
        raise AssertionError("fetch_positions must not run with no lp venue")

    monkeypatch.setattr(livecheck, "fetch_positions", should_not_run)

    state, detail = livecheck.check_positions(cfg)

    assert state == "skip"
    assert "no lp venue" in detail


def test_a_position_failure_turns_the_job_red(monkeypatch, quiet_checks, capsys):
    monkeypatch.setattr(
        livecheck, "check_positions", lambda _cfg: ("fail", "1 of 4 lp positions read: x")
    )

    assert livecheck.main() == 1
    assert "::error::lp positions: 1 of 4 lp positions read: x" in capsys.readouterr().out


# ------------------------------------------------------------------ stream
SWAP_TOPIC = "0x19b47279256b2a23a1665c810c8d55a1758940ee09377d4f8d26497a3577dc83"


def _swap_notification(tick=4391):
    data = "0x" + ("0" * 64) * 4 + f"{tick:064x}" + ("0" * 64) * 2
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "method": "eth_subscription",
            "params": {"result": {"topics": [SWAP_TOPIC], "data": data}},
        }
    )


class FakeStreamSocket:
    """A websocket that answers the subscribe call, then plays its replies."""

    def __init__(self, replies=(), refuse=False):
        self.replies = list(replies)
        self.refuse = refuse
        self.sent = []
        self.closed = False

    def send(self, text):
        self.sent.append(text)

    def settimeout(self, value):
        pass

    def recv(self):
        if self.refuse or not self.replies:
            raise websocket.WebSocketTimeoutException("timeout")
        return self.replies.pop(0)

    def close(self):
        self.closed = True


def test_stream_check_reports_a_swap_frame(cfg, monkeypatch, position):
    socket = FakeStreamSocket(
        [
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": "0xsub"}),
            _swap_notification(),
        ]
    )
    monkeypatch.setattr(livecheck, "fetch_positions", lambda _cfg: ([position()], []))
    monkeypatch.setattr(livecheck.websocket, "create_connection", lambda *a, **k: socket)

    state, detail = livecheck.check_stream(cfg)

    assert state == "ok"
    assert detail.startswith("subscribed and saw a Swap frame via wss://")
    assert socket.closed


def test_stream_check_warns_when_the_socket_stays_quiet(cfg, monkeypatch, position):
    socket = FakeStreamSocket(
        [json.dumps({"jsonrpc": "2.0", "id": 1, "result": "0xsub"})],
    )
    monkeypatch.setattr(livecheck, "STREAM_FRAME_SECONDS", 0.05)
    monkeypatch.setattr(livecheck, "fetch_positions", lambda _cfg: ([position()], []))
    monkeypatch.setattr(livecheck.websocket, "create_connection", lambda *a, **k: socket)

    state, detail = livecheck.check_stream(cfg)

    assert state == "warn"
    assert "saw no Swap frame" in detail
    assert "may be silent" in detail


def test_stream_check_fails_when_every_endpoint_refuses(cfg, monkeypatch, position):
    def refuse(*args, **kwargs):
        raise OSError("connection refused at wss://bsc.drpc.org/secret-key")

    monkeypatch.setattr(livecheck, "fetch_positions", lambda _cfg: ([position()], []))
    monkeypatch.setattr(livecheck.websocket, "create_connection", refuse)

    state, detail = livecheck.check_stream(cfg)

    assert state == "fail"
    assert "stream could not subscribe:" in detail
    assert "OSError: connection refused" in detail
    assert "secret-key" not in detail


def test_stream_check_is_skipped_when_disabled(cfg, monkeypatch):
    cfg = dataclasses.replace(
        cfg, lp_stream=dataclasses.replace(cfg.lp_stream, enabled=False)
    )

    def no_fetch(_cfg):
        raise AssertionError("fetch_positions must not run when the stream is off")

    monkeypatch.setattr(livecheck, "fetch_positions", no_fetch)

    state, detail = livecheck.check_stream(cfg)

    assert state == "skip"
    assert "lp_stream.enabled is false" in detail
