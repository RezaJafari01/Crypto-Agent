#!/usr/bin/env python3
"""Restore or upload the monitor state database through the Worker.

This uses only the Python standard library, so it runs before dependencies are
installed. Authentication uses the workflow's short-lived GitHub OIDC token.
The token is never printed.

The Worker keeps two slots: the newest upload and the one before it. A restore
reads the newest first and falls back to the previous slot when the newest is
missing, empty or fails its check.

A restore that cannot fetch or validate a backup writes `failed=true` to the
step output and leaves no database file. The save and upload steps use that
output to skip the run, so a failed restore cannot overwrite a good backup or
cache entry with a fresh database.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

MAX_STATE_BYTES = 10 * 1024 * 1024
TIMEOUT_SECONDS = 60
# Tables a backup must already have. Newer tables (runs, digests) are created
# by Store on the next open, so a backup made before them still restores.
TABLES = ("snapshots", "fetch_status", "alerts", "sends", "rule_state")


class BackupTooLarge(Exception):
    """The database is over the backup limit. This will not clear by itself."""


def _warn(message: str) -> None:
    print(f"::warning::{message}", flush=True)


def _set_output(**values: str) -> None:
    output = os.environ.get("GITHUB_OUTPUT")
    if not output:
        return
    with open(output, "a", encoding="utf-8") as handle:
        for name, value in values.items():
            handle.write(f"{name}={value}\n")


def _backup_url() -> str:
    url = os.environ.get("STATE_BACKUP_URL", "").strip()
    if not url:
        raise RuntimeError("STATE_BACKUP_URL is not set")
    return url


def _github_token() -> str:
    request_url = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL", "")
    request_token = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "")
    audience = os.environ.get("STATE_AUDIENCE", "crypto-monitor-state")
    if not request_url or not request_token:
        raise RuntimeError("no OIDC token request is available")
    separator = "&" if "?" in request_url else "?"
    url = f"{request_url}{separator}{urllib.parse.urlencode({'audience': audience})}"
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"bearer {request_token}",
            "Accept": "application/json",
            "User-Agent": "crypto-monitor-state",
        },
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        payload = json.load(response)
    value = payload.get("value") if isinstance(payload, dict) else None
    if not isinstance(value, str) or not value:
        raise RuntimeError("OIDC response had no token")
    return value


def _open_url(
    url: str,
    *,
    token: str,
    method: str = "GET",
    body: bytes | None = None,
):
    headers = {
        "Authorization": f"Bearer {token}",
        "User-Agent": "crypto-monitor-state",
    }
    if method == "PUT":
        headers["Content-Type"] = "application/octet-stream"
    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    return urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS)


def _validate_db(path: Path) -> str | None:
    """Return a short reason when the file is not a usable state database."""
    uri = f"file:{urllib.parse.quote(str(path.resolve()))}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        return f"not a readable database: {exc}"
    try:
        check = conn.execute("PRAGMA quick_check").fetchone()
        if not check or check[0] != "ok":
            return "database integrity check failed"
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        missing = sorted(set(TABLES) - tables)
        if missing:
            return f"database is missing tables: {', '.join(missing)}"
        if not any(
            conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
            for table in TABLES
        ):
            return "database has no rows"
        return None
    except sqlite3.Error as exc:
        return f"database check failed: {exc}"
    finally:
        conn.close()


def _slot_url(base: str, slot: str) -> str:
    """The backup URL for a slot; an empty slot means the newest one."""
    if not slot:
        return base
    separator = "&" if "?" in base else "?"
    return f"{base}{separator}slot={urllib.parse.quote(slot)}"


def restore(destination: Path) -> None:
    """Download and validate the backup. Never raise for a restore failure.

    The newest slot is tried first. If it is missing or fails its check, the
    previous slot is tried before the restore is called failed: one bad upload
    (a stale database from an old cache entry, or one that passes the quick
    check and is still wrong) does not leave the run with nothing to restore.
    """
    destination = Path(destination)
    temporary = destination.with_name(destination.name + ".restore")
    try:
        token = _github_token()
        base = _backup_url()
        problems: list[str] = []
        missing = 0
        for slot in ("", "prev"):
            try:
                with _open_url(_slot_url(base, slot), token=token) as response:
                    body = response.read(MAX_STATE_BYTES + 1)
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    missing += 1
                    continue
                problems.append(f"download failed: HTTP {exc.code}")
                continue
            if not body:
                problems.append("backup is empty")
                continue
            if len(body) > MAX_STATE_BYTES:
                problems.append("backup is larger than 10 MB")
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_bytes(body)
            problem = _validate_db(temporary)
            if problem:
                problems.append(problem)
                continue
            os.replace(temporary, destination)
            if slot == "prev":
                reason = problems[-1] if problems else "missing"
                _warn(f"newest backup unusable ({reason}); restored the previous one")
            print("state restored from the Worker backup")
            _set_output(failed="false", restored="true")
            return
        if missing == 2:
            print("no Worker backup exists yet")
            _set_output(failed="false", restored="false")
            return
        raise RuntimeError("; ".join(problems) or "no usable backup")
    except Exception as exc:
        _warn(f"state restore failed: {exc}")
        for suffix in ("", ".restore", "-wal", "-shm"):
            path = destination.with_name(destination.name + suffix)
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        _set_output(failed="true", restored="false")


def upload(source: Path) -> None:
    """Upload a validated database.

    A missing, empty or unreadable file is skipped with a warning, and a
    network or HTTP failure is a warning too: the cache still holds the state.
    A database over MAX_STATE_BYTES is an error instead, because the backup
    would stop permanently while the state keeps growing; the step fails and
    the job's failure message says so.
    """
    source = Path(source)
    if not source.exists():
        _warn("state backup skipped: no database file")
        return
    size = source.stat().st_size
    if size == 0:
        _warn("state backup skipped: database is empty")
        return
    if size > MAX_STATE_BYTES:
        raise BackupTooLarge(
            f"state backup refused: database is {size} bytes, larger than the"
            f" {MAX_STATE_BYTES} byte limit; snapshot pruning is not keeping"
            " the database small enough"
        )
    try:
        problem = _validate_db(source)
        if problem:
            _warn(f"state backup skipped: {problem}")
            return
        body = source.read_bytes()
        token = _github_token()
    except Exception as exc:
        _warn(f"state backup skipped: {exc}")
        return
    try:
        with _open_url(
            _backup_url(), token=token, method="PUT", body=body
        ) as response:
            if not 200 <= response.status < 300:
                _warn(f"state backup upload failed: HTTP {response.status}")
                return
    except urllib.error.HTTPError as exc:
        _warn(f"state backup upload failed: HTTP {exc.code}")
        return
    except Exception as exc:
        _warn(f"state backup upload failed: {exc}")
        return
    print("state backup uploaded")


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[1] not in ("restore", "upload"):
        print("usage: state_backup.py restore|upload PATH", file=sys.stderr)
        return 2
    path = Path(argv[2])
    if argv[1] == "restore":
        restore(path)
    else:
        try:
            upload(path)
        except BackupTooLarge as exc:
            print(f"::error::{exc}", flush=True)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
