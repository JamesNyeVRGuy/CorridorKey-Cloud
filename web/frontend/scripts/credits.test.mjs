import assert from 'node:assert/strict';
import test from 'node:test';
import { formatCreditsLeft } from '../lib/credits.ts';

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
