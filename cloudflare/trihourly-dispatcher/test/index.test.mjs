import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import worker, { missedSyncState } from "../src/index.ts";

const NOW = Date.parse("2026-12-08T21:05:00Z");
const realFetch = globalThis.fetch;
afterEach(() => { globalThis.fetch = realFetch; });

function health(overrides = {}) {
  return {
    schema_version: 1, status: "healthy", severity: "none", stage: "complete",
    error_code: null, summary: "Sync and publication completed",
    run: { id: 1, observed_at: "2026-12-08T12:08:32Z" },
    freshness: { last_success_at: "2026-12-08T12:08:32Z" },
    metrics: {}, failure_state: { consecutive_failures: 0 },
    ...overrides,
  };
}

async function runWorker(getHealth) {
  const calls = [];
  globalThis.fetch = async (url, init = {}) => {
    calls.push({ url: String(url), method: init.method ?? "GET", body: init.body && JSON.parse(init.body) });
    if (String(url).includes("/contents/")) return init.method === "PUT" ? Response.json({}) : getHealth();
    return new Response(null, { status: 204 });
  };
  const env = {
    GITHUB_DISPATCH_TOKEN: "test", GITHUB_OWNER: "o", GITHUB_REPO: "r",
    SCHEDULE_STATE: { get: async () => null, put: async () => {} },
  };
  let pending;
  await worker.scheduled({ scheduledTime: NOW }, env, { waitUntil: (promise) => { pending = promise; } });
  await pending;
  return calls;
}

test("records a missed sync while keeping the last real run and freshness", () => {
  const before = health();
  const after = missedSyncState(before, NOW);
  assert.equal(after.status, "failed");
  assert.equal(after.error_code, "SYNC_MISSED");
  assert.deepEqual(after.run, before.run);
  assert.deepEqual(after.freshness, before.freshness);
  assert.equal(missedSyncState(after, NOW + 3 * 3600_000), null, "one record per incident");
});

test("leaves recently reported states alone, including specific failures", () => {
  const run = { id: 2, observed_at: "2026-12-08T18:08:00Z" };
  assert.equal(missedSyncState(health({ run }), NOW), null);
  assert.equal(missedSyncState(health({ run, status: "failed", error_code: "FETCH_ACCOUNT_FAILED" }), NOW), null);
});

test("writes health with compare-and-swap, then dispatches", async () => {
  const content = Buffer.from(JSON.stringify(health())).toString("base64");
  const calls = await runWorker(() => Response.json({ content, sha: "abc" }));
  assert.deepEqual(calls.map((call) => call.method), ["GET", "PUT", "POST"]);
  assert.equal(calls[1].body.sha, "abc");
  assert.equal(calls[1].body.branch, "ops-health");
});

test("a health failure does not stop the dispatch", async () => {
  const calls = await runWorker(() => new Response("down", { status: 500 }));
  assert.ok(calls.at(-1).url.endsWith("/dispatches"));
});
