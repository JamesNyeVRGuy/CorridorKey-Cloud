import assert from 'node:assert/strict';
import test from 'node:test';
import {
	filmstripSlotCount,
	formatFrameCounter,
	formatFrameLabel,
	formatFrameRangeSummary,
	formatNotReadyHint,
	formatScrubberValueText,
	lastFrameIndex,
	nearestFilmstripSlot,
	nextFilmstripQueue,
	sampleFilmstripFrames,
} from '../lib/frames.ts';

test('lastFrameIndex returns 0-based upper bound clamped to 0', () => {
	assert.equal(lastFrameIndex(0), 0);
	assert.equal(lastFrameIndex(-3), 0);
	assert.equal(lastFrameIndex(1), 0);
	assert.equal(lastFrameIndex(100), 99);
});

test('formatFrameLabel uses 0-based frame index without offset', () => {
	assert.equal(formatFrameLabel(0), 'Frame 0');
	assert.equal(formatFrameLabel(12), 'Frame 12');
});

test('formatFrameCounter matches 0-based inclusive bounds', () => {
	assert.deepEqual(formatFrameCounter(0, 100), { current: '0', total: '99' });
	assert.deepEqual(formatFrameCounter(99, 100), { current: '99', total: '99' });
	assert.deepEqual(formatFrameCounter(0, 1), { current: '0', total: '0' });
	assert.deepEqual(formatFrameCounter(0, 0), { current: '0', total: '0' });
});

test('formatFrameRangeSummary formats all or bounded 0-based ranges', () => {
	assert.equal(formatFrameRangeSummary(null, null, 100), 'All frames');
	assert.equal(formatFrameRangeSummary(undefined, undefined, 100), 'All frames');
	assert.equal(formatFrameRangeSummary(10, null, 100), '10–99');
	assert.equal(formatFrameRangeSummary(null, 20, 100), '0–20');
	assert.equal(formatFrameRangeSummary(10, 20, 100), '10–20');
});

test('formatScrubberValueText describes 0-based position and bounds', () => {
	assert.equal(formatScrubberValueText(0, 100), 'Frame 0 of 0–99');
	assert.equal(formatScrubberValueText(5, 12), 'Frame 5 of 0–11');
	assert.equal(formatScrubberValueText(0, 1), 'Frame 0 of 0–0');
});

test('formatNotReadyHint converts completed frame count to 0-based ready range', () => {
	assert.equal(formatNotReadyHint(0, 0), 'Frame 0 — no frames ready yet');
	assert.equal(formatNotReadyHint(0, -1), 'Frame 0 — no frames ready yet');
	assert.equal(formatNotReadyHint(1, 1), 'Frame 1 — frame 0 ready');
	assert.equal(formatNotReadyHint(5, 5), 'Frame 5 — frames 0–4 ready');
	assert.equal(formatNotReadyHint(10, 5), 'Frame 10 — frames 0–4 ready');
});

test('filmstripSlotCount scales with width and caps at 10', () => {
	assert.equal(filmstripSlotCount(0), 0);
	assert.equal(filmstripSlotCount(-100), 0);
	assert.equal(filmstripSlotCount(200), 4);
	assert.equal(filmstripSlotCount(390), 4);
	assert.equal(filmstripSlotCount(640), 8);
	assert.equal(filmstripSlotCount(800), 10);
	assert.equal(filmstripSlotCount(1920), 10);
	assert.equal(filmstripSlotCount(800, 2), 2);
});

test('sampleFilmstripFrames handles empty, single, small, and large clips', () => {
	assert.deepEqual(sampleFilmstripFrames(0, 10), []);
	assert.deepEqual(sampleFilmstripFrames(-5, 10), []);
	assert.deepEqual(sampleFilmstripFrames(10, 0), []);
	assert.deepEqual(sampleFilmstripFrames(1, 10), [0]);
	assert.deepEqual(sampleFilmstripFrames(2, 1), [0]);
	assert.deepEqual(sampleFilmstripFrames(2, 10), [0, 1]);
	assert.deepEqual(sampleFilmstripFrames(5, 10), [0, 1, 2, 3, 4]);
	assert.deepEqual(sampleFilmstripFrames(10, 10), [0, 1, 2, 3, 4, 5, 6, 7, 8, 9]);

	const sampled = sampleFilmstripFrames(1000, 10);
	assert.equal(sampled.length, 10);
	assert.equal(sampled[0], 0);
	assert.equal(sampled[9], 999);
	assert.deepEqual(sampled, [0, 111, 222, 333, 444, 555, 666, 777, 888, 999]);
	assert.equal(new Set(sampled).size, sampled.length);
	for (let i = 1; i < sampled.length; i++) {
		assert.ok(sampled[i] > sampled[i - 1], 'indices must strictly increase');
		assert.ok(sampled[i] >= 0 && sampled[i] < 1000, 'indices must stay in bounds');
	}
});

test('nearestFilmstripSlot selects the closest sampled frame index', () => {
	assert.equal(nearestFilmstripSlot([], 0), -1);
	const frames = [0, 25, 50, 75, 99];
	assert.equal(nearestFilmstripSlot(frames, 0), 0);
	assert.equal(nearestFilmstripSlot(frames, 12), 0);
	assert.equal(nearestFilmstripSlot(frames, 13), 1);
	assert.equal(nearestFilmstripSlot(frames, 52), 2);
	assert.equal(nearestFilmstripSlot(frames, 99), 4);
	assert.equal(nearestFilmstripSlot(frames, 150), 4);
});

test('nextFilmstripQueue enforces concurrency limit and skips loaded/failed frames', () => {
	const candidates = [0, 10, 20, 30, 40];
	assert.deepEqual(nextFilmstripQueue(candidates, new Set(), new Set(), []), [0, 10]);
	assert.deepEqual(nextFilmstripQueue(candidates, new Set([0]), new Set(), [0, 10]), [10, 20]);
	assert.deepEqual(nextFilmstripQueue(candidates, new Set([0]), new Set([10]), [10, 20]), [20, 30]);
	// Growing completedFrames adds new candidates without disturbing already-loaded frames.
	assert.deepEqual(
		nextFilmstripQueue([0, 10, 20, 30], new Set([0, 10]), new Set(), [20]),
		[20, 30],
	);
	// Dropping a frame from candidates releases its active slot.
	assert.deepEqual(
		nextFilmstripQueue([0, 20, 30], new Set([0]), new Set(), [10, 20]),
		[20, 30],
	);
	assert.deepEqual(
		nextFilmstripQueue(candidates, new Set(candidates), new Set(), []),
		[],
	);
});
