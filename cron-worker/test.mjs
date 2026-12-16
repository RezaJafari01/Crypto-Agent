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
