import assert from 'node:assert/strict';
import test from 'node:test';
import { formatDeletedStorageHint, formatPurgeNotice } from '../lib/orgs.ts';

test('formats purge notice from unix seconds', () => {
	const jan7 = Date.UTC(2027, 0, 7, 12, 0, 0) / 1000;
	assert.equal(formatPurgeNotice(jan7, 'UTC'), 'Clips are deleted on Jan 7');
	assert.equal(formatPurgeNotice(0, 'UTC'), 'Clips are deleted after 7 days');
	assert.equal(formatPurgeNotice(Number.NaN, 'UTC'), 'Clips are deleted after 7 days');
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
