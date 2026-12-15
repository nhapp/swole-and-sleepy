// Shared by api/refresh.js and api/cron-sync.js (files starting with "_" aren't routes on Vercel).

const REPO = "nhapp/swole-and-sleepy";
const WORKFLOW = "daily.yml";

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

// Start the sync workflow unless one is queued or running, or one started within `minGapMs`.
// Returns { code, body } for the caller to send.
async function startSync(token, minGapMs) {
  const runsRes = await gh(`/actions/workflows/${WORKFLOW}/runs?per_page=1`, token);
  if (runsRes.ok) {
    const run = ((await runsRes.json()).workflow_runs || [])[0];
    if (run && (run.status !== "completed" || Date.now() - Date.parse(run.created_at) < minGapMs)) {
      return { code: 200, body: { status: "already-running", started_at: run.created_at } };
    }
  }
  const dispatch = await gh(`/actions/workflows/${WORKFLOW}/dispatches`, token, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ref: "main", inputs: { probe: "false" } }),
  });
  if (dispatch.status === 204) return { code: 202, body: { status: "started" } };
  const text = await dispatch.text();
  let reason = "";
  try { reason = JSON.parse(text).message || ""; } catch { reason = text.slice(0, 200); }
  const hint = dispatch.status === 403 || dispatch.status === 404
    ? " Check the GITHUB_TOKEN has access to swole-and-sleepy with Actions: Read and write."
    : dispatch.status === 401 ? " The GITHUB_TOKEN is invalid or expired; make a new one and update it in Vercel." : "";
  return { code: 502, body: { error: `GitHub refused to start the sync (HTTP ${dispatch.status}${reason ? ": " + reason : ""}).${hint}` } };
}

module.exports = { gh, startSync };
