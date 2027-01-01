import assert from 'node:assert/strict';
import test from 'node:test';
import { alertText, canOpenAlertPopup, formatTime, nodeStatusText, tokenPath } from '../lib/myNodes.ts';

const UTC = { locale: 'en-US', timeZone: 'UTC' };
const AT = Date.parse('2027-01-07T15:30:00Z') / 1000;
const alert = { ip: '203.0.113.9', previous_ip: '198.51.100.4', at: AT, both_active: false };

test('node status text, including a token no node has registered with', () => {
	assert.equal(nodeStatusText('online'), 'Online');
	assert.equal(nodeStatusText('busy'), 'Busy');
	assert.equal(nodeStatusText('offline'), 'Offline');
	assert.equal(nodeStatusText(null), 'Never connected');
});

test('zero last used means never', () => {
	assert.equal(formatTime(0, UTC), 'Never');
	assert.match(formatTime(AT, UTC), /^Jan 7.*3:30/);
});

test('new address alert names the address and time', () => {
	const text = alertText(alert, UTC);
	assert.match(text, /^Used from a new address: 203\.0\.113\.9, Jan 7.*3:30/);
	assert.doesNotMatch(text, /copied/);
});

test('alert with both addresses active says the token was probably copied', () => {
	const text = alertText({ ...alert, both_active: true }, UTC);
	assert.match(text, /two addresses at once \(198\.51\.100\.4 and 203\.0\.113\.9\)/);
	assert.match(text, /probably copied/);
});

test('popup opens only with alerts, no Later, no other dialog, and not on sign-in pages', () => {
	const ok = { alertCount: 1, pathname: '/clips', later: false, otherDialogOpen: false };
	assert.equal(canOpenAlertPopup(ok), true);
	assert.equal(canOpenAlertPopup({ ...ok, alertCount: 0 }), false);
	assert.equal(canOpenAlertPopup({ ...ok, later: true }), false);
	assert.equal(canOpenAlertPopup({ ...ok, otherDialogOpen: true }), false);
	for (const pathname of ['/login', '/signup', '/pending', '/auth/confirm']) {
		assert.equal(canOpenAlertPopup({ ...ok, pathname }), false, pathname);
	}
});

test('token URLs drop the dots some responses add to the preview', () => {
	assert.equal(tokenPath('abcd1234...'), '/api/farm/tokens/abcd1234');
	assert.equal(tokenPath('abcd1234'), '/api/farm/tokens/abcd1234');
});
