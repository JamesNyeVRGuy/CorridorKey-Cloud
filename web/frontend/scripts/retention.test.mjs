import assert from 'node:assert/strict';
import test from 'node:test';
import { getRetentionText } from '../lib/retention.ts';

const utc = (iso) => Date.parse(iso) / 1000;
const NOW = utc('2026-01-10T12:00:00Z');
const OPTS = { now: NOW, locale: 'en-US', timeZone: 'UTC' };

test('returns nulls when retention and policy are missing or null', () => {
	assert.deepEqual(getRetentionText({ ...OPTS }), {
		notice: null,
		badge: null,
		policyHint: null,
	});
	assert.deepEqual(getRetentionText({ retention: null, policy: null, hasOutputs: true, ...OPTS }), {
		notice: null,
		badge: null,
		policyHint: null,
	});
	assert.deepEqual(
		getRetentionText({ retention: { deletes: 'outputs', delete_at: Number.NaN }, ...OPTS }),
		{ notice: null, badge: null, policyHint: null },
	);
});

test('formats outputs retention more than 3 days out with and without outputs', () => {
	const deleteAt = utc('2026-01-30T12:00:00Z');
	const withOutputs = getRetentionText({
		retention: { deletes: 'outputs', delete_at: deleteAt },
		hasOutputs: true,
		...OPTS,
	});
	assert.deepEqual(withOutputs.notice, {
		text: 'Keyed results are deleted on Jan 30. Your source clip stays.',
		urgent: false,
	});
	assert.equal(withOutputs.badge, null);

	const withoutOutputs = getRetentionText({
		retention: { deletes: 'outputs', delete_at: deleteAt },
		hasOutputs: false,
		...OPTS,
	});
	assert.equal(withoutOutputs.notice, null);
	assert.equal(withoutOutputs.badge, null);
});

test('formats whole-clip retention more than 3 days out and adds year across years', () => {
	const sameYear = getRetentionText({
		retention: { deletes: 'clip', delete_at: utc('2026-01-30T12:00:00Z') },
		hasOutputs: false,
		...OPTS,
	});
	assert.deepEqual(sameYear.notice, {
		text: 'This clip and its results are deleted on Jan 30.',
		urgent: false,
	});
	assert.equal(sameYear.badge, null);

	const nextYear = getRetentionText({
		retention: { deletes: 'clip', delete_at: utc('2027-01-30T12:00:00Z') },
		hasOutputs: true,
		...OPTS,
	});
	assert.deepEqual(nextYear.notice, {
		text: 'This clip and its results are deleted on Jan 30, 2027.',
		urgent: false,
	});
	assert.equal(nextYear.badge, null);
});

test('formats urgent notices (3, 2, 1, 0 days and past) and controls badge visibility', () => {
	const in3Days = getRetentionText({
		retention: { deletes: 'outputs', delete_at: utc('2026-01-13T12:00:00Z') },
		hasOutputs: true,
		...OPTS,
	});
	assert.deepEqual(in3Days.notice, {
		text: 'Keyed results are deleted in 3 days. Download them before then. Your source clip stays.',
		urgent: true,
	});
	assert.equal(in3Days.badge, 'Deletes in 3 days');

	const in2DaysNoOutputs = getRetentionText({
		retention: { deletes: 'outputs', delete_at: utc('2026-01-12T12:00:00Z') },
		hasOutputs: false,
		...OPTS,
	});
	assert.equal(in2DaysNoOutputs.notice, null);
	assert.equal(in2DaysNoOutputs.badge, null);

	const tomorrowWholeClip = getRetentionText({
		retention: { deletes: 'clip', delete_at: utc('2026-01-11T08:00:00Z') },
		hasOutputs: false,
		...OPTS,
	});
	assert.deepEqual(tomorrowWholeClip.notice, {
		text: 'This clip and its results are deleted tomorrow.',
		urgent: true,
	});
	assert.equal(tomorrowWholeClip.badge, 'Deletes tomorrow');

	const todayWithOutputs = getRetentionText({
		retention: { deletes: 'clip', delete_at: utc('2026-01-10T22:00:00Z') },
		hasOutputs: true,
		...OPTS,
	});
	assert.deepEqual(todayWithOutputs.notice, {
		text: 'This clip and its results are deleted today. Download the results before then.',
		urgent: true,
	});
	assert.equal(todayWithOutputs.badge, 'Deletes today');

	const pastWithOutputs = getRetentionText({
		retention: { deletes: 'outputs', delete_at: utc('2026-01-09T12:00:00Z') },
		hasOutputs: true,
		...OPTS,
	});
	assert.deepEqual(pastWithOutputs.notice, {
		text: 'Keyed results are deleted soon. Download them now. Your source clip stays.',
		urgent: true,
	});
	assert.equal(pastWithOutputs.badge, 'Deletes soon');

	const pastWholeClipWithOutputs = getRetentionText({
		retention: { deletes: 'clip', delete_at: utc('2026-01-09T12:00:00Z') },
		hasOutputs: true,
		...OPTS,
	});
	assert.deepEqual(pastWholeClipWithOutputs.notice, {
		text: 'This clip and its results are deleted soon. Download the results now.',
		urgent: true,
	});
	assert.equal(pastWholeClipWithOutputs.badge, 'Deletes soon');

	const exactNowClip = getRetentionText({
		retention: { deletes: 'clip', delete_at: NOW },
		hasOutputs: false,
		...OPTS,
	});
	assert.deepEqual(exactNowClip.notice, {
		text: 'This clip and its results are deleted soon.',
		urgent: true,
	});
	assert.equal(exactNowClip.badge, 'Deletes soon');
});

test('formats upload policy hints for plural, singular, zero days, and invalid inputs', () => {
	assert.equal(
		getRetentionText({ policy: { deletes: 'outputs', days: 30 }, ...OPTS }).policyHint,
		'Keyed results are deleted 30 days after the last keying. Your source clips stay.',
	);
	assert.equal(
		getRetentionText({ policy: { deletes: 'clip', days: 30 }, ...OPTS }).policyHint,
		'Clips are deleted 30 days after upload or the last keying, whichever is later.',
	);
	assert.equal(
		getRetentionText({ policy: { deletes: 'outputs', days: 1 }, ...OPTS }).policyHint,
		'Keyed results are deleted 1 day after the last keying. Your source clips stay.',
	);
	assert.equal(
		getRetentionText({ policy: { deletes: 'clip', days: 1 }, ...OPTS }).policyHint,
		'Clips are deleted 1 day after upload or the last keying, whichever is later.',
	);
	assert.equal(
		getRetentionText({ policy: { deletes: 'outputs', days: 0 }, ...OPTS }).policyHint,
		'Keyed results are deleted soon after the last keying. Your source clips stay.',
	);
	assert.equal(
		getRetentionText({ policy: { deletes: 'clip', days: 0 }, ...OPTS }).policyHint,
		'Clips are deleted soon after upload or the last keying, whichever is later.',
	);
	assert.equal(getRetentionText({ policy: { deletes: 'clip', days: -1 }, ...OPTS }).policyHint, null);
});

test('shows no dated notice for a clip without results unless the clip itself goes', () => {
	for (const delete_at of ['2026-01-09T12:00:00Z', '2026-01-30T12:00:00Z']) {
		const input = { retention: { deletes: 'outputs', delete_at: utc(delete_at) }, hasOutputs: false, ...OPTS };
		assert.equal(getRetentionText(input).notice, null);
	}
});
