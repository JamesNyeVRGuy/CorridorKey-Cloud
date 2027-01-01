import assert from 'node:assert/strict';
import test from 'node:test';
import { formatDeletedStorageHint, formatGracePeriod, formatPurgeNotice } from '../lib/orgs.ts';

test('formats org delete grace period with singular, plural, zero, and missing fallback', () => {
	assert.equal(formatGracePeriod(7), 'after 7 days');
	assert.equal(formatGracePeriod(1), 'after 1 day');
	assert.equal(formatGracePeriod(0), 'soon');
	assert.equal(formatGracePeriod(undefined), 'after a few days');
	assert.equal(formatGracePeriod(null), 'after a few days');
	assert.equal(formatGracePeriod(-3), 'after a few days');
	assert.equal(formatGracePeriod(Number.NaN), 'after a few days');
});

test('formats purge notice from unix seconds', () => {
	const jan7 = Date.UTC(2027, 0, 7, 12, 0, 0) / 1000;
	assert.equal(formatPurgeNotice(jan7, 'UTC'), 'Clips are deleted on Jan 7');
	assert.equal(formatPurgeNotice(0, 'UTC'), 'Clips are deleted after a few days');
	assert.equal(formatPurgeNotice(0, 'UTC', 7), 'Clips are deleted after 7 days');
	assert.equal(formatPurgeNotice(0, 'UTC', 1), 'Clips are deleted after 1 day');
	assert.equal(formatPurgeNotice(Number.NaN, 'UTC'), 'Clips are deleted after a few days');
});

test('formats deleted team storage hint only when positive', () => {
	assert.equal(formatDeletedStorageHint(undefined), null);
	assert.equal(formatDeletedStorageHint(null), null);
	assert.equal(formatDeletedStorageHint(0), null);
	assert.equal(formatDeletedStorageHint(-2), null);
	assert.equal(formatDeletedStorageHint(12), 'Includes 12 GB from deleted organizations');
	assert.equal(formatDeletedStorageHint(12.0), 'Includes 12 GB from deleted organizations');
	assert.equal(formatDeletedStorageHint(4.5), 'Includes 4.5 GB from deleted organizations');
	assert.equal(formatDeletedStorageHint(0.04), 'Includes <0.1 GB from deleted organizations');
});
