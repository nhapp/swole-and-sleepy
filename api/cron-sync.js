// GET /api/cron-sync: called by Vercel Cron each morning (see "crons" in vercel.json) to start the sync
// after the usual 7 AM workout. Vercel's free plan fires these somewhere within the scheduled hour.
//
// If a CRON_SECRET environment variable is set, Vercel sends it and it's required. Without one, the
// call must come from Vercel's cron agent, and it never starts a run within 30 minutes of another,
// so the worst anyone could do is start one extra sync.

const { startSync } = require("./_github");

module.exports = async (req, res) => {
  res.setHeader("Cache-Control", "no-store");
  const secret = process.env.CRON_SECRET;
  const authorized = secret
    ? req.headers.authorization === `Bearer ${secret}`
    : String(req.headers["user-agent"] || "").startsWith("vercel-cron");
  if (!authorized) {
    res.status(401).json({ error: "Not authorized." });
    return;
  }
  if (!process.env.GITHUB_TOKEN) {
    res.status(501).json({ error: "GITHUB_TOKEN isn't set." });
    return;
  }
  const result = await startSync(process.env.GITHUB_TOKEN, 30 * 60 * 1000);
  res.status(result.code).json(result.body);
};
