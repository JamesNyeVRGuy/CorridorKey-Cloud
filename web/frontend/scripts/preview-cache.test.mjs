import assert from "node:assert/strict";
import test from "node:test";
import {
  clearableBytes,
  formatRelative,
  formatRunDuration,
  removalSummary,
  runTitle,
  runsInWindow,
  usageSegments,
  validatePolicy,
  warningMessages,
} from "../lib/previewCache.ts";
import { formatBytes } from "../lib/uploadProgress.ts";

const run = (extra = {}) => ({
  job: "preview_cache_sweep",
  mode: "sweep_now",
  started_at: 1000,
  expired: 0,
  cap_evicted: 0,
  orphan: 0,
  cleared: 0,
  retention_deleted: 0,
  ...extra,
});

const sizes = {
  previews_bytes: 600,
  preview_files: 6,
  thumbnails_bytes: 50,
  thumbnail_files: 5,
  videos_bytes: 200,
  video_files: 2,
};

test("formats byte counts", () => {
  assert.equal(formatBytes(0), "0 B");
  assert.equal(formatBytes(1536), "2 KB");
  assert.equal(formatBytes(20 * 1024 ** 3), "20.0 GB");
});

test("explains overflow warnings in plain words", () => {
  const [evictions, near, other] = warningMessages({
    active: true,
    reasons: ["frequent_cap_evictions", "near_cap_after_sweep", "new_reason"],
    cap_eviction_runs: 7,
    window_runs: 24,
  });
  assert.match(evictions, /7 of the last 24 sweeps/);
  assert.match(near, /over 90% of the cap/);
  assert.match(other, /new_reason/);
});

test("summarises what a run removed", () => {
  assert.equal(removalSummary(run()), "Nothing removed");
  assert.equal(
    removalSummary(run({ cap_evicted: 2, expired: 1, orphan: 1, retention_deleted: 3 })),
    "Removed 7: 2 over cap, 1 expired, 1 orphan MP4, 3 by retention",
  );
  assert.equal(runTitle(run({ mode: "clear_all" })), "Clear everything");
  assert.equal(runTitle(run({ job: "clip_retention", mode: null })), "Clip retention");
});

test("keeps only runs inside the window, newest first", () => {
  const runs = [run({ started_at: 50 }), run({ started_at: 900 }), run({ started_at: 950 })];
  assert.deepEqual(
    runsInWindow(runs, 100, 1000).map((r) => r.started_at),
    [950, 900],
  );
});

test("usage segments never exceed the bar", () => {
  assert.deepEqual(usageSegments(sizes, 1000), { previews: 60, videos: 20 });
  assert.deepEqual(usageSegments(sizes, 400), { previews: 75, videos: 25 });
});

test("reports the size a clear would free", () => {
  assert.equal(clearableBytes(sizes, "clear_previews"), 800);
  assert.equal(clearableBytes(sizes, "clear_all"), 850);
  assert.equal(clearableBytes(null, "clear_all"), null);
});

test("validates cap and TTL with the server ranges", () => {
  assert.equal(validatePolicy("1", "0").capError, null);
  assert.equal(validatePolicy("10000", "365").ttlError, null);
  for (const [cap, ttl] of [["0", "-1"], ["10001", "366"], ["", ""], ["x", "y"]]) {
    const result = validatePolicy(cap, ttl);
    assert.equal(result.capGb, null);
    assert.equal(result.ttlDays, null);
  }
});

test("formats durations and relative times", () => {
  assert.equal(formatRunDuration(0.2), "<1s");
  assert.equal(formatRunDuration(125), "2m 5s");
  assert.equal(formatRelative(1000, 1010), "just now");
  assert.equal(formatRelative(1000, 1000 + 7200), "2h ago");
  assert.equal(formatRelative(1720, 1000), "in 12m");
});
