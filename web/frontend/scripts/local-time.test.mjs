import assert from 'node:assert/strict';
import test from 'node:test';
import { localInputToUtc, utcToLocalInput } from '../lib/localTime.ts';

process.env.TZ = 'America/New_York';

test('a local time is sent as UTC, in winter and summer', () => {
	assert.equal(localInputToUtc('2027-01-10T18:00'), '2027-01-10T23:00:00.000Z');
	assert.equal(localInputToUtc('2027-07-10T18:00'), '2027-07-10T22:00:00.000Z');
	assert.equal(localInputToUtc(''), null);
});

test('a stored time is shown in local time', () => {
	assert.equal(utcToLocalInput('2027-01-10T23:00:00.000Z'), '2027-01-10T18:00');
	assert.equal(utcToLocalInput('2027-01-10T23:00:00+00:00'), '2027-01-10T18:00');
	assert.equal(utcToLocalInput('2027-01-10T23:00'), '2027-01-10T18:00'); // saved before this change
	assert.equal(utcToLocalInput(null), '');
	assert.equal(utcToLocalInput('soon'), '');
});
