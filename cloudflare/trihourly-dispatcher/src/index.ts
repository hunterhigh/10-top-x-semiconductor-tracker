interface Env {
  GITHUB_DISPATCH_TOKEN: string;
  SCHEDULE_STATE: KVNamespace;
  GITHUB_OWNER: string;
  GITHUB_REPO: string;
}

const SLOT_MS = 3 * 60 * 60 * 1000;
const RETENTION_SECONDS = 2 * 24 * 60 * 60;
const MISSED_AFTER_MS = 6 * 60 * 60 * 1000;
const HEALTH_BRANCH = "ops-health";
const HEALTH_PATH = "sync_health.json";

function slotStartUtc(scheduledTime: number): string {
  return new Date(Math.floor(scheduledTime / SLOT_MS) * SLOT_MS).toISOString();
}

function githubHeaders(env: Env): Record<string, string> {
  return {
    Accept: "application/vnd.github+json",
    Authorization: `Bearer ${env.GITHUB_DISPATCH_TOKEN}`,
    "X-GitHub-Api-Version": "2026-03-10",
    "Content-Type": "application/json",
    "User-Agent": "x-traders-cloudflare-dispatcher",
  };
}

// The pipeline writes its own health, so a job GitHub never starts leaves the
// previous "healthy" in place. Returns the failed state to record, or null when
// a run reported recently or this incident is already recorded.
export function missedSyncState(state: any, scheduledTime: number): any | null {
  if (state.schema_version !== 1) throw new Error(`unsupported schema_version: ${state.schema_version}`);
  const observedAt = Date.parse(state.run.observed_at);
  if (scheduledTime - observedAt <= MISSED_AFTER_MS) return null;
  if (state.status === "failed" && state.error_code === "SYNC_MISSED") return null;

  const now = new Date(scheduledTime).toISOString().replace(".000Z", "Z");
  const incidentId = `${slotStartUtc(scheduledTime)}:SYNC_MISSED`;
  return {
    ...state,
    status: "failed",
    severity: "P1",
    stage: "scheduler",
    error_code: "SYNC_MISSED",
    summary: `No sync run has reported since ${state.run.observed_at}; check GitHub Actions and billing`,
    // `run` and `freshness` keep describing the last run that really reported.
    failure_state: {
      ...state.failure_state,
      consecutive_failures: (state.failure_state.consecutive_failures ?? 0) + 1,
      consecutive_degraded_runs: 0,
      incident_id: incidentId,
      last_error_at: now,
      last_error_code: "SYNC_MISSED",
      last_error_severity: "P1",
      last_error_run_url: null,
      last_actionable_incident_id: incidentId,
      last_actionable_error_at: now,
      last_actionable_error_code: "SYNC_MISSED",
      last_actionable_error_severity: "P1",
      last_actionable_error_run_url: null,
    },
  };
}

async function recordMissedSync(env: Env, scheduledTime: number): Promise<void> {
  const url = `https://api.github.com/repos/${env.GITHUB_OWNER}/${env.GITHUB_REPO}/contents/${HEALTH_PATH}`;
  const current = await fetch(`${url}?ref=${HEALTH_BRANCH}`, { headers: githubHeaders(env) });
  if (!current.ok) throw new Error(`health read failed: HTTP ${current.status}`);
  const file: any = await current.json();
  const bytes = Uint8Array.from(atob(file.content.replace(/\s/g, "")), (char) => char.charCodeAt(0));
  const next = missedSyncState(JSON.parse(new TextDecoder().decode(bytes)), scheduledTime);
  if (!next) return;

  const encoded = new TextEncoder().encode(JSON.stringify(next) + "\n");
  // `sha` makes this a compare-and-swap: a run that reports first wins.
  const updated = await fetch(url, {
    method: "PUT",
    headers: githubHeaders(env),
    body: JSON.stringify({
      message: "Record sync missed",
      content: btoa(String.fromCharCode(...encoded)),
      branch: HEALTH_BRANCH,
      sha: file.sha,
    }),
  });
  if (!updated.ok) throw new Error(`health write failed: HTTP ${updated.status}`);
  console.log(JSON.stringify({ outcome: "sync_missed_recorded", last_observed_at: next.run.observed_at }));
}

async function dispatch(env: Env, scheduledTime: number): Promise<void> {
  const slotUtc = slotStartUtc(scheduledTime);
  const key = `github-dispatch:${slotUtc}`;
  if (await env.SCHEDULE_STATE.get(key)) {
    console.log(JSON.stringify({ outcome: "already_dispatched", slot_utc: slotUtc }));
    return;
  }

  const dispatchedAtUtc = new Date().toISOString();
  const response = await fetch(
    `https://api.github.com/repos/${env.GITHUB_OWNER}/${env.GITHUB_REPO}/dispatches`,
    {
      method: "POST",
      headers: githubHeaders(env),
      body: JSON.stringify({
        event_type: "cloudflare_trihourly_sync",
        client_payload: {
          slot_utc: slotUtc,
          dispatched_at_utc: dispatchedAtUtc,
          scheduler: "cloudflare-cron",
        },
      }),
    },
  );

  if (!response.ok) {
    const detail = (await response.text()).slice(0, 500);
    throw new Error(`GitHub repository_dispatch failed: HTTP ${response.status} ${detail}`);
  }

  // Only mark a slot after GitHub accepted it. A transient failure remains
  // eligible for a retry; a duplicate delivery is also serialized by GitHub.
  await env.SCHEDULE_STATE.put(key, JSON.stringify({ slot_utc: slotUtc, dispatched_at_utc: dispatchedAtUtc }), {
    expirationTtl: RETENTION_SECONDS,
  });
  console.log(JSON.stringify({ outcome: "dispatched", slot_utc: slotUtc, dispatched_at_utc: dispatchedAtUtc }));
}

export default {
  async scheduled(controller: ScheduledController, env: Env, ctx: ExecutionContext): Promise<void> {
    ctx.waitUntil((async () => {
      try {
        await recordMissedSync(env, controller.scheduledTime);
      } catch (error) {
        // Health reporting must never stop the sync itself.
        console.error(JSON.stringify({ outcome: "health_check_failed", detail: String(error) }));
      }
      await dispatch(env, controller.scheduledTime);
    })());
  },
};
