import assert from 'node:assert/strict';
import test from 'node:test';
import { startStallTimer } from '../lib/stallTimer.ts';

test('a slow transfer that keeps moving never stalls', (t) => {
	t.mock.timers.enable({ apis: ['setTimeout'] });
	let stalls = 0;
	const timer = startStallTimer(1000, () => (stalls += 1));
	for (let i = 0; i < 100; i++) {
		t.mock.timers.tick(900);
		timer.touch();
	}
	assert.equal(stalls, 0);
	t.mock.timers.tick(1000);
	assert.equal(stalls, 1);
});

test('a transfer that never starts stalls once', (t) => {
	t.mock.timers.enable({ apis: ['setTimeout'] });
	let stalls = 0;
	startStallTimer(1000, () => (stalls += 1));
	t.mock.timers.tick(5000);
	assert.equal(stalls, 1);
});

test('stop ends the timer, also if progress is reported afterwards', (t) => {
	t.mock.timers.enable({ apis: ['setTimeout'] });
	let stalls = 0;
	const timer = startStallTimer(1000, () => (stalls += 1));
	timer.stop();
	timer.touch();
	t.mock.timers.tick(5000);
	assert.equal(stalls, 0);
});
