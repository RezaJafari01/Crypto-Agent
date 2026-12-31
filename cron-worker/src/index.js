// Cloudflare Worker cron that starts the monitor workflows on GitHub.
//
// GitHub's own schedule drops and delays runs on this repository, so one cron
// trigger per workflow calls workflow_dispatch. GITHUB_TOKEN is a Worker
// secret: a fine-grained GitHub token with "Actions: read and write" on the
// repo. No token lives in this file.
//
// A dispatch that fails for a short reason (a network error, a timeout or a
// 5xx) is tried once more before it is reported. A 401, 403, 404, 422 or 429
// will not clear in a second, so those fail at once. If a timeout happens
// after GitHub accepted the first call, the retry starts a second run; the
// shared concurrency group and the digest's --if-due guard absorb that.
//
// If a dispatch fails (for example, the token expired or GitHub refused the
// call), the Worker sends a Telegram message when TELEGRAM_BOT_TOKEN and
// TELEGRAM_CHAT_ID are set. If WORKER_HEARTBEAT_URL is set, each successful
// dispatch pings it and each failure pings its /fail URL, so an outside
// dead-man switch notices a Worker that stops running at all. This must be a
// separate check from the repository's HEARTBEAT_URL: a Worker ping only says
// the dispatch call ran, not that the poll workflow finished.

export const WORKFLOWS = {
  // The alert poll, every 30 minutes. Twice the runs halve the worst wait for
  // a critical alert; the state roll-up in monitor/store.py keeps the backup
  // under its 10 MB limit at this cadence.
  "17,47 * * * *": "monitor-alerts.yml",
  "7 * * * *": "monitor-digest.yml",
  "23 5 * * *": "monitor-live-check.yml",
  // The swap fast lane. Each run lasts about 5h45m, so the next dispatch is
  // queued by the workflow's own concurrency group and starts when it ends.
  "5 */5 * * *": "monitor-stream.yml",
};

// A separate check per workflow is what makes a dead-man switch meaningful:
// one shared URL gets two pings an hour, so one cron stopping cannot be seen.
const HEARTBEAT_ENV = {
  "monitor-alerts.yml": "WORKER_HEARTBEAT_URL_ALERTS",
  "monitor-digest.yml": "WORKER_HEARTBEAT_URL_DIGEST",
  "monitor-live-check.yml": "WORKER_HEARTBEAT_URL_LIVE",
  "monitor-stream.yml": "WORKER_HEARTBEAT_URL_STREAM",
};

const API = "https://api.github.com";
const TELEGRAM_API = "https://api.telegram.org";
// One retry, after a short pause. A second failure is reported as the run's
// error; only a transient failure earns the retry.
const RETRY_DELAY_MS = 1_000;

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function target(env) {
  const repo = env.GITHUB_REPO || "RezaJafari01/Crypto-Agent";
  const [owner, name] = repo.split("/");
  if (!owner || !name) {
    throw new Error("GITHUB_REPO must be owner/name");
  }
  return { owner, name, ref: env.GITHUB_REF || "main" };
}

async function dispatch(env, workflow) {
  const token = env.GITHUB_TOKEN;
  if (!token) {
    throw new Error("GITHUB_TOKEN secret is not set");
  }
  const { owner, name, ref } = target(env);
  let response;
  try {
    response = await fetch(
      `${API}/repos/${owner}/${name}/actions/workflows/${workflow}/dispatches`,
      {
        method: "POST",
        headers: {
          Authorization: `Bearer ${token}`,
          Accept: "application/vnd.github+json",
          "X-GitHub-Api-Version": "2022-11-28",
          "User-Agent": "crypto-monitor-cron",
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ ref }),
        signal: AbortSignal.timeout(10_000),
      },
    );
  } catch (error) {
    // A network failure or timeout did not get an answer: worth one more try.
    error.retryable = true;
    throw error;
  }
  if (response.status !== 204) {
    const detail = (await response.text()).slice(0, 300);
    const error = new Error(`dispatch ${workflow} failed: HTTP ${response.status} ${detail}`);
    // Only a server error is expected to clear in a second. A 429 rate limit
    // names its own reset time, which is too long to wait here.
    error.retryable = response.status >= 500;
    throw error;
  }
}

async function dispatch_with_retry(env, workflow) {
  for (let attempt = 1; ; attempt++) {
    try {
      await dispatch(env, workflow);
      return;
    } catch (error) {
      if (attempt === 2 || !error.retryable) {
        throw error;
      }
      console.error(`crypto-monitor-cron: ${error.message}; retrying once`);
      await sleep(RETRY_DELAY_MS);
    }
  }
}

function heartbeat_url(env, workflow) {
  const name = HEARTBEAT_ENV[workflow];
  if (!name) {
    return "";
  }
  const own = (env[name] || "").trim();
  if (own) {
    return own;
  }
  // The stream is dispatched every 5 hours, not every 30 minutes. Letting it
  // fall back to the shared URL could keep the poll's check green on its own.
  if (workflow === "monitor-stream.yml") {
    return "";
  }
  return (env.WORKER_HEARTBEAT_URL || "").trim();
}

async function ping_heartbeat(env, workflow, failed) {
  const raw = heartbeat_url(env, workflow);
  if (!raw) {
    return;
  }
  const base = raw.replace(/\/+$/, "");
  const url = failed ? `${base}/fail` : base;
  try {
    const response = await fetch(url, {
      method: "GET",
      signal: AbortSignal.timeout(5_000),
    });
    if (!response.ok) {
      console.error(
        `crypto-monitor-cron: heartbeat returned HTTP ${response.status}`,
      );
    }
  } catch (error) {
    console.error(`crypto-monitor-cron: heartbeat failed: ${error.message}`);
  }
}

async function alert_failure(env, workflow, detail) {
  const token = env.TELEGRAM_BOT_TOKEN;
  const chat = env.TELEGRAM_CHAT_ID;
  if (!token || !chat) {
    console.error(
      "crypto-monitor-cron: failure alert skipped: " +
        "TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are not both set",
    );
    return;
  }
  const text =
    `crypto-monitor-cron could not start ${workflow}: ${detail}. ` +
    "Alerts and digest may stop until this is fixed.";
  try {
    const response = await fetch(`${TELEGRAM_API}/bot${token}/sendMessage`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ chat_id: chat, text }),
      signal: AbortSignal.timeout(10_000),
    });
    if (!response.ok) {
      console.error(
        `crypto-monitor-cron: failure alert returned HTTP ${response.status}`,
      );
    }
  } catch (error) {
    console.error(`crypto-monitor-cron: failure alert failed: ${error.message}`);
  }
}

// ------------------------------------------------------------ state backup
//
// The poll and digest jobs keep monitor/data/monitor.db in an Actions cache,
// which is the only copy of the rule history. This route keeps an off-cache
// copy in Workers KV. Callers authenticate with a short-lived GitHub OIDC
// token instead of a shared secret: the token names this repository, the main
// branch and the audience below, and the Worker verifies its RS256 signature
// against GitHub's published keys. The backup holds balances and position ids,
// so an unauthenticated request gets 401 and nothing else.
const STATE_AUDIENCE = "crypto-monitor-state";
const OIDC_ISSUER = "https://token.actions.githubusercontent.com";
const STATE_KEY = "monitor-db";
// The upload before the newest one. A PUT copies the current newest body here
// first, so one bad upload (a stale database restored from an old cache entry,
// or one that passes the quick check and is still wrong) is never the only
// copy in KV. A GET with ?slot=prev reads it, which is how a restore falls
// back when the newest one fails its check.
const STATE_PREV_KEY = "monitor-db-prev";
// The database is a few megabytes at the 30-minute poll; this refuses an
// oversized write before it reaches KV (whose value limit is 25 MiB).
const MAX_STATE_BYTES = 10 * 1024 * 1024;

function base64url_bytes(part) {
  const padded = part.replace(/-/g, "+").replace(/_/g, "/") +
    "===".slice((part.length + 3) % 4);
  const raw = atob(padded);
  const bytes = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; i++) {
    bytes[i] = raw.charCodeAt(i);
  }
  return bytes;
}

function json_part(part) {
  return JSON.parse(new TextDecoder().decode(base64url_bytes(part)));
}

export async function verify_state_token(
  authorization,
  env,
  fetchImpl = globalThis.fetch,
  nowSeconds = Math.floor(Date.now() / 1000),
) {
  const match = /^Bearer\s+(\S+)$/i.exec((authorization || "").trim());
  if (!match) {
    return false;
  }
  const parts = match[1].split(".");
  if (parts.length !== 3) {
    return false;
  }
  let header;
  let payload;
  try {
    header = json_part(parts[0]);
    payload = json_part(parts[1]);
  } catch {
    return false;
  }
  if (!header || header.alg !== "RS256" || !header.kid) {
    return false;
  }
  if (payload.iss !== OIDC_ISSUER) {
    return false;
  }
  const aud = payload.aud;
  const audOk = aud === STATE_AUDIENCE ||
    (Array.isArray(aud) && aud.includes(STATE_AUDIENCE));
  if (!audOk) {
    return false;
  }
  const repo = env.GITHUB_REPO || "RezaJafari01/Crypto-Agent";
  if (payload.repository !== repo || payload.ref !== "refs/heads/main") {
    return false;
  }
  if (typeof payload.exp !== "number" || payload.exp <= nowSeconds) {
    return false;
  }
  if (typeof payload.nbf === "number" && payload.nbf > nowSeconds + 60) {
    return false;
  }
  let jwks;
  try {
    const response = await fetchImpl(`${OIDC_ISSUER}/.well-known/jwks`, {
      headers: { "User-Agent": "crypto-monitor-cron" },
      signal: AbortSignal.timeout(5_000),
    });
    if (!response.ok) {
      return false;
    }
    jwks = await response.json();
  } catch {
    return false;
  }
  const key = (jwks.keys || []).find(
    (candidate) => candidate.kid === header.kid && candidate.kty === "RSA",
  );
  if (!key) {
    return false;
  }
  try {
    const imported = await crypto.subtle.importKey(
      "jwk",
      { kty: key.kty, n: key.n, e: key.e },
      { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" },
      false,
      ["verify"],
    );
    return await crypto.subtle.verify(
      "RSASSA-PKCS1-v1_5",
      imported,
      base64url_bytes(parts[2]),
      new TextEncoder().encode(`${parts[0]}.${parts[1]}`),
    );
  } catch {
    return false;
  }
}

export async function state_response(
  request,
  env,
  fetchImpl = globalThis.fetch,
) {
  if (!(await verify_state_token(request.headers.get("Authorization"), env, fetchImpl))) {
    return new Response("unauthorized\n", {
      status: 401,
      headers: { "content-type": "text/plain; charset=utf-8" },
    });
  }
  if (!env.STATE) {
    return new Response("state store not configured\n", {
      status: 503,
      headers: { "content-type": "text/plain; charset=utf-8" },
    });
  }
  const slot = new URL(request.url).searchParams.get("slot") || "";
  if (slot && slot !== "prev") {
    return new Response("unknown slot\n", {
      status: 400,
      headers: { "content-type": "text/plain; charset=utf-8" },
    });
  }
  if (request.method === "GET") {
    const stored = await env.STATE.get(
      slot === "prev" ? STATE_PREV_KEY : STATE_KEY,
      { type: "arrayBuffer" },
    );
    if (!stored) {
      return new Response("no backup\n", {
        status: 404,
        headers: { "content-type": "text/plain; charset=utf-8" },
      });
    }
    return new Response(stored, {
      status: 200,
      headers: {
        "content-type": "application/octet-stream",
        "cache-control": "no-store",
      },
    });
  }
  if (request.method === "PUT") {
    if (slot) {
      return new Response("slot is for GET only\n", {
        status: 400,
        headers: { "content-type": "text/plain; charset=utf-8" },
      });
    }
    const body = await request.arrayBuffer();
    if (!body.byteLength) {
      return new Response("empty body\n", {
        status: 400,
        headers: { "content-type": "text/plain; charset=utf-8" },
      });
    }
    if (body.byteLength > MAX_STATE_BYTES) {
      return new Response("too large\n", {
        status: 413,
        headers: { "content-type": "text/plain; charset=utf-8" },
      });
    }
    // Copy the current newest body to the previous slot before replacing it,
    // so a bad upload cannot be the only copy in KV.
    const current = await env.STATE.get(STATE_KEY, { type: "arrayBuffer" });
    if (current && current.byteLength) {
      await env.STATE.put(STATE_PREV_KEY, current);
    }
    await env.STATE.put(STATE_KEY, body);
    return new Response(null, { status: 204 });
  }
  return new Response("method not allowed\n", {
    status: 405,
    headers: { allow: "GET, PUT", "content-type": "text/plain; charset=utf-8" },
  });
}

export default {
  async scheduled(event, env) {
    const workflow = WORKFLOWS[event.cron];
    if (!workflow) {
      console.error(`crypto-monitor-cron: unknown cron trigger ${event.cron}`);
      return;
    }
    try {
      await dispatch_with_retry(env, workflow);
    } catch (error) {
      console.error(`crypto-monitor-cron: ${error.message}`);
      await alert_failure(env, workflow, error.message);
      await ping_heartbeat(env, workflow, true);
      throw error;
    }
    await ping_heartbeat(env, workflow, false);
    console.log(`crypto-monitor-cron: dispatched ${workflow} on ${target(env).ref}`);
  },

  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname === "/state") {
      return state_response(request, env);
    }
    return new Response("crypto-monitor-cron: scheduled trigger only\n", {
      status: 404,
      headers: { "content-type": "text/plain; charset=utf-8" },
    });
  },
};
