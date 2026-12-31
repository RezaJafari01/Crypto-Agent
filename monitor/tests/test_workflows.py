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
        "MONITOR_WALLET_EVENTS_RPC_URL",
    ),
    "monitor-digest.yml": (
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "MONITOR_WALLET_ADDRESS",
        "MONITOR_LP_TOKEN_IDS",
        "DIGEST_HEARTBEAT_URL",
    ),
    "monitor-live-check.yml": (
        "TELEGRAM_BOT_TOKEN",
        "MONITOR_WALLET_ADDRESS",
        "MONITOR_LP_TOKEN_IDS",
        "MONITOR_WALLET_EVENTS_RPC_URL",
    ),
    "monitor-stream.yml": (
        "MONITOR_WALLET_ADDRESS",
        "MONITOR_LP_TOKEN_IDS",
        "MONITOR_WALLET_EVENTS_RPC_URL",
        "STREAM_HEARTBEAT_URL",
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


def test_the_state_cache_chain_is_restore_then_run_then_save():
    """A broken chain (wrong path, prefix or save step) resets the rule state."""
    path = "monitor/data/monitor.db"
    prefix = "monitor-db-"
    key = "monitor-db-${{ github.run_id }}-${{ github.run_attempt }}"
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
        run_at = next(
            i for i, s in enumerate(steps)
            if isinstance(s.get("run"), str) and "python -m monitor" in s["run"]
        )
        drop_at = next(
            i for i, s in enumerate(steps)
            if isinstance(s.get("run"), str) and "store.last_written()" in s["run"]
        )
        assert restore_at < run_at < drop_at < save_at, name
        restore, save = steps[restore_at], steps[save_at]
        assert restore["with"]["path"] == path, name
        assert save["with"]["path"] == path, name
        assert restore["with"]["restore-keys"].strip() == prefix, name
        assert restore["with"]["key"] == key, name
        assert save["with"]["key"] == key, name
        condition = str(save.get("if", ""))
        assert "always()" in condition, name
        assert f"hashFiles('{path}')" in condition, name
        assert "steps.validate_state.outcome == 'success'" in condition, name
        assert "steps.restore_state.outputs.failed != 'true'" in condition, name
        drop = steps[drop_at]
        assert drop.get("id") == "validate_state", name
        assert "always()" in str(drop.get("if", "")), name
        assert f"hashFiles('{path}')" in str(drop.get("if", "")), name
        assert "os.remove" in drop["run"], name


def test_every_scheduled_job_reports_a_failure_to_telegram():
    """A crash before the monitor's own heartbeat must still reach the chat."""
    for name in ("monitor-alerts.yml", "monitor-digest.yml", "monitor-live-check.yml"):
        steps = next(iter(workflow(name)["jobs"].values()))["steps"]
        reporting = [
            s for s in steps
            if "failure()" in str(s.get("if", ""))
            and "sendMessage" in str(s.get("run", ""))
        ]
        assert reporting, f"{name} has no failure step that sends Telegram"
        for step in reporting:
            assert step.get("working-directory") == ".", name


def test_the_poll_delivery_test_only_runs_when_requested():
    """A manual dispatch can prove workflow-to-Telegram delivery with one test message."""
    wf = workflow("monitor-alerts.yml")
    triggers = wf.get("on", wf.get(True, {}))
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert inputs["test_alert"]["default"] is False
    steps = next(iter(wf["jobs"].values()))["steps"]
    tests = [s for s in steps if "monitor test-alert" in str(s.get("run", ""))]
    assert len(tests) == 1
    assert "inputs.test_alert" in str(tests[0].get("if", ""))


def test_the_two_jobs_that_share_a_database_do_not_run_at_once():
    groups = {
        name: workflow(name)["concurrency"]["group"]
        for name in ("monitor-alerts.yml", "monitor-digest.yml")
    }
    assert len(set(groups.values())) == 1, groups


def test_the_external_worker_owns_the_poll_and_digest_clock():
    """GitHub's schedule drops runs here, so the Worker dispatches these two."""
    for name in ("monitor-alerts.yml", "monitor-digest.yml"):
        wf = workflow(name)
        triggers = wf.get("on", wf.get(True, {}))
        assert "workflow_dispatch" in triggers, name
        assert "schedule" not in triggers, name


def test_the_live_check_stays_out_of_pull_request_checks():
    """A slow public endpoint must never block a merge, so no PR trigger."""
    wf = workflow("monitor-live-check.yml")
    triggers = wf.get("on", wf.get(True, {}))   # YAML reads a bare `on` as True
    assert "pull_request" not in triggers
    assert "pull_request_target" not in triggers
    # The Worker owns the live-check clock once it is live, so only a manual
    # or Worker dispatch starts the job.
    assert "schedule" not in triggers
    assert "workflow_dispatch" in triggers


def test_the_state_backup_restores_on_a_cache_miss_and_uploads_after_a_run():
    """The cache stays primary; KV is the off-cache copy, with OIDC auth."""
    for name in ("monitor-alerts.yml", "monitor-digest.yml"):
        wf = workflow(name)
        assert wf["permissions"]["id-token"] == "write", name
        assert "/state" in wf["env"]["STATE_BACKUP_URL"], name
        assert wf["env"]["STATE_AUDIENCE"] == "crypto-monitor-state", name
        steps = next(iter(wf["jobs"].values()))["steps"]
        restore_at = next(
            i for i, s in enumerate(steps)
            if s.get("name") == "Restore the state database from the backup"
        )
        install_at = next(
            i for i, s in enumerate(steps)
            if s.get("name") == "Install dependencies"
        )
        save_at = next(
            i for i, s in enumerate(steps)
            if str(s.get("uses", "")).startswith("actions/cache/save@")
        )
        upload_at = next(
            i for i, s in enumerate(steps)
            if s.get("name") == "Back up the state database"
        )
        assert restore_at < install_at, name
        assert save_at < upload_at, name
        restore, upload = steps[restore_at], steps[upload_at]
        assert restore.get("id") == "restore_state", name
        assert "hashFiles('monitor/data/monitor.db') == ''" in str(restore.get("if", "")), name
        assert restore.get("working-directory") == ".", name
        assert upload.get("working-directory") == ".", name
        assert "state_backup.py restore monitor/data/monitor.db" in restore["run"], name
        assert "state_backup.py upload monitor/data/monitor.db" in upload["run"], name
        condition = str(upload.get("if", ""))
        assert "always()" in condition, name
        assert "steps.validate_state.outcome == 'success'" in condition, name
        assert "steps.restore_state.outputs.failed != 'true'" in condition, name
        assert "hashFiles('monitor/data/monitor.db')" in condition, name
        fail_restore_at = next(
            i for i, s in enumerate(steps)
            if s.get("name") == "Fail the run after a failed state restore"
        )
        assert upload_at < fail_restore_at, name
        assert "steps.restore_state.outputs.failed == 'true'" in str(
            steps[fail_restore_at].get("if", "")
        ), name
        for value in (restore, upload, wf["env"]):
            assert "secrets." not in str(value), f"{name} backup needs no shared secret"


def test_the_stream_lane_wakes_the_poll_and_never_alerts_itself():
    """The fast lane dispatches the poll; it has no Telegram secret to send."""
    wf = workflow("monitor-stream.yml")
    triggers = wf.get("on", wf.get(True, {}))
    assert "workflow_dispatch" in triggers and "schedule" not in triggers
    assert "pull_request" not in triggers
    assert wf["permissions"]["actions"] == "write"
    runs = commands("monitor-stream.yml")
    assert any("monitor watch --trigger" in cmd for cmd in runs)
    assert not any("monitor once" in cmd for cmd in runs)
    assert triggers["workflow_dispatch"]["inputs"]["seconds"]["default"] == "20700"
    watch = next(
        s for s in wf["jobs"]["stream"]["steps"]
        if isinstance(s.get("run"), str) and "monitor watch --trigger" in s["run"]
    )
    step_env = watch["env"]
    assert step_env["STREAM_SECONDS"] == "${{ inputs.seconds }}"
    assert step_env["PYTHONUNBUFFERED"] == "1"
    assert any('--for "$STREAM_SECONDS"' in cmd for cmd in runs)
    passed = env_names("monitor-stream.yml")
    for var in (
        "MONITOR_WALLET_ADDRESS",
        "MONITOR_LP_TOKEN_IDS",
        "MONITOR_WALLET_EVENTS_RPC_URL",
    ):
        assert var in passed, f"monitor-stream.yml does not pass {var}"
    assert "TELEGRAM_BOT_TOKEN" not in passed
    assert "TELEGRAM_CHAT_ID" not in passed
    assert workflow("monitor-stream.yml")["concurrency"]["group"] == "monitor-stream"


def test_the_stream_run_reports_to_its_own_heartbeat_after_the_watch():
    """A dead stream must go red even though the stream sends no Telegram message."""
    steps = workflow("monitor-stream.yml")["jobs"]["stream"]["steps"]
    watch_at = next(
        i for i, s in enumerate(steps)
        if isinstance(s.get("run"), str) and "monitor watch --trigger" in s["run"]
    )
    beat_at = next(
        i for i, s in enumerate(steps)
        if isinstance(s.get("run"), str) and "STREAM_HEARTBEAT_URL" in s["run"]
    )
    assert beat_at > watch_at
    beat = steps[beat_at]
    assert "always()" in str(beat.get("if", "")), "a failed watch must still report"
    assert beat["env"]["STREAM_HEARTBEAT_URL"] == "${{ secrets.STREAM_HEARTBEAT_URL }}"
    assert "/fail" in beat["run"]
    assert "job.status" in beat["run"]
    assert "-n \"$url\"" in beat["run"], "an unset URL must skip the ping"
    assert "curl" in beat["run"]
    assert "echo \"$url\"" not in beat["run"], "the ping URL must not reach the log"
    # HEARTBEAT_URL and DIGEST_HEARTBEAT_URL belong to other jobs; the stream
    # must not reuse them, or one stopped job would hide behind another.
    stream_text = text("monitor-stream.yml")
    assert "secrets.HEARTBEAT_URL" not in stream_text
    assert "secrets.DIGEST_HEARTBEAT_URL" not in stream_text
    assert "secrets.WORKER_HEARTBEAT_URL" not in stream_text
