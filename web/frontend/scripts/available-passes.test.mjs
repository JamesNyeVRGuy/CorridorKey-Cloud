import assert from 'node:assert/strict';
import test from 'node:test';
import {
	clampViewerPasses,
	pickPrimaryDownloadPass,
	pickThumbnailPass,
	primaryDownloadLabel,
	resolveAvailablePasses,
	resolveOutputPasses,
} from '../lib/passes.ts';

test('resolveAvailablePasses returns only input when no outputs or alpha hint', () => {
	assert.deepEqual(
		resolveAvailablePasses({ has_outputs: false, available_outputs: [], alpha_hint: { present: false } }),
		['input']
	);
	assert.deepEqual(resolveAvailablePasses(null), ['input']);
});

test('resolveAvailablePasses includes alpha only when alpha_hint.present is true', () => {
	assert.deepEqual(
		resolveAvailablePasses({ has_outputs: false, available_outputs: [], alpha_hint: { present: true } }),
		['input', 'alpha']
	);
	assert.deepEqual(
		resolveAvailablePasses({ has_outputs: false, available_outputs: [], alpha_hint: { present: false } }),
		['input']
	);
});

test('resolveAvailablePasses filters to generated outputs in canonical order', () => {
	assert.deepEqual(
		resolveAvailablePasses({
			has_outputs: true,
			available_outputs: ['processed', 'comp', 'unknown'],
			alpha_hint: { present: false },
		}),
		['input', 'comp', 'processed']
	);
	assert.deepEqual(
		resolveAvailablePasses({
			has_outputs: true,
			available_outputs: ['processed', 'matte', 'comp', 'fg'],
			alpha_hint: { present: true },
		}),
		['input', 'alpha', 'fg', 'matte', 'comp', 'processed']
	);
});

test('resolveOutputPasses falls back to all four only when available_outputs is omitted', () => {
	assert.deepEqual(resolveOutputPasses({ has_outputs: true }), ['fg', 'matte', 'comp', 'processed']);
	assert.deepEqual(resolveOutputPasses({ has_outputs: false }), []);
	assert.deepEqual(resolveOutputPasses({ has_outputs: true, available_outputs: [] }), []);
});

test('pickPrimaryDownloadPass and primaryDownloadLabel follow priority order', () => {
	assert.equal(pickPrimaryDownloadPass(['fg', 'matte', 'comp', 'processed']), 'processed');
	assert.equal(primaryDownloadLabel('processed'), 'Download EXR');
	assert.equal(pickPrimaryDownloadPass(['fg', 'matte', 'comp']), 'fg');
	assert.equal(primaryDownloadLabel('fg'), 'Download Foreground');
	assert.equal(pickPrimaryDownloadPass(['matte', 'comp']), 'matte');
	assert.equal(primaryDownloadLabel('matte'), 'Download Matte');
	assert.equal(pickPrimaryDownloadPass(['comp']), 'comp');
	assert.equal(primaryDownloadLabel('comp'), 'Download Comp');
	assert.equal(pickPrimaryDownloadPass([]), null);
});

test('pickThumbnailPass avoids missing comp and falls back safely', () => {
	assert.equal(pickThumbnailPass({ has_outputs: true, available_outputs: ['comp', 'processed'], frame_count: 10 }), 'comp');
	assert.equal(pickThumbnailPass({ has_outputs: true, available_outputs: ['processed', 'fg'], frame_count: 10 }), 'processed');
	assert.equal(pickThumbnailPass({ has_outputs: true, available_outputs: ['fg'], frame_count: 10 }), 'fg');
	assert.equal(pickThumbnailPass({ has_outputs: true, available_outputs: ['matte'], frame_count: 10 }), 'input');
	assert.equal(pickThumbnailPass({ has_outputs: true, available_outputs: ['matte'], frame_count: 0 }), 'matte');
	assert.equal(pickThumbnailPass({ has_outputs: false, available_outputs: [], frame_count: 10 }), 'input');
	assert.equal(pickThumbnailPass({ has_outputs: false, available_outputs: [], frame_count: 0 }), null);
	// Older API payload without available_outputs
	assert.equal(pickThumbnailPass({ has_outputs: true, frame_count: 10 }), 'comp');
});

test('clampViewerPasses keeps valid selections and exits compare when only one pass remains', () => {
	assert.deepEqual(clampViewerPasses(['input'], 'fg', 'comp', 'compare'), {
		selectedPass: 'input',
		comparePass: 'input',
		mode: 'frame',
	});
	assert.deepEqual(clampViewerPasses(['input', 'comp', 'processed'], 'fg', 'processed', 'compare'), {
		selectedPass: 'input',
		comparePass: 'processed',
		mode: 'compare',
	});
	assert.deepEqual(clampViewerPasses(['input', 'comp', 'processed'], 'processed', 'fg', 'compare'), {
		selectedPass: 'processed',
		comparePass: 'input',
		mode: 'compare',
	});
	assert.deepEqual(clampViewerPasses(['comp', 'processed'], 'comp', 'comp', 'compare'), {
		selectedPass: 'comp',
		comparePass: 'processed',
		mode: 'compare',
	});
});
