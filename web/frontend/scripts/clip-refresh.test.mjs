import assert from 'node:assert/strict';
import test from 'node:test';
import { listNeedsReload } from '../lib/clipRefresh.ts';

const clip = (delete_at, state = 'COMPLETE') => ({
	name: 'shot',
	state,
	preview_rev: 'a',
	retention: { deletes: 'outputs', delete_at },
});

/** The page effect runs after every load; `answer` is what a load leaves on the page. */
function countRequests(seen, listed, shown, answer = (page) => ({ ...page })) {
	let requests = 0;
	for (let run = 0; run < 50; run++) {
		if (!listNeedsReload(seen, { ...listed }, shown)) break;
		requests++;
		shown = answer(shown);
	}
	return requests;
}

test('a page newer than the list asks once, also when the load fails or repeats itself', () => {
	assert.equal(countRequests({ current: '' }, clip(100), clip(500)), 1);
	assert.equal(countRequests({ current: '' }, clip(100), clip(500), (page) => page), 1);
});

test('asks once for each change of the list and not when nothing differs', () => {
	const seen = { current: '' };
	assert.equal(countRequests(seen, clip(100), clip(100)), 0);
	// The page moved on by itself, for example after an alpha hint upload.
	assert.equal(countRequests(seen, clip(100), clip(500)), 0);
	assert.equal(countRequests(seen, clip(200), clip(500)), 1);
	assert.equal(countRequests(seen, clip(200), clip(500)), 0);
	assert.equal(countRequests(seen, clip(200, 'READY'), clip(500)), 1);
	assert.equal(listNeedsReload(seen, undefined, clip(500)), false);
});
