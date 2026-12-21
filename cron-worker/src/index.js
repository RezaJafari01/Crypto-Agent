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
  "17 * * * *": "monitor-alerts.yml",
  "7 * * * *": "monitor-digest.yml",
  "23 5 * * *": "monitor-live-check.yml",
};

// A separate check per workflow is what makes a dead-man switch meaningful:
// one shared URL gets two pings an hour, so one cron stopping cannot be seen.
const HEARTBEAT_ENV = {
  "monitor-alerts.yml": "WORKER_HEARTBEAT_URL_ALERTS",
  "monitor-digest.yml": "WORKER_HEARTBEAT_URL_DIGEST",
  "monitor-live-check.yml": "WORKER_HEARTBEAT_URL_LIVE",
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
  return ((name && env[name]) || env.WORKER_HEARTBEAT_URL || "").trim();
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

  async fetch() {
    return new Response("crypto-monitor-cron: scheduled trigger only\n", {
      status: 404,
      headers: { "content-type": "text/plain; charset=utf-8" },
    });
  },
};
