# Crypto monitor

A read-only monitor for one BSC wallet: prices, balances, lp positions, and a
Telegram alert when a rule fires. The spec it answers to is
`../crypto-monitor-agent-spec.md`. No exchange key is needed; every read uses a
public endpoint and nothing here can move funds.

All commands below run from this directory.

## Run

    bin/monitor once        # one poll: fetch, evaluate, alert, store a snapshot
    bin/monitor status      # last success per source, current values, rules armed
    bin/monitor digest      # today's summary, held alerts and the weekly sections
    bin/schedule start      # the 15-minute runner (start|stop|restart|status|rotate)

`bin/schedule start` builds `.venv` from `requirements.txt` when it is missing or
unusable, so after a workspace restore that one command is enough to bring the
runner back. Secrets live in `.env`, which is gitignored.

## The digest

    bin/monitor digest                 # send it now, as the 08:00 job does
    bin/monitor digest --governance    # ...with the weekly review and proposals too

The 08:00 job sends one message: four to eight sentences built from the rows in
the database, then every alert that was held by quiet hours or the hourly cap.
Each figure is the one that was stored, with the timestamp of its own row; a
source that failed is named as unavailable rather than left out. If nothing is
stored yet, the command says so and sends nothing.

`monitor status` also prints when the last digest was sent and flags one older
than 26 hours, because a digest job that stopped and a day with nothing to say
look the same otherwise.

Those sentences are written by a model when `OPENAI_API_KEY` is set in `.env`
and by the template when it is not. The model only ever sees the snapshot, and
its reply is checked against it: a figure that is not in the snapshot is
rejected and it is asked once more, and if the second reply is still wrong the
templated summary goes out instead. An unreachable endpoint, a bad key or an
empty reply has the same result. The digest never fails because the model did.
`digest.model` and `digest.api_url` in `config.yaml` choose the model. The default
is `gpt-5.4-mini` ($0.75 input / $4.50 output per million tokens), which is a few
hundred tokens a day, so the cost is well under a cent. It sends no `temperature`:
the GPT-5 family rejects a non-default value on its reasoning models, and a 400
there would quietly cost every digest its prose.

On `digest.weekly_day` (ISO weekday, 1 = Monday) the message also carries the
weekly review — portfolio move over seven days, each held venue's rate a week
ago against now, and how much uncollected fees grew — and the governance list
from `governance.spaces`, read from Snapshot's public hub. A proposal is named in
the week it appears and not again; a space that does not answer is reported in
the same section. Governance never arrives as an alert.

`monitor once` also reads the gas price on the positions' chain and stores the
cost of one routine transaction at the `gas.gas_units` and `gas.amount_usd` in
`config.yaml`. When that cost passes `thresholds.gas_cost_share` of the amount,
a digest-tier alert says so. On BSC today it is a fraction of a cent, so the
rule stays quiet; the figure is printed by every poll and by `monitor status`.

## Keep it running

    bin/watchdog start      # supervise the runner (start|stop|status|run)

`bin/watchdog start` detaches a loop that checks the runner every minute and
starts it again if it has died. It also restarts it when supercronic is alive but
nothing has been written to `logs/poll.log` for 40 minutes, because a runner that
is up and doing nothing looks the same as one that is working from the outside.
Restarts are limited to one per five minutes so a broken runner cannot turn into
a restart loop, and `bin/watchdog stop` leaves the runner alone. The reverse is
not true: `bin/schedule stop` on its own is undone within a minute, so stop the
watchdog first when the runner is meant to stay down.

The 40 minutes is a floor, not a constant: the poll interval is read from
`deploy/crontab` and the threshold is twice that whenever that is longer, so
slowing the schedule down cannot turn the watchdog into the outage it exists to
prevent. The measured interval is printed in the `watching` line at startup, and
a threshold that had to be raised says so on the line before it.

Three fruitless restarts in a row stop the restarts and log one `STALLED` line
naming `logs/poll.lock`: if a hung child from an earlier run is still holding the
lock, restarting supercronic cannot release it, and saying so once beats logging
"restarted" every five minutes while the monitor stays dead. Anything that writes
to `logs/poll.log` again clears that state and the counting starts over, so the
line is cleared by the schedule recovering rather than by editing a file. The
count lives in `~/.local/share/crypto-monitor/stale-restarts`, so restarting the
watchdog does not hand a wedged lock three fresh attempts; a run written after the
last counted restart discards it.

This VM has no init: pid 1 is `sleep infinity`, and there is no cron, systemd or
supervisor to run anything at boot, so nothing here can start itself after a
reboot. `bin/watchdog start` is therefore the one command to run after the
machine comes back — it rebuilds `.venv` if needed and brings the schedule up.
On a machine with systemd, `ExecStart=/path/to/monitor/bin/watchdog run` and
`Restart=always` is the same thing done properly.

With `HEARTBEAT_URL` set, each run reports to healthchecks.io at its end: the
plain ping when every read worked, the check's `/fail` URL when a wallet, price
or lp read came back unavailable — the run prints which ones in `logs/poll.log`.
A plain ping therefore means that run got every read it asked for, so a green
check is evidence the numbers in the log are complete — not that they are fresh:
they are as old as that run, up to one poll interval.

A run is also killed if it wedges. Both jobs in `deploy/crontab` — the 15-minute
poll and the 08:00 digest — run under `timeout -k 10 300`, because a poll takes
about 20 seconds and a run that outlives five minutes is hung; supercronic counts
a still-running job as one to skip, so an unguarded hang costs every later tick,
not just its own, and both jobs take the same lock, so a hung digest stalls the
polls behind it too. TERM goes to the run, then KILL after ten seconds if that
was refused. Two things follow.
**The lock is not left behind:**
`flock` holds `logs/poll.lock` through an open descriptor and the kernel drops it
when the holder dies, so the next tick takes it straight away — the file itself
stays, but only as a name. **The heartbeat reports the kill:** the run catches
TERM and pings `/fail` before it exits, because a killed run is a run that did
not finish and silence would leave the check red only after its period and grace
had passed. So a wedge shows up within seconds, with `logs/poll.log` stopping
mid-block as the local evidence beside it. Only the KILL that follows a refused
TERM goes unreported — nothing can ping from there — and that case falls back to
what the check was built for: no ping at all, red once period plus grace is up.
Whatever the run had written before the kill stays in the log; nothing is
resumed, the next run reads everything again.

## Tests

    .venv/bin/python -m pip install -r requirements-dev.txt   # by hand, once
    .venv/bin/python -m pytest tests -q

`pytest` is not a runtime dependency, and `bin/schedule start` rebuilds `.venv`
from `requirements.txt` alone. A rebuilt venv therefore cannot run the suite
until the dev requirements are installed by hand, as above.
