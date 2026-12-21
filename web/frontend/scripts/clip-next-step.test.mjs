import assert from 'node:assert/strict';
import test from 'node:test';
import { advancedSteps, getNextStep } from '../app/clips/[name]/nextStep.ts';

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
	assert.deepEqual(s.estimateTypes, []);
});

test('EXTRACTING -> pipeline with GVM + inference', () => {
	const s = getNextStep(clip('EXTRACTING'), null);
	assert.equal(s.kind, 'pipeline');
	assert.equal(s.description, 'Extract frames, generate alpha hints (GVM) and key the footage.');
	assert.deepEqual(s.estimateTypes, ['gvm_alpha', 'inference']);
});

test('RAW -> pipeline with GVM + inference', () => {
	const s = getNextStep(clip('RAW'), null);
	assert.equal(s.kind, 'pipeline');
	assert.equal(s.description, 'Generate alpha hints (GVM), then key the footage.');
	assert.deepEqual(s.estimateTypes, ['gvm_alpha', 'inference']);
});

test('READY -> pipeline with inference only', () => {
	const s = getNextStep(clip('READY'), null);
	assert.equal(s.kind, 'pipeline');
	assert.equal(s.description, 'Alpha hints are ready. Key the footage.');
	assert.deepEqual(s.estimateTypes, ['inference']);
});

test('MASKED -> VideoMaMa', () => {
	const s = getNextStep(clip('MASKED'), null);
	assert.equal(s.kind, 'videomama');
	assert.equal(s.description, 'Generate alpha hints from your uploaded mask (VideoMaMa).');
	assert.deepEqual(s.estimateTypes, ['videomama_alpha']);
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
	canRunGVM: ['RAW', 'READY', 'COMPLETE'].includes(state),
	canRunVideoMaMa: state === 'MASKED',
	canRunPipeline: ['EXTRACTING', 'RAW', 'READY'].includes(state),
	hasOutputs: has_outputs,
});

test('advancedSteps READY keeps inference and GVM (pipeline is primary)', () => {
	assert.deepEqual(advancedSteps(flags('READY'), 'pipeline'), ['inference', 'gvm']);
});

test('advancedSteps COMPLETE with outputs', () => {
	assert.deepEqual(advancedSteps(flags('COMPLETE', true), 'download'), ['inference', 'gvm']);
});

test('advancedSteps READY with outputs includes Re-run pipeline', () => {
	assert.deepEqual(advancedSteps(flags('READY', true), 'download'), ['inference', 'gvm', 'pipeline']);
});

test('advancedSteps MASKED drops VideoMaMa', () => {
	assert.deepEqual(advancedSteps(flags('MASKED'), 'videomama'), []);
});

test('advancedSteps COMPLETE without outputs drops inference', () => {
	assert.deepEqual(advancedSteps(flags('COMPLETE'), 'inference'), ['gvm']);
});

test('advancedSteps EXTRACTING keeps extract', () => {
	assert.deepEqual(advancedSteps(flags('EXTRACTING'), 'pipeline'), ['extract']);
});
