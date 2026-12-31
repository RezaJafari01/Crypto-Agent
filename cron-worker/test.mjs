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
  await worker.scheduled({ cron: "17,47 * * * *" }, env);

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
    worker.scheduled({ cron: "17,47 * * * *" }, {}),
    /GITHUB_TOKEN secret is not set/,
  );
  assert.equal(calls.length, 0);
});

test("a refused dispatch reports the status without the token", async () => {
  fakeFetch({ dispatchStatus: 403, dispatchBody: '{"message":"Resource not accessible by personal access token"}' });
  let error;
  try {
    await worker.scheduled({ cron: "17,47 * * * *" }, env);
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
    worker.scheduled({ cron: "17,47 * * * *" }, alertEnv),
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
    worker.scheduled({ cron: "17,47 * * * *" }, alertEnv),
    /dispatch monitor-alerts\.yml failed: HTTP 403/,
  );
});

test("a successful dispatch pings WORKER_HEARTBEAT_URL when it is set", async () => {
  const calls = fakeFetch();
  const hbEnv = { ...env, WORKER_HEARTBEAT_URL: "https://hc-ping.com/abc/" };

  await worker.scheduled({ cron: "17,47 * * * *" }, hbEnv);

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

  await worker.scheduled({ cron: "17,47 * * * *" }, hbEnv);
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

  await worker.scheduled({ cron: "17,47 * * * *" }, env);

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

  await worker.scheduled({ cron: "17,47 * * * *" }, env);

  assert.equal(calls.filter(isDispatch).length, 2);
  assert.equal(calls.filter(isTelegram).length, 0);
});

test("a 5xx that persists pings the heartbeat /fail URL after the retry", async () => {
  const calls = fakeFetch({ dispatchStatus: 500, dispatchBody: "github down" });
  const hbEnv = { ...env, WORKER_HEARTBEAT_URL: "https://hc-ping.com/abc" };

  await assert.rejects(worker.scheduled({ cron: "17,47 * * * *" }, hbEnv), /HTTP 500/);

  assert.equal(calls.filter(isDispatch).length, 2);
  const pings = calls.filter((call) => call.url.startsWith("https://hc-ping.com/"));
  assert.equal(pings.length, 1);
  assert.equal(pings[0].url, "https://hc-ping.com/abc/fail");
});

test("a 403 is not retried", async () => {
  const calls = fakeFetch({ dispatchStatus: 403, dispatchBody: "no access" });

  await assert.rejects(worker.scheduled({ cron: "17,47 * * * *" }, env), /HTTP 403/);

  assert.equal(calls.filter(isDispatch).length, 1);
});

test("a 429 rate limit is not retried after a fixed second", async () => {
  const calls = fakeFetch({ dispatchStatus: 429, dispatchBody: "rate limited" });

  await assert.rejects(worker.scheduled({ cron: "17,47 * * * *" }, env), /HTTP 429/);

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

test("the stream cron dispatches monitor-stream.yml every 5 hours", async () => {
  const calls = fakeFetch();
  await worker.scheduled({ cron: "5 */5 * * *" }, env);

  const dispatches = calls.filter(isDispatch);
  assert.equal(dispatches.length, 1);
  assert.match(dispatches[0].url, /\/workflows\/monitor-stream\.yml\/dispatches$/);
  assert.equal(dispatches[0].init.method, "POST");
});

test("the stream never falls back to the shared worker heartbeat", async () => {
  const calls = fakeFetch();
  const hbEnv = {
    ...env,
    WORKER_HEARTBEAT_URL: "https://hc-ping.com/shared",
    WORKER_HEARTBEAT_URL_STREAM: "https://hc-ping.com/stream",
  };
  await worker.scheduled({ cron: "5 */5 * * *" }, { ...env, WORKER_HEARTBEAT_URL: "https://hc-ping.com/shared" });
  let pings = calls.filter((call) => call.url.startsWith("https://hc-ping.com/"));
  assert.equal(pings.length, 0, "stream must not ping the shared hourly check");

  const calls2 = fakeFetch();
  await worker.scheduled({ cron: "5 */5 * * *" }, hbEnv);
  pings = calls2.filter((call) => call.url.startsWith("https://hc-ping.com/"));
  assert.deepEqual(pings.map((call) => call.url), ["https://hc-ping.com/stream"]);
});

// ----------------------------------------------------------- state backup
import { generateKeyPairSync, sign as signBytes } from "node:crypto";
import { state_response, verify_state_token } from "./src/index.js";

function b64url(value) {
  return Buffer.from(value).toString("base64")
    .replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function makeJwt(overrides = {}, { kid = "test-kid", alg = "RS256" } = {}) {
  const { publicKey, privateKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
  const jwk = { ...publicKey.export({ format: "jwk" }), kid, use: "sig", alg: "RS256" };
  const now = Math.floor(Date.now() / 1000);
  const payload = {
    iss: "https://token.actions.githubusercontent.com",
    aud: "crypto-monitor-state",
    repository: "RezaJafari01/Crypto-Agent",
    ref: "refs/heads/main",
    exp: now + 600,
    nbf: now - 10,
    ...overrides,
  };
  const header = b64url(JSON.stringify({ alg, kid, typ: "JWT" }));
  const body = b64url(JSON.stringify(payload));
  const signature = alg === "none"
    ? ""
    : b64url(signBytes("RSA-SHA256", Buffer.from(`${header}.${body}`), privateKey));
  return { token: `${header}.${body}.${signature}`, jwks: { keys: [jwk] }, now };
}

const jwksFetch = (jwks) => async () => new Response(JSON.stringify(jwks), { status: 200 });

function fakeKv() {
  const store = new Map();
  return {
    store,
    async get(key) { return store.has(key) ? store.get(key) : null; },
    async put(key, value) { store.set(key, value); },
  };
}

test("a valid GitHub OIDC token is accepted for this repo and branch", async () => {
  const { token, jwks, now } = makeJwt();
  assert.equal(
    await verify_state_token(`Bearer ${token}`, env, jwksFetch(jwks), now),
    true,
  );
});

test("state tokens with the wrong audience, repo, ref, time or signature are refused", async () => {
  for (const overrides of [
    { aud: "something-else" },
    { repository: "attacker/Crypto-Agent" },
    { ref: "refs/heads/feature" },
    { exp: Math.floor(Date.now() / 1000) - 1 },
    { exp: undefined },
    { nbf: Math.floor(Date.now() / 1000) + 3600 },
    { iss: "https://evil.example" },
  ]) {
    const { token, jwks, now } = makeJwt(overrides);
    assert.equal(
      await verify_state_token(`Bearer ${token}`, env, jwksFetch(jwks), now),
      false,
      JSON.stringify(overrides),
    );
  }
  for (const alg of ["none", "HS256"]) {
    const { token, jwks, now } = makeJwt({}, { alg });
    assert.equal(
      await verify_state_token(`Bearer ${token}`, env, jwksFetch(jwks), now),
      false,
      `alg ${alg}`,
    );
  }
  const { token, jwks, now } = makeJwt();
  const otherJwks = {
    keys: jwks.keys.map((key) => ({ ...key, kid: "other-kid" })),
  };
  assert.equal(
    await verify_state_token(`Bearer ${token}`, env, jwksFetch(otherJwks), now),
    false,
  );
  assert.equal(
    await verify_state_token(`Bearer ${token.slice(0, -2)}xx`, env, jwksFetch(jwks), now),
    false,
  );
  assert.equal(await verify_state_token("", env, jwksFetch(jwks), now), false);
  assert.equal(await verify_state_token("Bearer abc", env, jwksFetch(jwks), now), false);
});

test("the state route stores and returns the database only for a valid token", async () => {
  const { token, jwks } = makeJwt();
  const fetchJwks = jwksFetch(jwks);
  const kv = fakeKv();
  const stateEnv = { ...env, STATE: kv };
  const url = "https://crypto-monitor-cron.rj-jafaryreza.workers.dev/state";
  const auth = { Authorization: `Bearer ${token}` };

  // Unauthenticated read: 401 and nothing from KV.
  const anon = await state_response(new Request(url), stateEnv, fetchJwks);
  assert.equal(anon.status, 401);
  assert.equal(kv.store.size, 0);

  // Nothing stored yet: 404.
  const missing = await state_response(new Request(url, { headers: auth }), stateEnv, fetchJwks);
  assert.equal(missing.status, 404);

  // Upload then download byte for byte.
  const bytes = new Uint8Array([0, 1, 2, 250, 255]);
  const put = await state_response(
    new Request(url, { method: "PUT", headers: auth, body: bytes }),
    stateEnv,
    fetchJwks,
  );
  assert.equal(put.status, 204);
  const got = await state_response(new Request(url, { headers: auth }), stateEnv, fetchJwks);
  assert.equal(got.status, 200);
  assert.deepEqual(new Uint8Array(await got.arrayBuffer()), bytes);

  // Empty and other methods are refused; a missing binding is 503.
  const empty = await state_response(
    new Request(url, { method: "PUT", headers: auth }),
    stateEnv,
    fetchJwks,
  );
  assert.equal(empty.status, 400);
  const del = await state_response(
    new Request(url, { method: "DELETE", headers: auth }),
    stateEnv,
    fetchJwks,
  );
  assert.equal(del.status, 405);
  const noKv = await state_response(
    new Request(url, { headers: auth }),
    { ...env },
    fetchJwks,
  );
  assert.equal(noKv.status, 503);
});

test("state backup keeps the previous upload in the prev slot", async () => {
  const { token, jwks } = makeJwt();
  const fetchJwks = jwksFetch(jwks);
  const kv = fakeKv();
  const stateEnv = { ...env, STATE: kv };
  const url = "https://crypto-monitor-cron.rj-jafaryreza.workers.dev/state";
  const auth = { Authorization: `Bearer ${token}` };
  const first = new Uint8Array([1, 1, 1]);
  const second = new Uint8Array([2, 2, 2]);

  // First upload: nothing was there to keep as the previous slot.
  const put1 = await state_response(
    new Request(url, { method: "PUT", headers: auth, body: first }),
    stateEnv,
    fetchJwks,
  );
  assert.equal(put1.status, 204);
  const prevMissing = await state_response(
    new Request(url + "?slot=prev", { headers: auth }),
    stateEnv,
    fetchJwks,
  );
  assert.equal(prevMissing.status, 404);

  // Second upload: the first body moves to the previous slot.
  const put2 = await state_response(
    new Request(url, { method: "PUT", headers: auth, body: second }),
    stateEnv,
    fetchJwks,
  );
  assert.equal(put2.status, 204);
  const newest = await state_response(
    new Request(url, { headers: auth }),
    stateEnv,
    fetchJwks,
  );
  assert.deepEqual(new Uint8Array(await newest.arrayBuffer()), second);
  const prev = await state_response(
    new Request(url + "?slot=prev", { headers: auth }),
    stateEnv,
    fetchJwks,
  );
  assert.deepEqual(new Uint8Array(await prev.arrayBuffer()), first);

  // Unknown slots and a PUT to a slot are refused.
  const unknown = await state_response(
    new Request(url + "?slot=next", { headers: auth }),
    stateEnv,
    fetchJwks,
  );
  assert.equal(unknown.status, 400);
  const putPrev = await state_response(
    new Request(url + "?slot=prev", { method: "PUT", headers: auth, body: first }),
    stateEnv,
    fetchJwks,
  );
  assert.equal(putPrev.status, 400);
});
