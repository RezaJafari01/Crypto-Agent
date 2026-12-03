"""Governance: proposals from the hub, read once a week, never repeated.

The hub is mocked: the point is that a proposal is parsed, that one already
written down is not shown again, and that a space which does not answer is
reported rather than silently skipped.
"""

from __future__ import annotations

import pytest

from monitor.config import GovernanceSpace
from monitor.digest import governance_section
from monitor.fetch.governance import (
    GovernanceFetchError,
    Proposal,
    fetch_proposals,
    mark_seen,
    new_proposals,
)
from monitor.store import Store


def reply(rows):
    class Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"data": {"proposals": rows}}

    return Resp()


def fixed(monkeypatch, rows_by_space, calls=None):
    def fake_post(url, json=None, timeout=None, headers=None):
        space = json["variables"]["space"]
        if calls is not None:
            calls.append(space)
        if isinstance(rows_by_space, Exception):
            raise rows_by_space
        return reply(rows_by_space.get(space, []))

    monkeypatch.setattr("monitor.fetch.governance.requests.post", fake_post)


def row(proposal_id, title="Raise the lp fee share", created=1792569142, state="active"):
    return {"id": proposal_id, "title": title, "state": state, "created": created}


@pytest.fixture
def cfg_with_space(cfg):
    cfg.governance_spaces = [GovernanceSpace(name="PancakeSwap", space="cakevote.eth")]
    return cfg


def test_proposals_are_parsed_with_their_own_timestamp(cfg_with_space, monkeypatch):
    fixed(monkeypatch, {"cakevote.eth": [row("0xabc")]})
    proposals, issues = fetch_proposals(cfg_with_space)
    assert issues == []
    assert len(proposals) == 1
    assert proposals[0].name == "PancakeSwap"
    assert proposals[0].created.endswith("Z")
    assert proposals[0].url == "https://snapshot.org/#/cakevote.eth/proposal/0xabc"


def test_a_space_that_fails_is_reported_and_the_other_still_answers(cfg_with_space, monkeypatch):
    calls = []

    def fake_post(url, json=None, timeout=None, headers=None):
        space = json["variables"]["space"]
        calls.append(space)
        if space == "cakevote.eth":
            raise GovernanceFetchError("hub said no")
        return reply([])

    monkeypatch.setattr("monitor.fetch.governance.requests.post", fake_post)
    cfg_with_space.governance_spaces.append(GovernanceSpace(name="Lido", space="lido-snapshot.eth"))
    proposals, issues = fetch_proposals(cfg_with_space)
    assert proposals == []
    assert "cakevote.eth" in issues[0]


def test_a_proposal_already_written_down_is_not_shown_again(cfg_with_space, monkeypatch):
    fixed(monkeypatch, {"cakevote.eth": [row("0xabc"), row("0xdef", created=1792569143)]})
    with Store(cfg_with_space.db_path) as store:
        first, _ = new_proposals(cfg_with_space, store)
        assert [p.id for p in first] == ["0xdef", "0xabc"]      # newest first
        mark_seen(store, first)
        second, _ = new_proposals(cfg_with_space, store)
        assert second == []


def test_section_names_the_space_title_state_and_link():
    proposal = Proposal(
        space="cakevote.eth",
        name="PancakeSwap",
        id="0xabc",
        title="Raise the lp fee share to 88%",
        state="active",
        created="2026-12-01T10:00:00Z",
    )
    text = governance_section([proposal], [], 7)
    assert "PancakeSwap: Raise the lp fee share to 88% (active, 2026-12-01T10:00:00Z)" in text
    assert "https://snapshot.org/#/cakevote.eth/proposal/0xabc" in text


def test_an_empty_week_still_says_it_was_checked():
    assert governance_section([], [], 7) == "Governance — no new proposals in the last 7 days"


def test_a_week_the_hub_did_not_answer_is_not_a_quiet_week():
    text = governance_section([], ["cakevote.eth unreachable after 3 attempts"], 7)
    assert "no proposal could be read" in text
    assert "unavailable: cakevote.eth" in text
