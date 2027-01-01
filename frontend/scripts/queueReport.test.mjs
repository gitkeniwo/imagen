// Run: npm test   (node --test, no extra dependencies; Node strips the types)
import assert from "node:assert/strict";
import { test } from "node:test";
import { queueCounts } from "../src/queueReport.ts";

test("only tasks not yet submitted count as queued", () => {
  const tasks = [
    { status: "pending" },
    // Refused by the server's daily limit: still only on this Mac.
    { status: "pending", pausedReason: "daily_limit" },
    { status: "running" },
    { status: "running", phase: { phase: "waiting" } },
    { status: "cancelling" },
    { status: "success" },
    { status: "blocked" },
    { status: "error" },
    { status: "skipped" },
  ];
  assert.deepEqual(queueCounts(tasks), { queued: 2, running: 3 });
});

test("an empty queue reports nothing", () => {
  assert.deepEqual(queueCounts([]), { queued: 0, running: 0 });
});
