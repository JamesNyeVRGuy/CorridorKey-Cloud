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

const { authFetch } = await import('../lib/api.ts');
const { adminFetch } = await import('../app/admin/adminFetch.ts');
const { loadUserOrgs, useOrgs } = await import('../lib/stores/orgs.ts');
const { refreshCredits, useCredits } = await import('../lib/stores/credits.ts');

let calls;
let refreshOk;
let storage;

const json = (body, status = 200) => new Response(JSON.stringify(body), { status });

/** Server where only the `fresh` access token is accepted. */
async function server(url, init = {}) {
	calls.push({ url, init });
	if (url === '/api/auth/refresh') {
		return refreshOk ? json({ access_token: 'fresh', refresh_token: 'r2', user: { id: 'u1' } }) : json({}, 401);
	}
	if (url.includes('/api/auth/media-cookie')) return json({});
	if (init.headers?.Authorization !== 'Bearer fresh') return json({ detail: 'Token expired' }, 401);
	if (url === '/api/orgs') return json({ orgs: [{ org_id: 'o1', name: 'One', personal: true }] });
	if (url.endsWith('/credits')) return json({ available_seconds: 60 });
	return json({ ok: true });
}

test.beforeEach(() => {
	calls = [];
	refreshOk = true;
	const data = new Map([
		['ck:auth_token', 'stale'],
		['ck:refresh_token', 'r1'],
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

test('authFetch sends the sign-in and org headers and keeps the caller\'s request', async () => {
	storage.setItem('ck:auth_token', 'fresh');
	const { signal } = new AbortController();
	const res = await authFetch('/api/thing', { method: 'PUT', body: 'x', signal, headers: { 'Content-Type': 'text/plain' } });
	assert.equal(res.status, 200);
	const [{ init }] = callsTo('/api/thing');
	assert.deepEqual(init.headers, { 'Content-Type': 'text/plain', Authorization: 'Bearer fresh', 'X-Org-Id': 'o1' });
	assert.equal(init.signal, signal);
	assert.equal(init.body, 'x');
});

test('authFetch renews an expired sign-in and retries with the same signal and body', async () => {
	const { signal } = new AbortController();
	const res = await authFetch('/api/thing', { method: 'POST', body: 'x', signal });
	assert.equal(res.status, 200);
	const sent = callsTo('/api/thing');
	assert.equal(sent.length, 2);
	assert.equal(sent[1].init.headers.Authorization, 'Bearer fresh');
	assert.equal(sent[1].init.signal, signal);
	assert.equal(sent[1].init.body, 'x');
});

test('authFetch adds no sign-in header when there is no session', async () => {
	storage.removeItem('ck:auth_token');
	storage.removeItem('ck:active_org');
	globalThis.fetch = async (url, init) => { calls.push({ url, init }); return json({}); };
	await authFetch('/api/thing');
	assert.deepEqual(calls[0].init.headers, {});
});

test('admin pages, orgs and credits renew an expired sign-in', async () => {
	assert.deepEqual(await adminFetch('/api/admin/stats'), { ok: true });

	storage.setItem('ck:auth_token', 'stale');
	await loadUserOrgs();
	assert.equal(useOrgs.getState().userOrgs[0]?.org_id, 'o1');

	storage.setItem('ck:auth_token', 'stale');
	await refreshCredits();
	assert.equal(useCredits.getState().availableSeconds, 60);
});

test('a sign-in that cannot be renewed signs out and keeps the server message', async () => {
	refreshOk = false;
	await assert.rejects(adminFetch('/api/admin/stats'), { message: 'Token expired' });
	assert.equal(storage.getItem('ck:auth_token'), null);
	assert.equal(window.location.href, '/login');
});

test('only lib/auth.ts reads the stored token', () => {
	const found = ['app', 'components', 'lib'].flatMap((dir) =>
		readdirSync(new URL(`${dir}/`, root), { recursive: true })
			.filter((file) => /\.tsx?$/.test(file))
			.map((file) => `${dir}/${file}`)
			.filter((file) => readFileSync(new URL(file, root), 'utf8').includes('ck:auth_token')));
	assert.deepEqual(found, ['lib/auth.ts']);
});

test('requests that expire together share one refresh', async () => {
	const results = await Promise.all(['/api/a', '/api/b', '/api/c'].map((path) => authFetch(path)));
	assert.deepEqual(results.map((res) => res.status), [200, 200, 200]);
	assert.equal(calls.filter((call) => call.url === '/api/auth/refresh').length, 1);
	// A later expiry refreshes again.
	storage.setItem('ck:auth_token', 'stale');
	assert.equal((await authFetch('/api/a')).status, 200);
	assert.equal(calls.filter((call) => call.url === '/api/auth/refresh').length, 2);
});

test('deleting and moving a clip say which directory is meant', async () => {
	storage.setItem('ck:auth_token', 'fresh');
	const { api } = await import('../lib/api.ts');
	const from = { root_path: '/srv/p/folders/f/a' };
	await api.clips.delete('a', from);
	await api.clips.move('a', 'q', 'g', from);
	const sent = calls.filter((c) => c.url.includes('/clips/')).map((c) => new URL(c.url, 'http://x').searchParams);
	assert.deepEqual(sent.map((q) => q.get('source_path')), [from.root_path, from.root_path]);
	assert.equal(sent[1].get('target_folder'), 'g');
});
