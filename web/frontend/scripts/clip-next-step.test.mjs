import assert from 'node:assert/strict';
import test from 'node:test';
import { advancedSteps, getNextStep, rerunStep } from '../app/clips/[name]/nextStep.ts';

const clip = (state, extra = {}) => ({ state, has_outputs: false, error_message: null, ...extra });
const job = (extra = {}) => ({
	status: 'running',
	job_type: 'inference',
	current_frame: 5,
	total_frames: 10,
	queue_position: null,
	...extra,
});

test('running job -> Processing, no estimate', () => {
	const s = getNextStep(clip('READY'), job());
	assert.equal(s.kind, 'active');
	assert.equal(s.title, 'Processing');
	assert.match(s.description, /Inference/);
	assert.match(s.description, /5\/10/);
	assert.deepEqual(s.estimateTypes, []);
});

test('running job in first_pass shows window counts and hides fps', () => {
	const s = getNextStep(
		clip('READY'),
		job({ phase: 'first_pass', phase_current: 19, phase_total: 34, current_frame: 0, total_frames: 140, fps: 0 })
	);
	assert.equal(s.kind, 'active');
	assert.equal(s.title, 'Processing');
	assert.equal(s.description, 'First pass · window 19 of 34');
	assert.doesNotMatch(s.description, /fps/i);
});

test('running job in first_pass without window total shows First pass', () => {
	const s = getNextStep(
		clip('READY'),
		job({ phase: 'first_pass', phase_current: 0, phase_total: 0, current_frame: 0, total_frames: 140, fps: 0 })
	);
	assert.equal(s.description, 'First pass');
	assert.doesNotMatch(s.description, /fps/i);
});

test('running job in keying shows frame counts and fps', () => {
	const s = getNextStep(
		clip('READY'),
		job({ phase: 'keying', phase_current: 42, phase_total: 140, current_frame: 42, total_frames: 140, fps: 3.1 })
	);
	assert.equal(s.description, 'Keying · 42 of 140 frames · 3.1 fps');
});

test('running job in keying without fps omits fps', () => {
	const s = getNextStep(
		clip('READY'),
		job({ phase: 'keying', phase_current: 42, phase_total: 140, current_frame: 42, total_frames: 140, fps: 0 })
	);
	assert.equal(s.description, 'Keying · 42 of 140 frames');
});

test('running job in uploading at 0 bytes shows preparing and hides fps', () => {
	const s = getNextStep(
		clip('READY'),
		job({
			phase: 'uploading',
			phase_current: 0,
			phase_total: 1024 * 1024 * 1000,
			current_frame: 140,
			total_frames: 140,
			fps: 3.1,
		})
	);
	assert.equal(s.kind, 'active');
	assert.equal(s.title, 'Processing');
	assert.equal(s.description, 'Uploading · preparing…');
	assert.doesNotMatch(s.description, /fps/i);
});

test('running job in uploading mid-transfer shows pct and bytes and hides fps', () => {
	const s = getNextStep(
		clip('READY'),
		job({
			phase: 'uploading',
			phase_current: 550 * 1024 * 1024,
			phase_total: 1000 * 1024 * 1024,
			current_frame: 140,
			total_frames: 140,
			fps: 3.1,
		})
	);
	assert.equal(s.kind, 'active');
	assert.equal(s.description, 'Uploading · 55% (550 MB of 1000 MB)');
	assert.doesNotMatch(s.description, /fps/i);
});

test('running job in uploading without total shows Uploading', () => {
	const s = getNextStep(
		clip('READY'),
		job({ phase: 'uploading', phase_current: 0, phase_total: 0, current_frame: 140, total_frames: 140, fps: 3.1 })
	);
	assert.equal(s.description, 'Uploading');
	assert.doesNotMatch(s.description, /fps/i);
});

test('queued job -> Queued #N', () => {
	const s = getNextStep(clip('READY'), job({ status: 'queued', queue_position: 3 }));
	assert.equal(s.kind, 'active');
	assert.equal(s.title, 'Queued #3');
});

test('active job wins over ERROR', () => {
	assert.equal(getNextStep(clip('ERROR'), job()).kind, 'active');
});

test('ERROR shows message and no primary/estimate', () => {
	const s = getNextStep(clip('ERROR', { error_message: 'CUDA out of memory', has_outputs: true }), null);
	assert.equal(s.kind, 'error');
	assert.equal(s.title, 'Processing failed');
	assert.match(s.description, /CUDA out of memory/);
	assert.match(s.description, /Delete the clip and upload it again\./);
	assert.deepEqual(s.estimateTypes, []);
	assert.doesNotMatch(s.description, /complete/i);
});

test('ERROR with empty message uses fallback', () => {
	for (const msg of [null, '', '   ']) {
		const s = getNextStep(clip('ERROR', { error_message: msg }), null);
		assert.match(s.description, /Processing failed\. No error details/);
	}
});

test('has_outputs -> Outputs ready / download', () => {
	const s = getNextStep(clip('COMPLETE', { has_outputs: true }), null);
	assert.equal(s.kind, 'download');
	assert.equal(s.title, 'Outputs ready');
	// Re-run sits next to Download, so its price shows.
	assert.deepEqual(s.estimateTypes, ['inference']);
});

test('EXTRACTING -> inference pipeline', () => {
	const s = getNextStep(clip('EXTRACTING'), null);
	assert.equal(s.kind, 'pipeline');
	assert.equal(s.description, 'Extract frames and key the footage with CorridorKey 2.0.');
	assert.deepEqual(s.estimateTypes, ['inference']);
});

test('RAW -> pipeline with inference', () => {
	const s = getNextStep(clip('RAW'), null);
	assert.equal(s.kind, 'pipeline');
	assert.equal(s.description, 'Key the footage with CorridorKey 2.0.');
	assert.deepEqual(s.estimateTypes, ['inference']);
});

test('READY -> pipeline with inference only', () => {
	const s = getNextStep(clip('READY'), null);
	assert.equal(s.kind, 'pipeline');
	assert.equal(s.description, 'Key the footage with CorridorKey 2.0.');
	assert.deepEqual(s.estimateTypes, ['inference']);
});

test('MASKED -> inference', () => {
	const s = getNextStep(clip('MASKED'), null);
	assert.equal(s.kind, 'inference');
	assert.equal(s.description, 'Key the footage with CorridorKey 2.0.');
	assert.deepEqual(s.estimateTypes, ['inference']);
});

test('COMPLETE without outputs -> Run inference', () => {
	const s = getNextStep(clip('COMPLETE'), null);
	assert.equal(s.kind, 'inference');
	assert.equal(s.description, 'Re-key the footage.');
	assert.deepEqual(s.estimateTypes, ['inference']);
});

const flags = (state, has_outputs = false) => ({
	canExtract: state === 'EXTRACTING',
	canRunInference: state === 'READY' || state === 'COMPLETE',
	canRunPipeline: ['EXTRACTING', 'RAW', 'READY'].includes(state),
	hasOutputs: has_outputs,
});

test('advancedSteps READY keeps inference (pipeline is primary)', () => {
	assert.deepEqual(advancedSteps(flags('READY'), 'pipeline'), ['inference']);
});

test('advancedSteps COMPLETE with outputs', () => {
	assert.deepEqual(advancedSteps(flags('COMPLETE', true), 'download'), ['inference']);
});

test('advancedSteps READY with outputs includes Re-run pipeline', () => {
	assert.deepEqual(advancedSteps(flags('READY', true), 'download'), ['inference', 'pipeline']);
});

test('advancedSteps MASKED includes inference', () => {
	assert.deepEqual(advancedSteps(flags('MASKED'), 'inference'), []);
});

test('advancedSteps COMPLETE without outputs drops inference', () => {
	assert.deepEqual(advancedSteps(flags('COMPLETE'), 'inference'), []);
});

test('advancedSteps EXTRACTING keeps extract', () => {
	assert.deepEqual(advancedSteps(flags('EXTRACTING'), 'pipeline'), ['extract']);
});

test('an errored clip without readable frames is not called a processing failure', () => {
	const s = getNextStep(clip('ERROR', { frame_count: 0, error_message: ".dpx frames can't be keyed." }), null);
	assert.equal(s.title, 'Cannot key this clip');
	assert.match(s.description, /\.dpx frames/);
});

test('Re-run keys a finished clip again, and is only offered next to Download', () => {
	const rerun = (state, kind) => rerunStep(advancedSteps(flags(state, true), kind), kind);
	assert.equal(rerun('COMPLETE', 'download'), 'inference');
	assert.equal(rerun('READY', 'download'), 'inference');
	assert.equal(rerun('RAW', 'download'), 'pipeline');
	assert.equal(rerun('EXTRACTING', 'download'), 'pipeline');
	assert.equal(rerun('MASKED', 'download'), null);
	assert.equal(rerun('COMPLETE', 'active'), null);
});
