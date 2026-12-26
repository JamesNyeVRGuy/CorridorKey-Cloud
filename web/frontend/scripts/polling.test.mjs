import assert from "node:assert/strict";
import test from "node:test";
import { createJobAnnouncer } from "../lib/jobAnnouncer.ts";
import { POLL_INTERVAL_MS, startPolling } from "../lib/poller.ts";

function setup(t, { hidden = false } = {}) {
  t.mock.timers.enable({ apis: ["setInterval"] });
  const env = { polls: 0, hidden, listener: null };
  env.stop = startPolling({
    poll: () => env.polls++,
    isHidden: () => env.hidden,
    onVisibilityChange(listener) {
      env.listener = listener;
      return () => (env.listener = null);
    },
  });
  env.tick = (ms) => t.mock.timers.tick(ms);
  env.setHidden = (value) => {
    env.hidden = value;
    env.listener?.();
  };
  return env;
}

test("polls every 30s, not at once", (t) => {
  const env = setup(t);
  assert.equal(POLL_INTERVAL_MS, 30_000);
  env.tick(POLL_INTERVAL_MS - 1);
  assert.equal(env.polls, 0);
  env.tick(1);
  env.tick(POLL_INTERVAL_MS);
  assert.equal(env.polls, 2);
});

test("stops while hidden and refetches once on return", (t) => {
  const env = setup(t);
  env.setHidden(true);
  env.tick(POLL_INTERVAL_MS * 5);
  assert.equal(env.polls, 0);
  env.setHidden(false);
  assert.equal(env.polls, 1);
  env.tick(POLL_INTERVAL_MS - 1);
  assert.equal(env.polls, 1);
  env.tick(1);
  assert.equal(env.polls, 2);
});

test("started in a hidden tab, waits until visible", (t) => {
  const env = setup(t, { hidden: true });
  env.tick(POLL_INTERVAL_MS * 2);
  assert.equal(env.polls, 0);
  env.setHidden(false);
  assert.equal(env.polls, 1);
});

test("stop clears the timer and the visibility listener", (t) => {
  const env = setup(t);
  env.stop();
  env.tick(POLL_INTERVAL_MS * 2);
  assert.equal(env.polls, 0);
  assert.equal(env.listener, null);
});

function announcer() {
  const toasts = [];
  const push = (kind) => (message) => toasts.push([kind, message]);
  return {
    toasts,
    ...createJobAnnouncer({ success: push("success"), error: push("error"), warning: push("warning") }),
  };
}

const job = (id, status, error_message = null) => ({ id, status, error_message });

test("a job shown running toasts once when it finishes", () => {
  const { observe, toasts } = announcer();
  observe([job("a", "running"), job("b", "running"), job("c", "running")]);
  assert.deepEqual(toasts, []);
  const done = [job("a", "completed"), job("b", "failed", "boom"), job("c", "cancelled")];
  observe(done);
  observe(done);
  assert.deepEqual(toasts, [
    ["success", "Job completed: a"],
    ["error", "Job failed: boom"],
    ["warning", "Job cancelled: c"],
  ]);
});

test("pre-existing terminal history on the first snapshot stays quiet", () => {
  const { observe, toasts } = announcer();
  observe([job("old", "completed"), job("failed", "failed"), job("cancelled", "cancelled")]);
  assert.deepEqual(toasts, []);
});

test("terminal jobs first seen after baseline toast once", () => {
  const { observe, toasts } = announcer();
  observe([job("existing", "running")]);
  const finished = [job("done", "completed"), job("bad", "failed", "boom"), job("stopped", "cancelled")];
  observe(finished);
  observe(finished);
  assert.deepEqual(toasts, [
    ["success", "Job completed: done"],
    ["error", "Job failed: boom"],
    ["warning", "Job cancelled: stopped"],
  ]);
});

test("queued jobs that become terminal toast once", () => {
  const { observe, toasts } = announcer();
  observe([job("q1", "queued"), job("q2", "queued")]);
  observe([job("q1", "completed"), job("q2", "cancelled")]);
  assert.equal(toasts.length, 2);
});

test("a socket event and a later poll do not both toast", () => {
  const { announce, observe, toasts } = announcer();
  observe([job("a", "running")]);
  announce("a", "completed");
  observe([job("a", "completed")]);
  assert.equal(toasts.length, 1);
});

test("a poll and a later socket event do not both toast", () => {
  const { announce, observe, toasts } = announcer();
  observe([job("a", "running")]);
  observe([job("a", "completed")]);
  announce("a", "completed");
  assert.equal(toasts.length, 1);
});

test("marking dismissed ids seen suppresses later history toasts", () => {
  const { markSeen, observe, toasts } = announcer();
  observe([]);
  markSeen(["dismissed"]);
  observe([job("dismissed", "completed")]);
  assert.deepEqual(toasts, []);
});

test("a non-final status does not use up the job's toast", () => {
  const { announce, toasts } = announcer();
  announce("a", "running");
  announce("a", "completed");
  assert.equal(toasts.length, 1);
});
