import assert from 'node:assert/strict';
import { existsSync, readdirSync, readFileSync } from 'node:fs';
import { registerHooks } from 'node:module';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import ts from 'typescript';

const root = new URL('../', import.meta.url);

// api.ts uses syntax Node can't strip and extensionless imports, so compile it here.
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

const { api, authFetch } = await import('../lib/api.ts');
const { adminFetch } = await import('../app/admin/adminFetch.ts');
const { loadUserOrgs, useOrgs } = await import('../lib/stores/orgs.ts');
const { refreshCredits, useCredits } = await import('../lib/stores/credits.ts');

let calls;
/** What the browser does with cookies: whether it holds an access cookie the server accepts. */
let cookieOk;
/** Status of a refresh. */
let refreshStatus;
let storage;

const json = (body, status = 200) => new Response(JSON.stringify(body), { status });

/** Server that accepts the session cookie or the `old` access token. */
async function server(url, init = {}) {
	calls.push({ url, init });
	if (url === '/api/auth/refresh') {
		if (refreshStatus !== 200) return json({}, refreshStatus);
		cookieOk = true;
		return json({ expires_in: 3600, expires_at: 1, user: { id: 'u1' } });
	}
	const bearer = init.headers?.Authorization;
	if (bearer ? bearer !== 'Bearer old' : !cookieOk) return json({ detail: 'Token expired' }, 401);
	if (url === '/api/orgs') return json({ orgs: [{ org_id: 'o1', name: 'One', personal: true }] });
	if (url.endsWith('/credits')) return json({ available_seconds: 60 });
	return json({ ok: true });
}

test.beforeEach(() => {
	calls = [];
	cookieOk = false;
	refreshStatus = 200;
	const data = new Map([
		// The server refuses the cookie although the page expects it to last.
		['ck:session_expires', String(Date.now() + 3_600_000)],
		['ck:auth_user', '{"id":"u1"}'],
		['ck:active_org', 'o1'],
	]);
	storage = {
		getItem: (k) => data.get(k) ?? null,
		setItem: (k, v) => data.set(k, String(v)),
		removeItem: (k) => data.delete(k),
	};
	globalThis.localStorage = storage;
	globalThis.window = { localStorage: storage, location: { pathname: '/jobs', href: '/jobs' } };
	globalThis.fetch = server;
});

const callsTo = (url) => calls.filter((c) => c.url === url);

test('authFetch sends cookies and the org header and keeps the caller\'s request', async () => {
	cookieOk = true;
	const { signal } = new AbortController();
	const res = await authFetch('/api/thing', { method: 'PUT', body: 'x', signal, headers: { 'Content-Type': 'text/plain' } });
	assert.equal(res.status, 200);
	const [{ init }] = callsTo('/api/thing');
	assert.deepEqual(init.headers, { 'Content-Type': 'text/plain', 'X-Org-Id': 'o1' });
	assert.equal(init.credentials, 'include');
	assert.equal(init.signal, signal);
	assert.equal(init.body, 'x');
});

test('authFetch renews an expired sign-in and retries with the same signal and body', async () => {
	const { signal } = new AbortController();
	const res = await authFetch('/api/thing', { method: 'POST', body: 'x', signal });
	assert.equal(res.status, 200);
	const sent = callsTo('/api/thing');
	assert.equal(sent.length, 2);
	assert.equal(sent[1].init.signal, signal);
	assert.equal(sent[1].init.body, 'x');
	assert.equal(sent[1].init.credentials, 'include');
});

test('authFetch adds no sign-in header when there is no session', async () => {
	storage.removeItem('ck:session_expires');
	storage.removeItem('ck:auth_user');
	storage.removeItem('ck:active_org');
	cookieOk = true;
	await authFetch('/api/thing');
	assert.equal(calls.length, 1);
	assert.deepEqual(calls[0].init.headers, {});
});

test('admin pages, orgs and credits renew an expired sign-in', async () => {
	assert.deepEqual(await adminFetch('/api/admin/stats'), { ok: true });

	cookieOk = false;
	await loadUserOrgs();
	assert.equal(useOrgs.getState().userOrgs[0]?.org_id, 'o1');

	cookieOk = false;
	await refreshCredits();
	assert.equal(useCredits.getState().availableSeconds, 60);
});

test('requests that expire together share one refresh', async () => {
	const results = await Promise.all(['/api/a', '/api/b', '/api/c'].map((path) => authFetch(path)));
	assert.deepEqual(results.map((res) => res.status), [200, 200, 200]);
	assert.equal(callsTo('/api/auth/refresh').length, 1);
	// A later expiry refreshes again.
	cookieOk = false;
	assert.equal((await authFetch('/api/a')).status, 200);
	assert.equal(callsTo('/api/auth/refresh').length, 2);
});

test('a sign-in that cannot be renewed leads to login and keeps the server message', async () => {
	refreshStatus = 401;
	await assert.rejects(adminFetch('/api/admin/stats'), { message: 'Token expired' });
	assert.equal(storage.getItem('ck:session_expires'), null);
	assert.equal(window.location.href, '/login');
});

test('a login service that is down signs nobody out', async () => {
	refreshStatus = 502;
	assert.equal((await authFetch('/api/thing')).status, 401);
	await assert.rejects(api.clips.list(), /Could not renew your sign-in/);
	assert.equal(window.location.href, '/jobs');
	assert.ok(storage.getItem('ck:session_expires'));
	assert.ok(storage.getItem('ck:auth_user'));
});

test('a session that could not move to cookies yet keeps using its old token', async () => {
	storage.setItem('ck:auth_token', 'old');
	storage.setItem('ck:refresh_token', 'r1');
	refreshStatus = 502;
	const realNow = Date.now;
	const now = realNow();
	// Past the pause after the failure in the test before this one.
	Date.now = () => now + 10_000;
	try {
		assert.equal((await authFetch('/api/thing')).status, 200);
		assert.equal(callsTo('/api/thing')[0].init.headers.Authorization, 'Bearer old');
		refreshStatus = 200;
		Date.now = () => now + 20_000;
		assert.equal((await authFetch('/api/thing')).status, 200);
		assert.equal(callsTo('/api/thing')[1].init.headers.Authorization, undefined);
		assert.equal(storage.getItem('ck:auth_token'), null);
	} finally {
		Date.now = realNow;
	}
});

test('only lib/auth.ts knows the old tokens, and nothing names the cookies', () => {
	const found = (pattern) => ['app', 'components', 'lib'].flatMap((dir) =>
		readdirSync(new URL(`${dir}/`, root), { recursive: true })
			.filter((file) => /\.tsx?$/.test(file))
			.map((file) => `${dir}/${file}`)
			.filter((file) => pattern.test(readFileSync(new URL(file, root), 'utf8'))));
	assert.deepEqual(found(/ck:(auth|refresh)_token/), ['lib/auth.ts']);
	assert.deepEqual(found(/ck_(access|refresh)/), []);
});
