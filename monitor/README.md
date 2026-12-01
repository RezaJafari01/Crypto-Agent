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

## Tests

    .venv/bin/python -m pip install -r requirements-dev.txt   # by hand, once
    .venv/bin/python -m pytest tests -q

`pytest` is not a runtime dependency, and `bin/schedule start` rebuilds `.venv`
from `requirements.txt` alone. A rebuilt venv therefore cannot run the suite
until the dev requirements are installed by hand, as above.
