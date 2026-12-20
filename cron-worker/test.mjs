import test from "node:test";
import assert from "node:assert/strict";
import { readFile, access } from "node:fs/promises";
import worker, { WORKFLOWS } from "./src/index.js";

const env = { GITHUB_TOKEN: "test-token-not-real" };

function captureFetch(status = 204, body = null) {
  const calls = [];
  globalThis.fetch = async (url, init = {}) => {
    calls.push({ url: String(url), init });
    return new Response(body, { status });
  };
  return calls;
}

function routeFetch(github, telegram = { status: 200, body: '{"ok":true}' }, extra = null) {
  const calls = [];
  globalThis.fetch = async (url, init = {}) => {
    const href = String(url);
    calls.push({ url: href, init });
    if (href.includes("api.github.com")) {
      if (github instanceof Error) {
        throw github;
      }
      return new Response(github.body ?? null, { status: github.status ?? 200 });
    }
    if (href.includes("api.telegram.org")) {
      if (telegram instanceof Error) {
        throw telegram;
      }
      return new Response(telegram.body ?? null, { status: telegram.status ?? 200 });
    }
    if (extra) {
      if (extra instanceof Error) {
        throw extra;
      }
      return new Response(extra.body ?? null, { status: extra.status ?? 200 });
    }
    return new Response(null, { status: 200 });
  };
  return calls;
}

test("the alerts cron dispatches monitor-alerts.yml on main", async () => {
  const calls = captureFetch();
  await worker.scheduled({ cron: "17 * * * *" }, env);

  assert.equal(calls.length, 1);
  assert.equal(
    calls[0].url,
    "https://api.github.com/repos/RezaJafari01/Crypto-Agent/actions/workflows/monitor-alerts.yml/dispatches",
  );
  assert.equal(calls[0].init.method, "POST");
  assert.equal(calls[0].init.headers.Authorization, `Bearer ${env.GITHUB_TOKEN}`);
  assert.equal(calls[0].init.headers["User-Agent"], "crypto-monitor-cron");
  assert.deepEqual(JSON.parse(calls[0].init.body), { ref: "main" });
});

test("the digest cron dispatches monitor-digest.yml", async () => {
  const calls = captureFetch();
  await worker.scheduled({ cron: "7 * * * *" }, env);

  assert.equal(calls.length, 1);
  assert.match(calls[0].url, /\/workflows\/monitor-digest\.yml\/dispatches$/);
  assert.equal(calls[0].init.method, "POST");
});

test("an unknown cron trigger makes no request", async () => {
  const calls = captureFetch();
  await worker.scheduled({ cron: "0 0 * * *" }, env);
  assert.equal(calls.length, 0);
});

test("a missing token fails before any request", async () => {
  const calls = captureFetch();
  await assert.rejects(
    worker.scheduled({ cron: "17 * * * *" }, {}),
    /GITHUB_TOKEN secret is not set/,
  );
  assert.equal(calls.length, 0);
});

test("a refused dispatch reports the status without the token", async () => {
  captureFetch(403, '{"message":"Resource not accessible by personal access token"}');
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
  const calls = routeFetch({
    status: 401,
    body: '{"message":"Bad credentials"}',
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

  assert.equal(calls.length, 2);
  assert.equal(
    calls[1].url,
    "https://api.telegram.org/bottg-token-not-real/sendMessage",
  );
  assert.equal(calls[1].init.method, "POST");
  const body = JSON.parse(calls[1].init.body);
  assert.equal(body.chat_id, "12345");
  assert.match(body.text, /monitor-alerts\.yml/);
  assert.match(body.text, /HTTP 401/);
  assert.ok(!body.text.includes(env.GITHUB_TOKEN));
});

test("a missing token can still send the Telegram failure message", async () => {
  const calls = routeFetch({ status: 204 });
  const alertEnv = {
    TELEGRAM_BOT_TOKEN: "tg-token-not-real",
    TELEGRAM_CHAT_ID: "12345",
  };

  await assert.rejects(
    worker.scheduled({ cron: "7 * * * *" }, alertEnv),
    /GITHUB_TOKEN secret is not set/,
  );

  assert.equal(calls.length, 1);
  assert.match(calls[0].url, /api\.telegram\.org\/bottg-token-not-real\/sendMessage$/);
  const body = JSON.parse(calls[0].init.body);
  assert.match(body.text, /GITHUB_TOKEN secret is not set/);
});

test("a Telegram failure does not hide the dispatch error", async () => {
  routeFetch(
    { status: 403, body: '{"message":"Resource not accessible"}' },
    new Error("telegram unreachable"),
  );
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
  const calls = routeFetch({ status: 204 });
  const hbEnv = { ...env, WORKER_HEARTBEAT_URL: "https://hc-ping.com/abc/" };

  await worker.scheduled({ cron: "17 * * * *" }, hbEnv);

  assert.equal(calls.length, 2);
  assert.equal(calls[1].url, "https://hc-ping.com/abc");
  assert.equal(calls[1].init.method, "GET");
});

test("each workflow uses its own heartbeat URL when one is set", async () => {
  const calls = routeFetch({ status: 204 });
  const hbEnv = {
    ...env,
    WORKER_HEARTBEAT_URL: "https://hc-ping.com/shared",
    WORKER_HEARTBEAT_URL_ALERTS: "https://hc-ping.com/alerts",
    WORKER_HEARTBEAT_URL_DIGEST: "https://hc-ping.com/digest",
  };

  await worker.scheduled({ cron: "17 * * * *" }, hbEnv);
  await worker.scheduled({ cron: "7 * * * *" }, hbEnv);

  assert.deepEqual(
    calls.map((call) => call.url),
    [
      "https://api.github.com/repos/RezaJafari01/Crypto-Agent/actions/workflows/monitor-alerts.yml/dispatches",
      "https://hc-ping.com/alerts",
      "https://api.github.com/repos/RezaJafari01/Crypto-Agent/actions/workflows/monitor-digest.yml/dispatches",
      "https://hc-ping.com/digest",
    ],
  );
});

test("a failed dispatch pings the heartbeat /fail URL", async () => {
  const calls = routeFetch({ status: 500, body: "github down" });
  const hbEnv = { ...env, WORKER_HEARTBEAT_URL: "https://hc-ping.com/abc" };

  await assert.rejects(worker.scheduled({ cron: "17 * * * *" }, hbEnv), /HTTP 500/);

  assert.equal(calls.length, 2);
  assert.equal(calls[1].url, "https://hc-ping.com/abc/fail");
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
