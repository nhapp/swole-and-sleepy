// POST /api/refresh: starts the "Daily swole sync" GitHub workflow on demand.
//
// Needs one Vercel environment variable, GITHUB_TOKEN: a fine-grained GitHub token limited to the
// swole-and-sleepy repository with "Actions: Read and write" permission.
//
// Who may trigger it: the caller sends a proof derived from the passphrase (HMAC, so it can't decrypt
// anything). Its SHA-256 must match `refresh_check`, which the sync writes in plain text into the
// public data.enc.json envelope. The function never sees the passphrase and stores no secret of its own.

const crypto = require("crypto");

const REPO = "nhapp/swole-and-sleepy";
const WORKFLOW = "daily.yml";
const MIN_GAP_MS = 3 * 60 * 1000; // don't start a new run within 3 minutes of the last one

async function gh(path, token, init = {}) {
  return fetch(`https://api.github.com/repos/${REPO}${path}`, {
    ...init,
    headers: {
      Accept: "application/vnd.github+json",
      Authorization: `Bearer ${token}`,
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "swole-and-sleepy-refresh",
      ...(init.headers || {}),
    },
  });
}

function sameHex(a, b) {
  const x = Buffer.from(String(a), "utf8");
  const y = Buffer.from(String(b), "utf8");
  return x.length === y.length && crypto.timingSafeEqual(x, y);
}

module.exports = async (req, res) => {
  res.setHeader("Cache-Control", "no-store");
  if (req.method !== "POST") {
    res.status(405).json({ error: "Use POST." });
    return;
  }
  const token = process.env.GITHUB_TOKEN;
  if (!token) {
    res.status(501).json({ error: "Refresh isn't set up yet: add GITHUB_TOKEN in Vercel (see README)." });
    return;
  }

  const proof = req.body && typeof req.body === "object" ? req.body.proof : null;
  if (typeof proof !== "string" || !/^[0-9a-f]{64}$/.test(proof)) {
    res.status(400).json({ error: "Missing proof." });
    return;
  }
  const host = req.headers["x-forwarded-host"] || req.headers.host;
  const envRes = await fetch(`https://${host}/data.enc.json`, { cache: "no-store" });
  const envelope = envRes.ok ? await envRes.json() : {};
  if (!envelope.refresh_check) {
    res.status(503).json({ error: "The data file has no refresh check yet. It appears after the next sync." });
    return;
  }
  const digest = crypto.createHash("sha256").update(proof, "utf8").digest("hex");
  if (!sameHex(digest, envelope.refresh_check)) {
    res.status(403).json({ error: "Not authorized." });
    return;
  }

  // Skip if a sync is already queued or running, or one started moments ago.
  const runsRes = await gh(`/actions/workflows/${WORKFLOW}/runs?per_page=1`, token);
  if (runsRes.ok) {
    const run = ((await runsRes.json()).workflow_runs || [])[0];
    if (run && (run.status !== "completed" || Date.now() - Date.parse(run.created_at) < MIN_GAP_MS)) {
      res.status(200).json({ status: "already-running", started_at: run.created_at });
      return;
    }
  }

  const dispatch = await gh(`/actions/workflows/${WORKFLOW}/dispatches`, token, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ref: "main", inputs: { probe: "false" } }),
  });
  if (dispatch.status !== 204) {
    const text = await dispatch.text();
    let reason = "";
    try { reason = JSON.parse(text).message || ""; } catch { reason = text.slice(0, 200); }
    const hint = dispatch.status === 403 || dispatch.status === 404
      ? " Check the GITHUB_TOKEN has access to swole-and-sleepy with Actions: Read and write."
      : dispatch.status === 401 ? " The GITHUB_TOKEN is invalid or expired; make a new one and update it in Vercel." : "";
    res.status(502).json({ error: `GitHub refused to start the sync (HTTP ${dispatch.status}${reason ? ": " + reason : ""}).${hint}` });
    return;
  }
  res.status(202).json({ status: "started" });
};
