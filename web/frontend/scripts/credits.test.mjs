import assert from 'node:assert/strict';
import test from 'node:test';
import {
	countSelectedFrames,
	formatCreditsLeft,
	formatGrantResult,
	scaleEstimateMinutes,
} from '../lib/credits.ts';

test('returns null when there is no limit', () => {
	assert.equal(formatCreditsLeft(null), null);
});

test('formats zero and negative balances as 0 min left', () => {
	assert.equal(formatCreditsLeft(0), '0 min left');
	assert.equal(formatCreditsLeft(-1), '0 min left');
	assert.equal(formatCreditsLeft(-3600), '0 min left');
});

test('formats balances below one hour in whole minutes without rounding up to 60', () => {
	assert.equal(formatCreditsLeft(45 * 60), '45 min left');
	assert.equal(formatCreditsLeft(59 * 60), '59 min left');
	assert.equal(formatCreditsLeft(3599), '59 min left');
});

test('formats balances of one hour or more with one decimal', () => {
	assert.equal(formatCreditsLeft(3600), '1.0h left');
	assert.equal(formatCreditsLeft(4 * 3600), '4.0h left');
	assert.equal(formatCreditsLeft(8 * 3600 + 1800), '8.5h left');
});

test('formats positive and negative grant results with remaining credits', () => {
	assert.equal(formatGrantResult(2, 8 * 3600), '+2h granted. 8.0h left.');
	assert.equal(formatGrantResult(-2, 6 * 3600), '2h removed. 6.0h left.');
	assert.equal(formatGrantResult(-1.5, 45 * 60), '1.5h removed. 45 min left.');
	assert.equal(formatGrantResult(2, null), '+2h granted. No limit.');
	assert.equal(formatGrantResult(-2, null), '2h removed. No limit.');
});

test('counts selected frames for full and partial inclusive ranges', () => {
	assert.equal(countSelectedFrames(null, null, 100), 100);
	assert.equal(countSelectedFrames(10, 19, 100), 10);
	assert.equal(countSelectedFrames(10, null, 100), 90);
	assert.equal(countSelectedFrames(null, 9, 100), 10);
	assert.equal(countSelectedFrames(5, 5, 100), 1);
	assert.equal(countSelectedFrames(20, 10, 100), null);
	assert.equal(countSelectedFrames(-1, 10, 100), null);
	assert.equal(countSelectedFrames(0, 100, 100), null);
	assert.equal(countSelectedFrames(null, null, 0), null);
});

test('scales estimate minutes by frame ratio and handles invalid inputs', () => {
	assert.equal(scaleEstimateMinutes(10, 100, 100), 10);
	assert.equal(scaleEstimateMinutes(10, 100, 25), 2.5);
	assert.equal(scaleEstimateMinutes(10, 100, 1), 0.1);
	assert.equal(scaleEstimateMinutes(0, 100, 50), 0);
	assert.equal(scaleEstimateMinutes(10, 0, 50), null);
	assert.equal(scaleEstimateMinutes(10, 100, 0), null);
	assert.equal(scaleEstimateMinutes(-1, 100, 50), null);
	assert.equal(scaleEstimateMinutes(Number.NaN, 100, 50), null);
});

test('prefers exact estimated_gpu_seconds when scaling and falls back to minutes', () => {
	// 123 seconds = 2.05 min (would round to 2.1 min as estimated_gpu_minutes)
	assert.equal(scaleEstimateMinutes(2.1, 100, 100, 123), 123 / 60);
	assert.equal(scaleEstimateMinutes(2.1, 100, 50, 123), 61.5 / 60);
	assert.equal(scaleEstimateMinutes(2.1, 100, 50, undefined), 1.05);
	assert.equal(scaleEstimateMinutes(2.1, 100, 50, null), 1.05);
	assert.equal(scaleEstimateMinutes(2.1, 100, 50, -5), 1.05);
});
