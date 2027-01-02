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
    bin/monitor report      # score the 7-day dry-run criteria from the state database
    bin/schedule start      # the 15-minute runner (start|stop|restart|status|rotate)

`bin/schedule start` builds `.venv` from `requirements.txt` when it is missing or
unusable, so after a workspace restore that one command is enough to bring the
runner back. Secrets live in `.env`, which is gitignored.

`config.yaml` is public: it holds what to watch and when to speak, never who.
The wallet address and the position token ids identify you, so they are not in
it. `MONITOR_WALLET_ADDRESS` holds the one 0x address, and
`MONITOR_LP_TOKEN_IDS` holds one PancakeSwap v3 position id per lp venue, in
config order, comma separated. Both come from `.env` here and from repository
secrets in GitHub Actions. A count that does not match the venues is a hard
error, so an id cannot land on the wrong position. Neither value is a key: the
program still never asks for a seed phrase or a private key.

## Schedule (Cloudflare Worker cron)

GitHub's `schedule` trigger drops and delays runs on this repository, so the
clock is a Cloudflare Worker in `cron-worker/`. It has four cron triggers (UTC):

* `17,47 * * * *` dispatches `monitor-alerts.yml` (`monitor once`), every 30
minutes.
* `7 * * * *` dispatches `monitor-digest.yml` (`monitor digest --if-due`).
* `23 5 * * *` dispatches `monitor-live-check.yml` once a day.
* `5 */5 * * *` dispatches `monitor-stream.yml`, the swap fast lane.

Every workflow keeps `workflow_dispatch`, and none has a `schedule` trigger, so
only the Worker starts them on a clock. The poll, digest and live check hold the
Telegram and wallet secrets. The stream holds the wallet secrets, the
optional RPC and websocket URL secrets, and the optional `STREAM_HEARTBEAT_URL`,
and it never sends a Telegram message itself.

The Worker needs one required secret, `GITHUB_TOKEN`: a fine-grained personal
access token for `RezaJafari01/Crypto-Agent` with "Actions: read and write", so
it can call `workflow_dispatch`. Never put a secret in a file or in
`wrangler.toml`.

The Worker retries a dispatch once after a short pause when the failure is
transient (a network error, a timeout or a 5xx). A refusal such as HTTP 401 or
403 is reported at once, because a second try cannot clear it. HTTP 429 is not
retried either: a rate limit can last longer than a short pause.

To make a failed dispatch visible, add `TELEGRAM_BOT_TOKEN` and
`TELEGRAM_CHAT_ID` as Worker secrets, using the same values as the repository
secrets. When a dispatch fails (for example, the GitHub token expired or GitHub
refused the call), the Worker sends one Telegram message naming the workflow
and the error.

For a Worker or Cloudflare outage, add one external check per workflow:
`WORKER_HEARTBEAT_URL_ALERTS`, `WORKER_HEARTBEAT_URL_DIGEST`, and
`WORKER_HEARTBEAT_URL_LIVE`. Use the ping URL of a separate healthchecks.io check
for each (a one-hour period and 15-minute grace works for the poll and the
digest; one per day for the live check). The Worker pings the matching URL after each
successful dispatch and its `/fail` URL after a failed one. `WORKER_HEARTBEAT_URL`
is still accepted as a fallback, but one shared URL gets two pings an hour and
can hide one cron trigger stopping behind the other one succeeding. The stream
has only its own `WORKER_HEARTBEAT_URL_STREAM`; the Worker does not fall back to
the shared `WORKER_HEARTBEAT_URL` for it, because a stream ping must not cover
for a stopped alert poll.

Keep these separate from the repository's `HEARTBEAT_URL` check for the poll,
`DIGEST_HEARTBEAT_URL` check for the digest and `STREAM_HEARTBEAT_URL` check for
the stream: the Worker pings after dispatch, while the jobs ping only after a
run finishes.

Add secrets in the Cloudflare dashboard under Workers & Pages →
`crypto-monitor-cron` → Settings → Variables and Secrets, or from `cron-worker/`:

    npx wrangler deploy
    npx wrangler secret put GITHUB_TOKEN
    npx wrangler secret put TELEGRAM_BOT_TOKEN   # failure messages
    npx wrangler secret put TELEGRAM_CHAT_ID
    npx wrangler secret put WORKER_HEARTBEAT_URL_ALERTS
    npx wrangler secret put WORKER_HEARTBEAT_URL_DIGEST
    npx wrangler secret put WORKER_HEARTBEAT_URL_LIVE
    npx wrangler secret put WORKER_HEARTBEAT_URL_STREAM

### Deploy order

This order keeps a day from passing without a live check while the Worker goes
live.

1. Add the Worker secrets and the repository heartbeat secrets.
2. Deploy the Worker with `npx wrangler deploy`. It has the daily `23 5 * * *`
trigger for `monitor-live-check.yml`.
3. Wait for the Worker to start each workflow once and confirm each run
   succeeds and pings the right heartbeat check. While the live check still has
   its GitHub `schedule` (`17 5 * * *`), it can run twice a day: GitHub at 05:17
   UTC and the Worker at 05:23 UTC. That is safe because the check is read-only.
4. Remove the live check's `schedule` block. Done: the Worker ran the live check
   at 05:23 UTC on 19 and 20 December 2026, both runs succeeded, and the GitHub
   `schedule` is now gone. Only the Worker owns the live-check clock.
5. If the Worker is rolled back or its live-check trigger is removed, put the
   `schedule` block back.

The Worker also owns the stream's `5 */5 * * *` trigger and the `/state`
route that backs up the state database in Workers KV. The namespace
`crypto-monitor-state` is already created in the account, and `wrangler.toml`
holds its id as the `STATE` binding. Deploy the Worker before the workflows
that call the new route and the stream workflow reach `main`, so the first
dispatch finds its workflow and the backup route exists.

The live check is read-only and slow, and no poll or digest depends on it. It
reads prices, the chain, the approval log node, the 3-month bill, every LP
position, the Telegram token, and the swap stream. For the stream it subscribes
to each pool's Swap logs and waits up to 45 seconds for one frame: every
endpoint refusing fails the check, and a subscription that stays quiet warns on
the run page. Its workflow sends a Telegram message when the check fails. Worker
tests run from the repo root with `node --test cron-worker/test.mjs`.

All three scheduled jobs send one Telegram message when their job fails, so a
crash before the monitor's own heartbeat still reaches the chat. To prove the
workflow-to-Telegram route by hand, dispatch `monitor-alerts.yml` with the
`test_alert` input set to true: the poll runs, then `monitor test-alert` sends
one `[TEST]` message. Scheduled dispatches from the Worker never set this
input.

## Fast lane for swaps

The poll reads a tick every 30 minutes; a pool emits a Swap event on every trade, so
the price can move further inside one poll interval than the whole 5% warning
window. `monitor watch` holds one websocket subscription to each pool's Swap
event and runs the range checks on the tick each swap carries. It can run in
two ways:

* `bin/monitor watch` on an always-on machine sends its own alerts right away.
* `monitor-stream.yml` in GitHub Actions runs
  `monitor watch --trigger --for 20700` (5 hours 45 minutes, job timeout 350
  minutes) and never sends an alert itself.

The Worker's `5 */5 * * *` trigger starts the stream workflow. A concurrency
group named `monitor-stream` keeps one run at a time: the next queued dispatch
starts when the current run stops itself after 5 hours 45 minutes, inside
GitHub's six-hour job limit. With `--trigger`, a swap that moves a position into
a different in-range or edge-window state wakes the alert poll by dispatching
`monitor-alerts.yml` through the GitHub REST API. That call uses the workflow's
own `GITHUB_TOKEN` with `permissions: actions: write`. At most one wake-up goes
out per 300 seconds, and a quiet socket is checked every 30 seconds. The stream
writes no database and sends no alert, so the poll stays the only alert path:
one crossing is not announced twice, and every cooldown lives in the same
database. A dead socket costs alert delay, not coverage: the 30-minute poll
still reads the position and its own range rules still speak.

`--trigger` reads `GITHUB_TOKEN`, `GITHUB_REPOSITORY` and `GITHUB_REF_NAME` from
the environment; the workflow supplies all three. Websocket URLs come from
`lp_stream.urls` in `config.yaml`. If `MONITOR_LP_STREAM_URLS` is set (a
comma-separated secret), those URLs go in front of the config list. If it is
unset and `MONITOR_WALLET_EVENTS_RPC_URL` is a NodeReal https endpoint of the
form `https://<net>.nodereal.io/v1/<key>`, its websocket twin
`wss://<net>.nodereal.io/ws/v1/<key>` is tried first; that pair is NodeReal's
published format, and no other provider's URL is rewritten. The program prints
URLs only as scheme and host, so a key in a path never reaches a log or an
error message.

With the repository secret `STREAM_HEARTBEAT_URL` set to a healthchecks.io ping
URL, the last step of `monitor-stream.yml` reports how the run ended: the plain
URL when the watch step succeeded, the `/fail` URL when it failed or was
cancelled. A run killed by the 350-minute job timeout sends no ping, so the
check turns red after its period and grace. The step never prints the URL, and
an empty secret skips the ping. Give this check its own healthchecks.io entry,
not the poll's: a stream run lasts up to 5 hours 45 minutes and the next one
starts right after it ends, so a 6 hour 30 minute period and a 1 hour grace
fits one ping per run and still turns red about two hours after a stopped
stream should have ended its next run. A failed or cancelled run pings `/fail`
and goes red at once.

The free endpoints in `config.yaml` are not dependable: dRPC refused a
subscription with a rate-limit message after one live delivery, and publicnode
accepted a subscription and never sent a frame. Whether the free NodeReal plan
serves websockets here is not yet tested with the real key. A paid or keyed
websocket URL in `MONITOR_LP_STREAM_URLS` avoids both.

Each stream run shows whether it receives Swap events. The first Swap after a
connection prints a line, and a run that ends normally prints how many Swap
events it saw and how long ago the last one was. If no Swap event arrives for
`lp_stream.silence_fail_minutes` (30 minutes in `config.yaml`), the run prints
that and stops with a failure, so the job goes red and its heartbeat step pings
the `/fail` URL. Without this rule, a node that accepts a subscription and then
pushes nothing looks like a calm market and the check stays green. A run shorter
than that window (`--for 60` for a smoke test) still ends with success; its
summary line says whether any Swap event arrived.

The same stream run also watches wallet events. On the same socket it
subscribes to approvals on the token contracts in `tokens`, token transfers to
and from the wallet, position NFT approvals, operator approvals, position token
transfers, and `newHeads`. When a matching log arrives, the lane waits until a
new block reaches the event's block plus the poll's 64-block head margin, then
wakes the poll, at most once per 300 seconds. That margin is the same one the
poll's wallet scan stops short of the head by, so the woken poll's scan
actually includes the event; the poll's existing rules and cooldowns then
decide what to send. The stream sends no message and needs no new secret: it
uses `lp_stream.urls` and the same websocket URL secrets.

Each run shows whether wallet events arrive: the first event after a connection
prints a line naming the kind (token approval, token transfer out or in,
position approval, operator approval, position transfer), and the run-end
summary prints the count and how long ago the last one was, or that none
arrived. Silence is measured on frames, not on wallet events: a wallet can go
days without an approval or a transfer, so no wallet event is normal. The
`newHeads` subscription sends a frame every block. If no subscription frame
arrives for `wallet_stream.silence_fail_minutes` (30 minutes in `config.yaml`),
the run prints that and fails, so the job goes red and the heartbeat pings
`/fail`. `wallet_stream.enabled: false` turns this lane off; the swap lane then
runs as before.

## Alerts

Alerts go to one Telegram chat. `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in
`.env` point at it, and `monitor test-alert` proves delivery. Where
api.telegram.org is not reachable directly, `TELEGRAM_PROXY` in the same file
sends the Telegram calls through a local proxy and leaves price, rpc and
heartbeat traffic alone. An http proxy works as it comes, and a socks one works
through PySocks, which comes with the requirements. `monitor status` prints that
setting. `monitor check-keys` names the route its `getMe` and `getChat` calls
took, and fails on a value that cannot work, a token that is refused, or a chat
id that does not resolve; the summary says whether read-only or telegram
delivery failed. A socks route has no automated proof here, so run check-keys
once with the real proxy set. An empty value does not mean a direct route:
`requests` also reads `HTTPS_PROXY`, `HTTP_PROXY` and `ALL_PROXY` from the
environment.

The hourly cap counts Telegram messages, not alerts. One digest message that
carries twenty held alerts spends one of the hour's slots, so a big digest does
not block the next hour's live alerts.

A run whose every Telegram send failed pings the heartbeat's `/fail` URL and
exits non-zero. A revoked token or a bot that the chat blocked still returns
every price and balance, so without this the run would look green and the first
news would be the digest. Sends held by the hourly cap, or not tried because no
token is set, are not failures and do not turn the run red.

Both scheduled jobs restore their state database from an Actions cache. An
empty restored database means the restore missed or this is the first run. In
GitHub Actions the poll reports it as a `state (empty database)` gap and pings
its heartbeat `/fail` URL. The digest refuses to send from an empty state,
pings its `/fail` URL and exits non-zero. A restored database older than two
poll intervals is also reported as a state gap. A first-ever run looks the
same as a missed restore on that one run. A run that leaves an empty database
does not save it to the cache, so the last good database stays the newest
entry.

The cache is not the only copy. Every poll and digest also uploads the database
to Workers KV through the Worker's `/state` route, and a run whose cache
restore finds no file downloads the last upload from the same route before it
starts. KV holds two slots: each upload first copies the current newest backup
to the previous slot, and a restore falls back to that previous slot with a
run-page warning when the newest one is missing, empty or fails its check, so
one bad upload does not leave the run with nothing to restore. The upload is
best effort: a failure prints a warning on the run page
and does not fail the job, because the cache still holds the state and the
heartbeat reports the run. An upload above 10 MB is refused and fails the run
on purpose: that size will not clear by itself, and a backup that stopped
working must not stay silent.

To keep the database small enough for the 10 MB backup limit at one poll every
30 minutes, every poll rolls up old snapshots: every row stays for 7 days, rows
older than that keep one row per source, key and hour until 14 days, then one
row a day until 180 days, and rows older than that are dropped. Run rows and
sent digest texts older than 180 days are dropped too. The file is compacted
after a roll-up. The 7-day report reads the full rows. Rows older than 14 days
sit more than one poll interval plus the 10-minute grace apart, so a report
over more than 14 days scores its coverage as low. The daily rows still cover
the 30-day yield averages and the 14-day T-bill streak. When the 31 December
2026 KV copy was made two rows deep per poll hour and pruned at these tiers, the
file came to about 7.2 MB. A database with no rows is dropped before the upload
step, and the backup script also rejects a file that is not a valid database. The cache stays primary; the KV copy only
answers a cache miss. A restore checks the downloaded file before it replaces
the database. If the restore fails, the run starts with no database as before,
but skips both the cache save and the upload, and the run ends red with the
normal failure message. The next run then tries the backup again, so a fresh
database cannot replace a good backup.
No new repository secret is needed: each job proves who it is with a
short-lived GitHub OpenID Connect token (`id-token: write`, audience
`crypto-monitor-state`). The Worker checks the token's signature against
GitHub's public keys, and accepts only this repository on the `main` branch.

### When the monitor itself is degraded

Rule `monitor_degraded` speaks when more than half of a run's applicable
sources fail (failed sources times two is greater than the total). It sends one
critical alert per degraded episode. The episode ends on the first healthy run
after that alert, which stores a `sources_recovered_at` marker under `poll`; the
next degraded stretch then speaks once again. A run that reports no source
health does not fire it. It appears in `monitor status` and the armed-rule list
like any other rule.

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
look the same otherwise. When `DIGEST_HEARTBEAT_URL` is set, `monitor digest`
pings it after a successful send and pings `/fail` when a send is refused. The
workflow also sends a Telegram message when the job exits non-zero. Use a
separate daily check for this URL, not the poll's `HEARTBEAT_URL`.

Every position's share of the portfolio is printed beside its pool figures, from
the same total the portfolio line above it shows. An incomplete lp read leaves
the total unknown, so no share is printed either — a share of a partial total
would overstate the concentration it is meant to reveal.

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

## Wallet history

    # in config.yaml
    wallet_events:
      enabled: true
      rpc_url: https://bsc.publicnode.com
      lookback_blocks: 10000
      retries: 4

`rpc_urls` holds plain public URLs, tried in order. The loader refuses a query
string, user info or a path segment of 20+ characters (where providers put
keys). Put a keyed or archive URL in `MONITOR_WALLET_EVENTS_RPC_URL` instead: a
GitHub secret in Actions, or a line in `monitor/.env`. When set, that URL is
tried first and the public list stays as its fallback. The older single
`rpc_url` key still works.

Balances, lp positions and gas use `rpc.urls` in `config.yaml`: three public
BSC endpoints, tried in order. `BSC_RPC_URL` (one URL) or `BSC_RPC_URLS` (comma
separated) in `.env` or GitHub secrets go in front of that list. When an
endpoint is dead, too busy or refuses a read, the next endpoint answers, and
the endpoint that worked is kept for the rest of the run. A bad query such as
an invalid address fails at once instead of asking every endpoint. Failure text
never names the URL, so a key in a path stays out of the log. The daily live
check asks `rpc.urls` for the chain id and head, so a dead first endpoint shows
up there only when every endpoint fails.

Each poll reads two kinds of event log and turns either into a digest-tier alert:

* a new approval on any token contract listed in `tokens`, where the wallet is
the owner. The message names the spender, the allowance (unlimited is said in
words) and the transaction. An approval is a standing permission, not a
transfer, and the message says so.
* a transfer of a position token the program already reads. It names the old and
new owner and states plainly that the program cannot tell whether the
transaction was yours.
* an approval on a position NFT, or an operator approval for every position NFT
(`ApprovalForAll`). These are critical alerts, as are unlimited token approvals
and ownership changes; a bounded token approval stays digest tier.
* a transfer of a token listed in `tokens`, in either direction. One
  `eth_getLogs` query asks for transfers out of the wallet and one for transfers
  in, for each tracked token contract. An outgoing transfer worth at least
  `thresholds.wallet_transfer_min_usd` (default 1 USD) is a critical alert
  (rule `wallet_token_transfer`); an incoming transfer stays digest tier; a
  transfer below the dollar line is dust and stays quiet. The message names the
  token, amount, sender, recipient and transaction. It also says plainly that
  the program cannot tell whether you signed the transfer. An outgoing transfer
  of a symbol holds back that run's `wallet_balance_drop` for the same symbol,
  so one movement is not reported twice.

The default `bsc-dataseed` endpoint refuses `eth_getLogs` outright, which is why
this block names its own RPC. Public endpoints also refuse a network-wide scan,
so only the contracts in `tokens` are watched; an approval on any other token is
outside this watch, and the alert text says which contracts were checked rather
than implying the whole address is covered.

PublicNode's free endpoint serves `eth_getLogs` only for ranges that start
within about 9,800 blocks of the head (measured 2026-12-22); a deeper range is
refused with HTTP 403. A 30-minute poll spans about 4,000 blocks, so two or
three delayed polls can strand the stored boundary past that window. A keyed
archive endpoint set in `MONITOR_WALLET_EVENTS_RPC_URL` (NodeReal, key in the
URL path, is one) reads it again; a six-day backlog clears in about 12 polls,
roughly six hours at one poll every 30 minutes.

The first scan records the current block as the boundary and sends nothing: an
approval from last month is history, not news. Every later scan starts one block
after the stored boundary, so a poll reads only what is new. The endpoint is
load balanced, and a node rejects a log query whose `toBlock` is past its own
head, so each scan stops 64 blocks short of the head it read. Lags of 8 and 18
blocks were measured in `logs/poll.log`; 64 blocks is about 48 seconds on BSC,
which leaves room for whichever node answers the next request and costs nothing
worth counting on a poll. Some nodes on the same endpoint also answer "pruned
history unavailable" for older blocks, so the RPC layer retries that answer and
other transient node errors (`wallet_events.retries: 4` gives each contract four
more chances).

`lookback_blocks: 10000` is the largest range publicnode serves in one
`eth_getLogs` query, not a limit on how much is read. A longer gap is caught up
in consecutive chunks of that size, and the boundary is stored after each
chunk, so a long outage is read rather than clamped away. One poll reads at most
10 chunks, or 100,000 blocks at this lookback. Each chunk sends three
`eth_getLogs` requests per tracked token contract (approvals, transfers out,
transfers in), two for position approvals, and one per position id — 27
requests with the current config — so one poll sends at most 270 log requests
instead of the 810 a 30-chunk cap allowed. At about 0.45 s per block that is roughly 12 hours of
chain per poll, so a day's backlog catches up in about two polls and a
week's in about 15. If the backlog is larger, the blocks left are counted as
pending, named in
`logs/poll.log`, and named in the next digest's unavailable sentence. The
heartbeat stays green while a fresh backlog is catching up, and turns red only
when the same backlog is still present after 24 hours. The next poll
continues at the first unread block. The stored boundary moves only after the
poll's wallet events are delivered, so a crash in between re-reads the range
instead of losing an alert. A chunk that fails records the failure and keeps
the chunks already read; the next poll resumes at that chunk's own start, so
blocks already read are not re-read and no range is presented as "no new
approvals" when part of it was never read. Position ownership is checked for
every configured position id, even when the lp read failed that poll. The scan
stops at a time budget before the workflow's ten-minute limit.

Two further checks close earlier spec gaps: `lp_value_drop_24h` speaks when a
position falls by `thresholds.lp_value_drop_24h` in a day while its uncollected
fees grew by less than the fall; `wallet_balance_drop` is critical when a
tracked token balance falls by `thresholds.wallet_balance_drop_fraction`
between two reads. The balance message says plainly that the program cannot
tell whether you signed the transfer.

## Exchange balances (disabled: unavailable from this jurisdiction)

This is decided, not pending. The account holder is resident in Iran, and the
venues whose API has this shape do not serve Iran: Kraken lists it under
Prohibited Regions and blocks the whole domain at the edge, Binance answers 451
and Bybit 403 to the same address. The adapters stay because they are correct and
portable, but no key is being sought and none should be. A declared-balance file
is the honest way to include holdings the program cannot read; nothing here
pretends a blocked read is a temporary fault.

The `exchange` block in `config.yaml` is off by default. While `enabled: false`
no exchange request is made and no credential is read. Two adapters exist, and
`name` picks one:

* **Kraken (default).** `POST /0/private/GetApiKeyInfo` returns the key's own
  `permissions`, `ip_allowlist` and signing scheme, and needs no permission
  itself, so even a dangerous key can be inspected. Kraken also answers from
  places where OKX does not. Balances come from `POST /0/private/Balance` with
  `assetVersion=1`, which returns `BTC`/`USD` rather than `XXBT`/`ZUSD`.
* **OKX.** `GET /api/v5/account/config` returns `perm`. `base_url` must match
  where the account was registered: `openapi.okx.com` (global), `us.okx.com`
  (US and AU), `eea.okx.com` (EU); the global host does not work for the latter
  two. OKX is not usable from a region it restricts, and a VPN is not a fix:
  it is circumvention, and the account can be closed.

Kraken has no single "read only" switch, so read-only is an allowlist:
`query-funds` (required for Balance), `query-open-trades`, `query-closed-trades`,
`query-ledger`, `export-data`, `create-ws-token`. `modify-trades` and
`close-trades` count as trade; `withdraw-funds`, `add-withdraw-address` and
`update-withdraw-address` count as withdraw; `add-funds`, `earn-funds` and any
unknown permission are unsafe. An address permission alone is enough to refuse,
because it can redirect a later withdrawal.

The gate lives in each adapter's `spot_balances()`, not only in `check-keys`:
every balance read asks the exchange for the key's scopes first and refuses
unless the key can read and nothing unsafe is granted. A missing permission
field, an API error, an unreadable body or an absent credential also refuses;
none is treated as a pass. `monitor check-keys` reports the same verdict and
exits non-zero naming each offending scope.

Credentials go in `.env`: `KRAKEN_API_KEY` and `KRAKEN_API_SECRET` (the base64
private key), or `OKX_API_KEY`, `OKX_API_SECRET` and `OKX_API_PASSPHRASE`. Only
the selected exchange's variables are read.

Region comes before keys. On 5 Dec 2026 both `kraken.com` and
`api.kraken.com/0/private/GetApiKeyInfo` answered a browser in Iran with
"Access Denied: you're visiting this site from a restricted country", before any
credential existed. Kraken lists Iran under Prohibited Regions
(`support.kraken.com`, page updated 1 Dec 2026) and blocks the whole domain, so
no key can be created or used from that network. A 403, a 451, or a 200 whose
body is not JSON is reported by `_refusal` as a block, never as a key problem. A VPN is not a fix: it puts the account in breach
of the venue's own eligibility terms, which is a closure and frozen-funds risk
rather than a bypass. On a blocked network `enabled: false` is the correct
setting and the portfolio stays on-chain only.

No balance is read until the gate passes. The adapters stop at the interface and
the gate: `monitor once` never calls `spot_balances()`, so no exchange balance
enters the portfolio total. That is the intended shape while these venues are
unreachable, not unfinished wiring.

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

Every poll also stores when it last ran. When the gap since the previous run
is longer than two poll intervals, `logs/poll.log` prints a `gap` line with
the previous run's time, and the next digest says how long the gap lasted and
between which two times. A gap older than 26 hours after it ended is dropped.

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

## Spec items not built

Two items in `crypto-monitor-agent-spec.md` are dropped. No rule, log line or
report claims them, and the acceptance report does not score them.

* **Paused or upgraded pool** (section 1, LP-specific alerts: "a position that
  can no longer be withdrawn"). No rule reads a pause or upgrade state from the
  pool or the position manager. A rule needs a tested source for that state; a
  wrong read would raise a false "cannot withdraw" alarm on a position that can
  be withdrawn. What the monitor does read for each pool every poll: tick, TVL,
  24h volume and fee APR, plus the position's range state, amounts, fees and
  value. The rules that speak on those are `lp_range`, `pool_tvl_drop_24h`,
  `pool_price_deviation`, `lp_fee_apr_collapse` and `lp_value_drop_24h`.
* **AI-written line in alerts** (section 3: the AI writes the daily digest and
  the "what it might mean" line). The AI writes the digest only, where a reply
  with a number that is not in the snapshot is rejected and the template is
  sent instead. Every alert message ends with a fixed sentence from `rules.py`
  for its rule. An alert must leave as soon as its condition holds; a model
  call would add delay, a second failure point, and a way for a number that is
  not in the snapshot to reach a message that no check compares with it.

To re-open either item, make it its own change: the paused-pool rule needs a
verified on-chain source for that state and a test for it; an AI alert line
needs the digest's number check applied to the alert text before send.

## Acceptance report (7-day dry run)

    bin/monitor report                          # the 7 days ending now
    bin/monitor report --days 7 --end 2026-12-20

Spec section 5.10 asks for a 7-day dry run with five things shown. This command
scores all five from the stored database and prints the evidence for each. It
reads only `monitor/data/monitor.db`; it sends nothing and fetches nothing. It
exits 0 when every criterion passes and 1 when one misses (a short history
fails coverage, which is the point).

1. Observed coverage: an hour counts when a fetched reading lands in it and
   sits no more than one poll interval plus 10 minutes after the previous
   reading. The 10 minutes lets normal GitHub scheduler jitter pass. The floor
   is 140 of 168 hours for a 7-day window. Bookkeeping rows such as
   `last_run`, `scan_block` and band edges do not count as readings.
2. Gap ledger: every unobserved stretch longer than one hour is listed with its
   start, end and length. Each poll now writes a row to the `runs` table when
   it starts and finishes it with the sources that came back unavailable. A gap
   with a run inside it lists those recorded failed sources; a gap after the
   `runs` table started with no run row at all says the table records none.
   Gaps from before the `runs` table keep the old inference from poll
   `last_run` markers. This criterion prints `ATTEST`, not `PASS`: host
   archived, scheduler stopped and process stopped by hand still look the same
   from inside the database, and it does not guess between them or fail on an
   unidentified cause.
3. No invented continuity: this criterion prints `ATTEST`, not `PASS`. Each
   digest Telegram accepts is stored in the `digests` table, so the report
   checks the stored texts in the window for a claim the readings do not
   support, such as calling the window fully covered. A digest that overclaims
   fails this criterion. Digest texts from before this change and handover
   texts were never stored, and the report says so. It also states the observed
   hours itself.
4. Rules accounted for: every rule in `rules.py` appears. A rule that fired
   shows its alert count, delivered count and failed count. A rule that stayed
   silent shows its condition and the closest the stored rows came to it, for
   example the largest depeg deviation, the largest 24h portfolio move, the
   current balance failure count or the closest distance to an LP band edge.
   Some evidence cannot be rebuilt from stored rows, and the report says so:
   paired pool tick and spot quotes, per-run source health, and weekly venue
   comparisons. The criterion fails when a rule fired and no alert for it was
   delivered in the window.
5. Read-only proof: the source tree and `requirements.txt` are scanned for
   signing and key libraries, and both lists are printed. The report states
   that this check does not inspect stored rows or log files.

The monitor now stores each position's band edges (`tick_lower`, `tick_upper`)
on every read, so future reports can give the closest distance to an edge.
Reads stored before this change have no band edges, and the report says that
instead of guessing.

Run the report where the database is: on the machine that holds it, or after
copying the newest database from the Actions cache or the KV backup. It is not
a scheduled job and sends no Telegram message.

## Tests

    .venv/bin/python -m pip install -r requirements-dev.txt   # by hand, once
    .venv/bin/python -m pytest tests -q

`pytest` is not a runtime dependency, and `bin/schedule start` rebuilds `.venv`
from `requirements.txt` alone. A rebuilt venv therefore cannot run the suite
until the dev requirements are installed by hand, as above.
