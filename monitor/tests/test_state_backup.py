"""Failure paths of the Worker state backup script used by both workflows."""

from __future__ import annotations

import importlib.util
import urllib.error
from pathlib import Path

import pytest

from monitor.store import Store

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "state_backup", ROOT / ".github" / "scripts" / "state_backup.py"
)
state_backup = importlib.util.module_from_spec(SPEC)
assert SPEC.loader
SPEC.loader.exec_module(state_backup)

URL = "https://example.test/state"


class FakeResponse:
    def __init__(self, body: bytes = b"", status: int = 200):
        self.body = body
        self.status = status

    def read(self, size: int = -1) -> bytes:
        return self.body if size < 0 else self.body[:size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def make_db(path: Path) -> bytes:
    with Store(path) as store:
        store.record_snapshot(
            "defillama", "USDT", 1.0, "USD", "2026-12-20T00:00:00Z"
        )
    return path.read_bytes()


@pytest.fixture
def output(tmp_path, monkeypatch):
    path = tmp_path / "github-output"
    path.write_text("", encoding="utf-8")
    monkeypatch.setenv("GITHUB_OUTPUT", str(path))
    monkeypatch.setenv("STATE_BACKUP_URL", URL)
    monkeypatch.setenv("STATE_AUDIENCE", "crypto-monitor-state")
    monkeypatch.setattr(state_backup, "_github_token", lambda: "test-token")
    return path


def test_restore_writes_a_valid_backup_and_marks_success(tmp_path, output, monkeypatch):
    data = make_db(tmp_path / "source.db")
    calls = []

    def fake_open(url, *, token, method="GET", body=None):
        calls.append((url, token, method))
        return FakeResponse(data)

    monkeypatch.setattr(state_backup, "_open_url", fake_open)
    destination = tmp_path / "monitor.db"
    state_backup.restore(destination)

    assert destination.read_bytes() == data
    assert calls == [(URL, "test-token", "GET")]
    assert "failed=false" in output.read_text(encoding="utf-8")
    assert "restored=true" in output.read_text(encoding="utf-8")


def test_a_missing_backup_is_not_a_restore_failure(tmp_path, output, monkeypatch):
    def fake_open(*args, **kwargs):
        raise urllib.error.HTTPError(URL, 404, "not found", {}, None)

    monkeypatch.setattr(state_backup, "_open_url", fake_open)
    destination = tmp_path / "monitor.db"
    state_backup.restore(destination)

    assert not destination.exists()
    assert "failed=false" in output.read_text(encoding="utf-8")
    assert "restored=false" in output.read_text(encoding="utf-8")


@pytest.mark.parametrize("kind", ["no-token", "http-500", "empty", "corrupt"])
def test_a_failed_restore_leaves_no_file_and_blocks_upload(
    tmp_path, output, monkeypatch, kind
):
    destination = tmp_path / "monitor.db"
    destination.write_bytes(b"stale")  # cleanup removes any pre-existing file
    if kind == "no-token":
        def no_token():
            raise RuntimeError("no OIDC token request is available")

        monkeypatch.setattr(state_backup, "_github_token", no_token)
    else:
        def fake_open(*args, **kwargs):
            if kind == "http-500":
                raise urllib.error.HTTPError(URL, 500, "server error", {}, None)
            if kind == "empty":
                return FakeResponse(b"")
            return FakeResponse(b"not a sqlite database")

        monkeypatch.setattr(state_backup, "_open_url", fake_open)

    state_backup.restore(destination)

    assert not destination.exists()
    assert not (tmp_path / "monitor.db.restore").exists()
    assert "failed=true" in output.read_text(encoding="utf-8")
    assert "restored=false" in output.read_text(encoding="utf-8")


def test_upload_validates_then_puts_the_database(tmp_path, output, monkeypatch):
    data = make_db(tmp_path / "monitor.db")
    calls = []

    def fake_open(url, *, token, method="GET", body=None):
        calls.append((url, token, method, body))
        return FakeResponse(status=204)

    monkeypatch.setattr(state_backup, "_open_url", fake_open)
    state_backup.upload(tmp_path / "monitor.db")

    assert calls == [(URL, "test-token", "PUT", data)]


def test_upload_rejects_empty_and_corrupt_databases(tmp_path, monkeypatch):
    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not a sqlite database")
    monkeypatch.setattr(state_backup, "_github_token", lambda: "test-token")
    calls = []

    def fake_open(*args, **kwargs):
        calls.append(args)
        return FakeResponse(status=204)

    monkeypatch.setattr(state_backup, "_open_url", fake_open)
    for path in (empty, corrupt):
        state_backup.upload(path)

    assert calls == []


def test_upload_refuses_an_oversized_database_loudly(tmp_path, monkeypatch, capsys):
    valid = tmp_path / "valid.db"
    make_db(valid)
    monkeypatch.setattr(state_backup, "_github_token", lambda: "test-token")
    monkeypatch.setattr(state_backup, "MAX_STATE_BYTES", 10)
    calls = []

    def fake_open(*args, **kwargs):
        calls.append(args)
        return FakeResponse(status=204)

    monkeypatch.setattr(state_backup, "_open_url", fake_open)
    with pytest.raises(state_backup.BackupTooLarge):
        state_backup.upload(valid)
    assert calls == []

    # The command fails the step with an error line, so the job turns red and
    # its failure message reaches Telegram instead of a quiet run-page warning.
    assert state_backup.main(["state_backup.py", "upload", str(valid)]) == 1
    out = capsys.readouterr().out
    assert "::error::state backup refused" in out
    assert calls == []


def test_upload_warns_instead_of_raising_when_the_put_fails(
    tmp_path, output, monkeypatch, capsys
):
    make_db(tmp_path / "monitor.db")

    def fake_open(*args, **kwargs):
        raise urllib.error.HTTPError(URL, 500, "server error", {}, None)

    monkeypatch.setattr(state_backup, "_open_url", fake_open)
    state_backup.upload(tmp_path / "monitor.db")

    assert "state backup upload failed: HTTP 500" in capsys.readouterr().out


def test_upload_warns_when_there_is_no_oidc_token(tmp_path, monkeypatch, capsys):
    make_db(tmp_path / "monitor.db")

    def no_token():
        raise RuntimeError("no OIDC token request is available")

    monkeypatch.setattr(state_backup, "_github_token", no_token)
    state_backup.upload(tmp_path / "monitor.db")

    assert "state backup skipped: no OIDC token request" in capsys.readouterr().out


def test_restore_falls_back_to_the_previous_slot_when_the_newest_is_bad(
    tmp_path, output, monkeypatch, capsys
):
    data = make_db(tmp_path / "source.db")
    calls = []

    def fake_open(url, *, token, method="GET", body=None):
        calls.append(url)
        if url == URL:
            return FakeResponse(b"not a sqlite database")
        return FakeResponse(data)

    monkeypatch.setattr(state_backup, "_open_url", fake_open)
    destination = tmp_path / "monitor.db"
    state_backup.restore(destination)

    assert destination.read_bytes() == data
    assert calls == [URL, URL + "?slot=prev"]
    out = capsys.readouterr().out
    assert (
        "newest backup unusable (database check failed: file is not a database);"
        " restored the previous one"
    ) in out
    assert "restored=true" in output.read_text(encoding="utf-8")


def test_restore_falls_back_when_the_newest_slot_is_missing(
    tmp_path, output, monkeypatch
):
    data = make_db(tmp_path / "source.db")

    def fake_open(url, *, token, method="GET", body=None):
        if url == URL:
            raise urllib.error.HTTPError(url, 404, "not found", {}, None)
        return FakeResponse(data)

    monkeypatch.setattr(state_backup, "_open_url", fake_open)
    destination = tmp_path / "monitor.db"
    state_backup.restore(destination)

    assert destination.read_bytes() == data
    assert "restored=true" in output.read_text(encoding="utf-8")


def test_restore_fails_when_both_slots_are_bad(tmp_path, output, monkeypatch, capsys):
    def fake_open(url, *, token, method="GET", body=None):
        return FakeResponse(b"not a sqlite database")

    monkeypatch.setattr(state_backup, "_open_url", fake_open)
    destination = tmp_path / "monitor.db"
    state_backup.restore(destination)

    assert not destination.exists()
    assert "state restore failed" in capsys.readouterr().out
    assert "failed=true" in output.read_text(encoding="utf-8")
