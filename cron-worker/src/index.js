// Cloudflare Worker cron that starts the monitor workflows on GitHub.
//
// GitHub's own schedule drops and delays runs on this repository, so one cron
// trigger per workflow calls workflow_dispatch. GITHUB_TOKEN is a Worker
// secret: a fine-grained GitHub token with "Actions: read and write" on the
// repo. No token lives in this file.

export const WORKFLOWS = {
  "17 * * * *": "monitor-alerts.yml",
  "7 * * * *": "monitor-digest.yml",
};

const API = "https://api.github.com";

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
  const response = await fetch(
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
    },
  );
  if (response.status !== 204) {
    const detail = (await response.text()).slice(0, 300);
    throw new Error(`dispatch ${workflow} failed: HTTP ${response.status} ${detail}`);
  }
}

export default {
  async scheduled(event, env) {
    const workflow = WORKFLOWS[event.cron];
    if (!workflow) {
      console.error(`crypto-monitor-cron: unknown cron trigger ${event.cron}`);
      return;
    }
    await dispatch(env, workflow);
    console.log(`crypto-monitor-cron: dispatched ${workflow} on ${target(env).ref}`);
  },

  async fetch() {
    return new Response("crypto-monitor-cron: scheduled trigger only\n", {
      status: 404,
      headers: { "content-type": "text/plain; charset=utf-8" },
    });
  },
};
