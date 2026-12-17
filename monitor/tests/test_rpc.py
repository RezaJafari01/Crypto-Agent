"""Transient RPC answers from a load-balanced public node are retried."""

from __future__ import annotations

import pytest

from monitor.fetch import rpc


class Reply:
    def __init__(self, payload, status=200):
        self.payload = payload
        self.status = status

    def raise_for_status(self):
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")

    def json(self):
        return self.payload


def scripted(monkeypatch, replies):
    calls = []

    def fake_post(url, json=None, timeout=None, headers=None):
        calls.append((url, json))
        return replies[len(calls) - 1]

    monkeypatch.setattr(rpc.requests, "post", fake_post)
    monkeypatch.setattr(rpc.time, "sleep", lambda _seconds: None)
    return calls


def test_logs_retries_a_pruned_history_error_until_another_node_answers(monkeypatch):
    calls = scripted(
        monkeypatch,
        [
            Reply({"error": {"message": "pruned history unavailable"}}),
            Reply({"result": []}),
        ],
    )

    assert rpc.logs("https://bsc.example", "0xtoken", [], 1, 10, 5, retries=2) == []
    assert len(calls) == 2


def test_logs_does_not_retry_a_bad_query(monkeypatch):
    calls = scripted(
        monkeypatch, [Reply({"error": {"message": "invalid address"}})]
    )

    with pytest.raises(rpc.RpcError, match="invalid address"):
        rpc.logs("https://bsc.example", "not-an-address", [], 1, 10, 5, retries=4)
    assert len(calls) == 1


def test_call_retries_a_rate_limit_error(monkeypatch):
    calls = scripted(
        monkeypatch,
        [
            Reply({"error": {"message": "rate limit exceeded"}}),
            Reply({"result": "0x10"}),
        ],
    )

    assert rpc.call("https://bsc.example", "eth_blockNumber", [], 5, retries=2) == "0x10"
    assert len(calls) == 2
