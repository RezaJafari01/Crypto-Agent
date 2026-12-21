import test from "node:test";
import assert from "node:assert/strict";
import { readFile, access } from "node:fs/promises";
import worker, { WORKFLOWS } from "./src/index.js";

const env = { GITHUB_TOKEN: "test-token-not-real" };

function fakeFetch({
  dispatchStatus = 204,
  dispatchBody = null,
  dispatchSequence = null,
  telegram = { status: 200, body: '{"ok":true}' },
} = {}) {
  const calls = [];
  globalThis.fetch = async (url, init = {}) => {
    const href = String(url);
    calls.push({ url: href, init });
    if (href.includes("/dispatches")) {
      if (dispatchSequence && dispatchSequence.length) {
        const next = dispatchSequence.shift();
        if (next instanceof Error) {
          throw next;
        }
        return new Response(next.body ?? null, { status: next.status ?? 204 });
      }
      return new Response(dispatchBody, { status: dispatchStatus });
    }
    if (href.includes("api.telegram.org")) {
      if (telegram instanceof Error) {
        throw telegram;
      }
      return new Response(telegram.body ?? null, { status: telegram.status ?? 200 });
    }
    return new Response(null, { status: 200 });
  };
  return calls;
}

const isDispatch = (call) => call.url.includes("/dispatches");
const isTelegram = (call) => call.url.includes("api.telegram.org");
const alertsDispatch =
  "https://api.github.com/repos/RezaJafari01/Crypto-Agent/actions/workflows/monitor-alerts.yml/dispatches";

test("the alerts cron dispatches monitor-alerts.yml on main", async () => {
  const calls = fakeFetch();
  await worker.scheduled({ cron: "17 * * * *" }, env);

  const dispatches = calls.filter(isDispatch);
  assert.equal(dispatches.length, 1);
  assert.equal(dispatches[0].url, alertsDispatch);
  assert.equal(dispatches[0].init.method, "POST");
  assert.equal(dispatches[0].init.headers.Authorization, `Bearer ${env.GITHUB_TOKEN}`);
  assert.equal(dispatches[0].init.headers["User-Agent"], "crypto-monitor-cron");
  assert.deepEqual(JSON.parse(dispatches[0].init.body), { ref: "main" });
});

test("the digest cron dispatches monitor-digest.yml", async () => {
  const calls = fakeFetch();
  await worker.scheduled({ cron: "7 * * * *" }, env);

  const dispatches = calls.filter(isDispatch);
  assert.equal(dispatches.length, 1);
  assert.match(dispatches[0].url, /\/workflows\/monitor-digest\.yml\/dispatches$/);
  assert.equal(dispatches[0].init.method, "POST");
});

test("an unknown cron trigger makes no request", async () => {
  const calls = fakeFetch();
  await worker.scheduled({ cron: "0 0 * * *" }, env);
  assert.equal(calls.length, 0);
});

test("a missing token fails before any request", async () => {
  const calls = fakeFetch();
  await assert.rejects(
    worker.scheduled({ cron: "17 * * * *" }, {}),
    /GITHUB_TOKEN secret is not set/,
  );
  assert.equal(calls.length, 0);
});

test("a refused dispatch reports the status without the token", async () => {
  fakeFetch({ dispatchStatus: 403, dispatchBody: '{"message":"Resource not accessible by personal access token"}' });
  let error;
  try {
    await worker.scheduled({ cron: "17 * * * *" }, env);
  } catch (caught) {
    error = caught;
  }
  assert.ok(error);
  assert.match(error.message, /HTTP 403/);
  assert.ok(!error.message.includes(env.GITHUB_TOKEN));
});

test("a refused dispatch sends one Telegram failure message", async () => {
  const calls = fakeFetch({
    dispatchStatus: 401,
    dispatchBody: '{"message":"Bad credentials"}',
  });
  const alertEnv = {
    ...env,
    TELEGRAM_BOT_TOKEN: "tg-token-not-real",
    TELEGRAM_CHAT_ID: "12345",
  };

  await assert.rejects(
    worker.scheduled({ cron: "17 * * * *" }, alertEnv),
    /HTTP 401/,
  );

  const messages = calls.filter(isTelegram);
  assert.equal(messages.length, 1);
  assert.equal(
    messages[0].url,
    "https://api.telegram.org/bottg-token-not-real/sendMessage",
  );
  assert.equal(messages[0].init.method, "POST");
  const body = JSON.parse(messages[0].init.body);
  assert.equal(body.chat_id, "12345");
  assert.match(body.text, /monitor-alerts\.yml/);
  assert.match(body.text, /HTTP 401/);
  assert.ok(!body.text.includes(env.GITHUB_TOKEN));
});

test("a missing token can still send the Telegram failure message", async () => {
  const calls = fakeFetch();
  const alertEnv = {
    TELEGRAM_BOT_TOKEN: "tg-token-not-real",
    TELEGRAM_CHAT_ID: "12345",
  };

  await assert.rejects(
    worker.scheduled({ cron: "7 * * * *" }, alertEnv),
    /GITHUB_TOKEN secret is not set/,
  );

  const messages = calls.filter(isTelegram);
  assert.equal(messages.length, 1);
  assert.match(messages[0].url, /api\.telegram\.org\/bottg-token-not-real\/sendMessage$/);
  const body = JSON.parse(messages[0].init.body);
  assert.match(body.text, /GITHUB_TOKEN secret is not set/);
});

test("a Telegram failure does not hide the dispatch error", async () => {
  fakeFetch({
    dispatchStatus: 403,
    dispatchBody: '{"message":"Resource not accessible"}',
    telegram: new Error("telegram unreachable"),
  });
  const alertEnv = {
    ...env,
    TELEGRAM_BOT_TOKEN: "tg-token-not-real",
    TELEGRAM_CHAT_ID: "12345",
  };

  await assert.rejects(
    worker.scheduled({ cron: "17 * * * *" }, alertEnv),
    /dispatch monitor-alerts\.yml failed: HTTP 403/,
  );
});

test("a successful dispatch pings WORKER_HEARTBEAT_URL when it is set", async () => {
  const calls = fakeFetch();
  const hbEnv = { ...env, WORKER_HEARTBEAT_URL: "https://hc-ping.com/abc/" };

  await worker.scheduled({ cron: "17 * * * *" }, hbEnv);

  const pings = calls.filter((call) => call.url.startsWith("https://hc-ping.com/"));
  assert.equal(pings.length, 1);
  assert.equal(pings[0].url, "https://hc-ping.com/abc");
  assert.equal(pings[0].init.method, "GET");
});

test("each workflow uses its own heartbeat URL when one is set", async () => {
  const calls = fakeFetch();
  const hbEnv = {
    ...env,
    WORKER_HEARTBEAT_URL: "https://hc-ping.com/shared",
    WORKER_HEARTBEAT_URL_ALERTS: "https://hc-ping.com/alerts",
    WORKER_HEARTBEAT_URL_DIGEST: "https://hc-ping.com/digest",
  };

  await worker.scheduled({ cron: "17 * * * *" }, hbEnv);
  await worker.scheduled({ cron: "7 * * * *" }, hbEnv);

  assert.deepEqual(
    calls.filter((call) => call.url.startsWith("https://hc-ping.com/")).map((call) => call.url),
    ["https://hc-ping.com/alerts", "https://hc-ping.com/digest"],
  );
});

test("a transient dispatch failure is retried once and succeeds", async () => {
  const calls = fakeFetch({
    dispatchSequence: [
      { status: 503, body: "github busy" },
      { status: 204 },
    ],
  });

  await worker.scheduled({ cron: "17 * * * *" }, env);

  assert.equal(calls.filter(isDispatch).length, 2);
  assert.equal(calls.filter(isTelegram).length, 0);
});

test("a network failure is retried once and is not reported as a dispatch error", async () => {
  const calls = fakeFetch({
    dispatchSequence: [
      new TypeError("fetch failed"),
      { status: 204 },
    ],
  });

  await worker.scheduled({ cron: "17 * * * *" }, env);

  assert.equal(calls.filter(isDispatch).length, 2);
  assert.equal(calls.filter(isTelegram).length, 0);
});

test("a 5xx that persists pings the heartbeat /fail URL after the retry", async () => {
  const calls = fakeFetch({ dispatchStatus: 500, dispatchBody: "github down" });
  const hbEnv = { ...env, WORKER_HEARTBEAT_URL: "https://hc-ping.com/abc" };

  await assert.rejects(worker.scheduled({ cron: "17 * * * *" }, hbEnv), /HTTP 500/);

  assert.equal(calls.filter(isDispatch).length, 2);
  const pings = calls.filter((call) => call.url.startsWith("https://hc-ping.com/"));
  assert.equal(pings.length, 1);
  assert.equal(pings[0].url, "https://hc-ping.com/abc/fail");
});

test("a 403 is not retried", async () => {
  const calls = fakeFetch({ dispatchStatus: 403, dispatchBody: "no access" });

  await assert.rejects(worker.scheduled({ cron: "17 * * * *" }, env), /HTTP 403/);

  assert.equal(calls.filter(isDispatch).length, 1);
});

test("a 429 rate limit is not retried after a fixed second", async () => {
  const calls = fakeFetch({ dispatchStatus: 429, dispatchBody: "rate limited" });

  await assert.rejects(worker.scheduled({ cron: "17 * * * *" }, env), /HTTP 429/);

  assert.equal(calls.filter(isDispatch).length, 1);
});

test("every cron trigger is mapped to an existing workflow", async () => {
  const toml = await readFile(new URL("./wrangler.toml", import.meta.url), "utf8");
  const match = toml.match(/crons\s*=\s*\[([^\]]+)\]/);
  assert.ok(match, "wrangler.toml has no crons array");
  const crons = [...match[1].matchAll(/"([^"]+)"/g)].map((m) => m[1]);
  assert.deepEqual(crons.sort(), Object.keys(WORKFLOWS).sort());

  for (const workflow of Object.values(WORKFLOWS)) {
    await access(new URL(`../.github/workflows/${workflow}`, import.meta.url));
  }
});
