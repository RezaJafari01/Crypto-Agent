"""The daily live check: what counts as a warning, and what counts as a failure.

One delisted token must not keep the job red, so its missing price is a WARN and
the job exits 0. A price source that answers nothing is a FAIL and exits 1. Every
failed check also puts one ::error:: line on the run page.

No network: every check that reads a live endpoint is replaced here.
"""

from __future__ import annotations

import pytest

from monitor import livecheck
from monitor.fetch.prices import PriceFetchError, Quote

ONE_PRICE = [Quote(symbol="WBNB", price=600.5, observed_at="2026-12-12T00:00:00Z")]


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
    monkeypatch.setattr(livecheck, "check_rpc", lambda: ("ok", "chain 56 at block 1"))
    monkeypatch.setattr(livecheck, "check_wallet_logs", lambda _cfg: ("ok", "0 logs"))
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
    monkeypatch.setattr(livecheck, "check_rpc", lambda: ("fail", "rpc answered chain 1"))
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
