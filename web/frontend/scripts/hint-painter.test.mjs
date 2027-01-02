import assert from 'node:assert/strict';
import test from 'node:test';
import {
	brushDiameter,
	drawStroke,
	greyToAlpha,
	hasPaint,
	isSideways,
	markedFrame,
	rememberMarkedFrame,
	toClipPoint,
	visibleOps,
} from '../lib/hintPainter.ts';

const stroke = (points = [[1, 2]], erase = false) => ({ erase, size: 10, points });

test('a pointer maps to clip pixels whatever size the canvas is shown at', () => {
	const rect = { left: 100, top: 50, width: 192, height: 108 };
	assert.deepEqual(toClipPoint(100, 50, rect, 1920, 1080), [0, 0]);
	assert.deepEqual(toClipPoint(196, 104, rect, 1920, 1080), [960, 540]);
	assert.deepEqual(toClipPoint(292, 158, rect, 1920, 1080), [1920, 1080]);
});

test('brush size follows the longer side and never vanishes', () => {
	assert.equal(brushDiameter(10, 1920, 1080), 192);
	assert.equal(brushDiameter(10, 1080, 1920), 192);
	assert.equal(brushDiameter(1, 8, 8), 1);
});

test('clear hides the loaded hint and earlier strokes, and can be undone', () => {
	const a = stroke();
	const b = stroke([[3, 4]]);
	assert.deepEqual(visibleOps([a]), { showBase: true, strokes: [a] });
	const ops = [a, 'clear', b];
	assert.deepEqual(visibleOps(ops), { showBase: false, strokes: [b] });
	assert.deepEqual(visibleOps(ops.slice(0, 1)), { showBase: true, strokes: [a] });
});

function fakeCtx() {
	const calls = [];
	const ctx = new Proxy({}, {
		get: (target, key) => (key in target ? target[key] : (...args) => calls.push([key, ...args])),
	});
	return { ctx, calls };
}

test('a tap draws a dot, a drag draws a line, and erase cuts the mask out', () => {
	const tap = fakeCtx();
	drawStroke(tap.ctx, stroke());
	assert.equal(tap.ctx.globalCompositeOperation, 'source-over');
	assert.deepEqual(tap.calls.find(([name]) => name === 'arc').slice(1, 4), [1, 2, 5]);

	const drag = fakeCtx();
	drawStroke(drag.ctx, stroke([[1, 2], [5, 6]], true));
	assert.equal(drag.ctx.globalCompositeOperation, 'destination-out');
	assert.equal(drag.ctx.lineWidth, 10);
	assert.deepEqual(drag.calls.find(([name]) => name === 'lineTo'), ['lineTo', 5, 6]);
});

test('a dab whose points are all the same still paints or erases a dot', () => {
	for (const erase of [false, true]) {
		const { ctx, calls } = fakeCtx();
		drawStroke(ctx, stroke([[1, 2], [1, 2], [1, 2]], erase));
		assert.equal(ctx.globalCompositeOperation, erase ? 'destination-out' : 'source-over');
		assert.deepEqual(calls.map(([name]) => name), ['beginPath', 'arc', 'fill']);
	}
});

test('a grey matte becomes alpha, with black fully transparent', () => {
	const data = new Uint8ClampedArray([0, 0, 0, 255, 128, 128, 128, 255, 255, 255, 255, 255]);
	greyToAlpha(data);
	assert.deepEqual([data[3], data[7], data[11]], [0, 128, 255]);
});

test('an empty or barely touched mask does not count as painted', () => {
	assert.equal(hasPaint(new Uint8ClampedArray([255, 0, 0, 0, 255, 0, 0, 40])), false);
	assert.equal(hasPaint(new Uint8ClampedArray([255, 0, 0, 0, 255, 0, 0, 255])), true);
});

test('only a quarter turn counts as sideways', () => {
	assert.equal(isSideways(720, 1280, 1920, 1080), true);
	assert.equal(isSideways(1280, 720, 1920, 1080), false);
	assert.equal(isSideways(720, 1280, 1080, 1920), false);
	assert.equal(isSideways(512, 512, 2048, 2048), false);
});

test('the painted frame is only recalled for the hint it was saved with', () => {
	const values = new Map();
	const store = { getItem: (k) => values.get(k) ?? null, setItem: (k, v) => values.set(k, v) };
	rememberMarkedFrame(store, 'shot', 123.5, 20);
	assert.equal(markedFrame(store, 'shot', 123.5), 20);
	assert.equal(markedFrame(store, 'shot', 999), null);
	assert.equal(markedFrame(store, 'other', 123.5), null);
	const blocked = { getItem: () => { throw new Error('blocked'); }, setItem: () => { throw new Error('blocked'); } };
	rememberMarkedFrame(blocked, 'shot', 1, 1);
	assert.equal(markedFrame(blocked, 'shot', 1), null);
});
