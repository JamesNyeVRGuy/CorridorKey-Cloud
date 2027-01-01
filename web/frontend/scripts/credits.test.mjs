import assert from 'node:assert/strict';
import test from 'node:test';
import { formatCreditsLeft, formatGrantResult } from '../lib/credits.ts';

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
