import assert from 'node:assert/strict';
import test from 'node:test';
import { leftOutMessage } from '../lib/leftOut.ts';

const batch = (queued, ...names) => ({
	queued: Array(queued).fill({}),
	left_out: names.map((clip_name) => ({ clip_name, reason: 'no credits' })),
});

test('no message when every clip was queued', () => {
	assert.equal(leftOutMessage(batch(3)), null);
});

test('names the clips that were left out', () => {
	assert.equal(leftOutMessage(batch(2, 'shot')), 'Queued 2 clips. 1 clip was left out: not enough GPU hours (shot).');
});

test('shortens a long list', () => {
	assert.equal(
		leftOutMessage(batch(1, 'a', 'b', 'c', 'd', 'e')),
		'Queued 1 clip. 5 clips were left out: not enough GPU hours (a, b, c, and 2 more).',
	);
});
