// POST /api/refresh: starts the "Daily swole sync" GitHub workflow on demand.
//
// Needs one Vercel environment variable, GITHUB_TOKEN: a fine-grained GitHub token limited to the
// swole-and-sleepy repository with "Actions: Read and write" permission.
//
// Who may trigger it: the caller sends a proof derived from the passphrase (HMAC, so it can't decrypt
// anything). Its SHA-256 must match `refresh_check`, which the sync writes in plain text into the
// public data.enc.json envelope. The function never sees the passphrase and stores no secret of its own.

const crypto = require("crypto");

const { startSync } = require("./_github");

const MIN_GAP_MS = 3 * 60 * 1000; // don't start a new run within 3 minutes of the last one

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

  const result = await startSync(token, MIN_GAP_MS);
  res.status(result.code).json(result.body);
};
