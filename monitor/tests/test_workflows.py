"""The scheduled workflows: who runs which command, and with which settings.

A workflow is not exercised by the suite, so a missing environment variable shows
up as a red or quiet run instead of a red test. Two of those have already
happened here: the live check was missing the position ids, and nothing passed
HEARTBEAT_URL, so the dead-man's switch was never armed in the cloud. These tests
name what each scheduled job must carry.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
SECRET_RE = re.compile(r"\$\{\{\s*secrets\.([A-Z0-9_]+)\s*\}\}")

# The settings each scheduled job must hand to the program, by workflow file.
# Optional ones are listed where the job reads them: HEARTBEAT_URL is skipped
# when it is empty, and OPENAI_API_KEY falls back to the template.
REQUIRED = {
    "monitor-alerts.yml": (
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "MONITOR_WALLET_ADDRESS",
        "MONITOR_LP_TOKEN_IDS",
        "HEARTBEAT_URL",
    ),
    "monitor-digest.yml": (
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "MONITOR_WALLET_ADDRESS",
        "MONITOR_LP_TOKEN_IDS",
        "HEARTBEAT_URL",
    ),
    "monitor-live-check.yml": (
        "TELEGRAM_BOT_TOKEN",
        "MONITOR_WALLET_ADDRESS",
        "MONITOR_LP_TOKEN_IDS",
    ),
}


def text(name: str) -> str:
    return (WORKFLOWS / name).read_text(encoding="utf-8")


def workflow(name: str) -> dict:
    return yaml.safe_load(text(name))


def env_names(name: str) -> set[str]:
    """Every name the file sets from a secret, however the job nests it."""
    return set(SECRET_RE.findall(text(name)))


def commands(name: str) -> list[str]:
    """The shell command of every step in the file, in order."""
    found: list[str] = []
    for job in (workflow(name).get("jobs") or {}).values():
        for step in job.get("steps") or []:
            if isinstance(step.get("run"), str):
                found.append(" ".join(step["run"].split()))
    return found


def test_each_scheduled_job_passes_what_it_reads():
    for name, needed in REQUIRED.items():
        passed = env_names(name)
        missing = [var for var in needed if var not in passed]
        assert not missing, f"{name} does not pass: {', '.join(missing)}"


def test_the_poll_runs_the_poll_and_not_the_socket():
    """`watch` holds a socket until killed, so a job that ends would leave gaps."""
    runs = commands("monitor-alerts.yml")
    assert any(cmd.endswith("monitor once") for cmd in runs)
    assert not any("monitor watch" in cmd for cmd in runs)


def test_the_digest_job_is_the_one_that_sends_the_digest():
    """Without this job, held alerts are written and never collected."""
    runs = commands("monitor-digest.yml")
    digest = [cmd for cmd in runs if " monitor digest" in cmd]
    assert digest, "monitor-digest.yml never runs `monitor digest`"
    assert all("--if-due" in cmd for cmd in digest)


def test_the_digest_job_restores_the_same_database_the_poll_saves():
    """One prefix for both, or the digest reads a database the poll never wrote."""
    poll = text("monitor-alerts.yml")
    digest = text("monitor-digest.yml")
    for body in (poll, digest):
        assert "restore-keys: |\n            monitor-db-" in body
        assert "key: monitor-db-${{ github.run_id }}-${{ github.run_attempt }}" in body


def test_the_state_cache_chain_is_restore_then_run_then_save():
    """A broken chain (wrong path, wrong prefix, save skipped) resets rules."""
    path = "monitor/data/monitor.db"
    for name in ("monitor-alerts.yml", "monitor-digest.yml"):
        jobs = workflow(name)["jobs"]
        assert len(jobs) == 1, name
        steps = next(iter(jobs.values()))["steps"]
        restore_at = next(
            i for i, s in enumerate(steps)
            if str(s.get("uses", "")).startswith("actions/cache/restore@")
        )
        save_at = next(
            i for i, s in enumerate(steps)
            if str(s.get("uses", "")).startswith("actions/cache/save@")
        )
        run_at = next(i for i, s in enumerate(steps) if isinstance(s.get("run"), str))
        assert restore_at < run_at < save_at, name
        restore, save = steps[restore_at], steps[save_at]
        assert restore["with"]["path"] == path, name
        assert save["with"]["path"] == path, name
        prefix = restore["with"]["restore-keys"].strip()
        assert prefix.endswith("-"), name
        assert restore["with"]["key"].startswith(prefix), name
        assert save["with"]["key"].startswith(prefix), name
        assert restore["with"]["key"] == save["with"]["key"], name
        condition = str(save.get("if", ""))
        assert "always()" in condition, name
        assert f"hashFiles('{path}')" in condition, name


def test_the_two_jobs_that_share_a_database_do_not_run_at_once():
    groups = {
        name: workflow(name)["concurrency"]["group"]
        for name in ("monitor-alerts.yml", "monitor-digest.yml")
    }
    assert len(set(groups.values())) == 1, groups


def test_the_live_check_stays_out_of_pull_request_checks():
    """A slow public endpoint must never block a merge, so no PR trigger."""
    wf = workflow("monitor-live-check.yml")
    triggers = wf.get("on", wf.get(True, {}))   # YAML reads a bare `on` as True
    assert "pull_request" not in triggers
    assert "pull_request_target" not in triggers
    assert "schedule" in triggers
    assert "workflow_dispatch" in triggers
