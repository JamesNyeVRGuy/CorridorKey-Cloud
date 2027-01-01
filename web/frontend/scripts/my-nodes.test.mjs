import assert from 'node:assert/strict';
import { existsSync, readFileSync } from 'node:fs';
import { registerHooks } from 'node:module';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import ts from 'typescript';
import { REROLL_WARNING, alertText, canOpenAlertPopup, confirmAlertLabel, formatTime, nodeStatusText, tokenPath } from '../lib/myNodes.ts';

const root = new URL('../', import.meta.url);

// As in auth-fetch.test.mjs: api.ts needs compiling and its imports resolving.
registerHooks({
	resolve(specifier, context, nextResolve) {
		let url;
		if (specifier.startsWith('@/')) url = new URL(`${specifier.slice(2)}.ts`, root);
		else if (specifier.startsWith('.') && context.parentURL?.endsWith('.ts')) url = new URL(`${specifier}.ts`, context.parentURL);
		if (url && existsSync(url)) return { url: url.href, shortCircuit: true };
		return nextResolve(specifier, context);
	},
	load(url, context, nextLoad) {
		if (!url.endsWith('.ts')) return nextLoad(url, context);
		const { outputText } = ts.transpileModule(readFileSync(fileURLToPath(url), 'utf8'), {
			compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022, verbatimModuleSyntax: false },
		});
		return { format: 'module', source: outputText, shortCircuit: true };
	},
});

const { api } = await import('../lib/api.ts');

const UTC = { locale: 'en-US', timeZone: 'UTC' };
const AT = Date.parse('2027-01-07T15:30:00Z') / 1000;
const alert = { ip: '203.0.113.9', previous_ip: '198.51.100.4', at: AT, both_active: false, addresses: [{ ip: '203.0.113.9', at: AT }], more: 0 };
const several = { ...alert, addresses: [{ ip: '203.0.113.9', at: AT }, { ip: '192.0.2.5', at: AT - 3600 }] };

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

test('several new addresses are each listed with their time, and confirming needs all to be yours', () => {
	const lines = alertText(several, UTC).split('\n');
	assert.equal(lines[0], 'Used from new addresses:');
	assert.match(lines[1], /^203\.0\.113\.9, Jan 7.*3:30/);
	assert.match(lines[2], /^192\.0\.2\.5, Jan 7.*2:30/);
	assert.deepEqual(lines.slice(3), ['Confirm only if all of these are yours.']);
});

test('addresses beyond the listed ones are counted, and a copied token is still said', () => {
	const text = alertText({ ...several, more: 3, both_active: true }, UTC);
	assert.match(text, /\nand 3 more\n/);
	assert.match(text, /probably copied/);
});

test('the confirm button says how many addresses it covers', () => {
	assert.equal(confirmAlertLabel(alert), 'This was me');
	assert.equal(confirmAlertLabel(several), 'These were all me');
	assert.equal(confirmAlertLabel({ ...alert, more: 1 }), 'These were all me');
});

test('re-roll warns about a running job', () => {
	assert.match(REROLL_WARNING, /If the node is working on a job, wait until it is done: the job would start again elsewhere\./);
});

test('dismiss sends the alert time exactly as received', async (t) => {
	let sent;
	globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
	t.mock.method(globalThis, 'fetch', async (url, init) => {
		sent = { url, body: init.body };
		return new Response('{"status":"dismissed"}');
	});
	const at = JSON.parse('1798825084.1234567');
	await api.myNodes.dismissAlert('abcd1234', at);
	assert.deepEqual(sent, { url: '/api/farm/tokens/abcd1234/alert/dismiss', body: JSON.stringify({ at }) });
});
