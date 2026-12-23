import assert from 'node:assert/strict';
import test from 'node:test';
import {
	formatFrameCounter,
	formatFrameLabel,
	formatFrameRangeSummary,
	formatNotReadyHint,
	formatScrubberValueText,
	lastFrameIndex,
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
