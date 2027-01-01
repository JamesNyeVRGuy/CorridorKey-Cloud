import assert from 'node:assert/strict';
import test from 'node:test';
import { axisTicks, labelIndexes } from '../lib/chartScale.ts';

test('axis starts at zero, uses round steps and covers the peak', () => {
	assert.deepEqual(axisTicks(0), [0, 1]);
	assert.deepEqual(axisTicks(3), [0, 1, 2, 3]);
	assert.deepEqual(axisTicks(20.3), [0, 10, 20, 30]);
	assert.deepEqual(axisTicks(2, true), [0, 1, 2]);
	assert.deepEqual(axisTicks(10, true), [0, 5, 10]);
	assert.deepEqual(axisTicks(0.3), [0, 0.1, 0.2, 0.3]);
	for (const max of [0.01, 0.7, 7, 99, 1234, 98765]) {
		const ticks = axisTicks(max);
		assert.ok(ticks.at(-1) >= max && ticks.length <= 6, `${max}: ${ticks}`);
	}
});

test('labels always include the newest column and stay within the limit', () => {
	assert.deepEqual([...labelIndexes(12, 12)].length, 12);
	for (const [count, max] of [[30, 10], [30, 4], [12, 4], [1, 4]]) {
		const shown = labelIndexes(count, max);
		assert.ok(shown.has(count - 1) && shown.size <= max);
	}
});
