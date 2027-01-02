"""Transient RPC answers from a load-balanced public node are retried."""

from __future__ import annotations

import pytest

from monitor.fetch import rpc


@pytest.fixture(autouse=True)
def clean_preferred():
    rpc.reset_preferred()
    yield
    rpc.reset_preferred()


class Reply:
    def __init__(self, payload, status=200):
        self.payload = payload
        self.status_code = status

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


def test_a_transport_error_reports_only_its_type(monkeypatch):
    keyed = "https://bsc-mainnet.nodereal.io/v1/secret-key-123"

    def refuse(url, json=None, timeout=None, headers=None):
        raise RuntimeError(f"403 Client Error: Forbidden for url: {url}")

    monkeypatch.setattr(rpc.requests, "post", refuse)
    monkeypatch.setattr(rpc.time, "sleep", lambda _seconds: None)

    with pytest.raises(rpc.RpcError) as exc:
        rpc.logs(keyed, "0xtoken", [], 1, 10, 5, retries=0)

    message = str(exc.value)
    assert "RuntimeError" in message
    assert "secret-key-123" not in message


def test_an_http_refusal_reports_only_the_status(monkeypatch):
    keyed = "https://rpc.example/v1/secret-key-123"
    scripted(monkeypatch, [Reply({"error": {"message": "archive token"}}, status=403)])

    with pytest.raises(rpc.RpcError) as exc:
        rpc.call(keyed, "eth_blockNumber", [], 5, retries=0)

    message = str(exc.value)
    assert "HTTP 403" in message
    assert "secret-key-123" not in message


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


def test_a_dead_endpoint_hands_the_read_to_the_next(monkeypatch):
    calls = scripted(
        monkeypatch,
        [Reply({}, status=503), Reply({"result": "0x10"})],
    )
    urls = ["https://dead.example", "https://alive.example"]

    assert rpc.call(urls, "eth_blockNumber", [], 5, retries=2) == "0x10"
    assert [url for url, _body in calls] == urls


def test_the_endpoint_that_answered_is_used_first_next_time(monkeypatch):
    calls = scripted(
        monkeypatch,
        [Reply({}, status=503), Reply({"result": "0x10"}), Reply({"result": "0x11"})],
    )
    urls = ["https://dead.example", "https://alive.example"]

    assert rpc.call(urls, "eth_blockNumber", [], 5) == "0x10"
    assert rpc.call(urls, "eth_blockNumber", [], 5) == "0x11"
    assert calls[1][0] == urls[1]
    assert calls[2][0] == urls[1]


def test_dead_endpoint_does_not_burn_its_transport_retries(monkeypatch):
    calls = scripted(
        monkeypatch,
        [
            Reply({}, status=503),
            Reply({}, status=503),
            Reply({"result": "0x10"}),
        ],
    )
    urls = ["https://dead-a.example", "https://dead-b.example", "https://alive.example"]

    assert rpc.call(urls, "eth_blockNumber", [], 5, retries=4) == "0x10"
    assert [url for url, _body in calls] == urls


def test_all_endpoints_failing_reports_no_url(monkeypatch):
    keyed = "https://rpc.example/v1/secret-key-123"
    other = "https://other.example/v1/secret-key-456"

    def refuse(url, json=None, timeout=None, headers=None):
        raise RuntimeError(f"403 Forbidden for url: {url}")

    monkeypatch.setattr(rpc.requests, "post", refuse)
    monkeypatch.setattr(rpc.time, "sleep", lambda _seconds: None)

    with pytest.raises(rpc.RpcError) as exc:
        rpc.call([keyed, other], "eth_blockNumber", [], 5, retries=0)

    message = str(exc.value)
    assert "all 2 endpoints failed" in message
    assert "RuntimeError" in message
    assert "secret-key" not in message


def test_a_bad_query_does_not_try_the_next_endpoint(monkeypatch):
    calls = scripted(
        monkeypatch,
        [Reply({"error": {"message": "invalid address"}})],
    )

    with pytest.raises(rpc.RpcError, match="invalid address"):
        rpc.call(
            ["https://a.example", "https://b.example"],
            "eth_call", [], 5, retries=4,
        )
    assert len(calls) == 1


def test_logs_fail_over_to_the_next_endpoint(monkeypatch):
    calls = scripted(
        monkeypatch,
        [Reply({}, status=403), Reply({"result": []})],
    )

    assert rpc.logs(
        ["https://one.example", "https://two.example"],
        "0xtoken", [], 1, 10, 5, retries=2,
    ) == []
    assert len(calls) == 2
