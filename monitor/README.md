# Crypto monitor

A read-only monitor for one BSC wallet: prices, balances, lp positions, and a
Telegram alert when a rule fires. The spec it answers to is
`../crypto-monitor-agent-spec.md`. No exchange key is needed; every read uses a
public endpoint and nothing here can move funds.

All commands below run from this directory.

## Run

    bin/monitor once        # one poll: fetch, evaluate, alert, store a snapshot
    bin/monitor status      # last success per source, current values, rules armed
    bin/schedule start      # the 15-minute runner (start|stop|restart|status|rotate)

`bin/schedule start` builds `.venv` from `requirements.txt` when it is missing or
unusable, so after a workspace restore that one command is enough to bring the
runner back. Secrets live in `.env`, which is gitignored.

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
stays, but only as a name. **The heartbeat gets nothing:** a killed run exits
before it can ping, so neither the plain ping nor `/fail` goes out, and what the
service records is silence. That is a late check rather than a false green — it
turns red once the check's period plus grace time pass with no ping — so a
wedge shows up as a check that went quiet at the same time `logs/poll.log`
stops growing. Whatever the run had written before the kill stays in the log;
nothing is resumed, the next run reads everything again.

## Tests

    .venv/bin/python -m pip install -r requirements-dev.txt   # by hand, once
    .venv/bin/python -m pytest tests -q

`pytest` is not a runtime dependency, and `bin/schedule start` rebuilds `.venv`
from `requirements.txt` alone. A rebuilt venv therefore cannot run the suite
until the dev requirements are installed by hand, as above.
