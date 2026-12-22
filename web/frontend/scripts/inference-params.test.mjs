import assert from 'node:assert/strict';
import test from 'node:test';
import { alphaHintProblem, paramsForClip, paramsProblem, withV2Defaults } from '../lib/inferenceDefaults.ts';

const noHint = { present: false, kind: null, frames: 0, width: 0, height: 0, filename: null, uploaded_at: null };
const clip = (extra = {}) => ({ frame_count: 100, alpha_hint: noHint, linear_capable: false, ...extra });
const params = (extra = {}) => withV2Defaults(extra);
const hintOn = (extra = {}) => ({ alpha_hint: { ...params().alpha_hint, enabled: true, ...extra } });

test('all frames with no hint is submittable', () => {
	assert.equal(paramsProblem(params(), clip()), null);
});

test('frame range start after end is rejected', () => {
	assert.match(paramsProblem(params({ frame_start: 50, frame_end: 10 }), clip()), /start/);
});

test('frame range past the last frame is rejected', () => {
	assert.match(paramsProblem(params({ frame_start: 0, frame_end: 100 }), clip()), /frame 99/);
});

test('frame range before frames exist is rejected', () => {
	assert.match(paramsProblem(params({ frame_start: 0, frame_end: 0 }), clip({ frame_count: 0 })), /extract/);
});

test('sequence hint must match the clip or the selected range', () => {
	const seq = (frames) => clip({ alpha_hint: { ...noHint, present: true, kind: 'sequence', frames } });
	assert.match(paramsProblem(params(hintOn()), seq(30)), /30 frames/);
	assert.equal(paramsProblem(params(hintOn()), seq(100)), null);
	assert.equal(paramsProblem(params({ ...hintOn(), frame_start: 10, frame_end: 39 }), seq(30)), null);
	// A disabled hint is never checked.
	assert.equal(paramsProblem(params(), seq(30)), null);
});

test('single-image hint always references the first processed frame', () => {
	const image = clip({ alpha_hint: { ...noHint, present: true, kind: 'image', frames: 1 } });
	assert.equal(paramsForClip(params({ ...hintOn({ reference_frame: 15 }) }), image).alpha_hint.reference_frame, 0);
	const ranged = paramsForClip(params({ ...hintOn({ reference_frame: 15 }), frame_start: 20, frame_end: 40 }), image);
	assert.equal(ranged.alpha_hint.reference_frame, 20);
	assert.equal(ranged.alpha_hint.enabled, true);
});

test('hint is dropped when none is attached', () => {
	assert.equal(paramsForClip(params(hintOn()), clip()).alpha_hint.enabled, false);
});

test('linear is only sent for linear-capable clips', () => {
	assert.equal(paramsForClip(params({ input_is_linear: true }), clip()).input_is_linear, false);
	assert.equal(paramsForClip(params({ input_is_linear: true }), clip({ linear_capable: true })).input_is_linear, true);
});

test('negative frame range start is rejected', () => {
	assert.match(paramsProblem(params({ frame_start: -1, frame_end: 10 }), clip()), /frame 0/);
});

test('alpha hint check ignores frame range problems', () => {
	const seq = clip({ alpha_hint: { ...noHint, present: true, kind: 'sequence', frames: 100 } });
	assert.equal(alphaHintProblem(params({ ...hintOn(), frame_start: 50, frame_end: 10 }), seq), null);
});
