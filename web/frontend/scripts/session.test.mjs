import assert from 'node:assert/strict';
import { existsSync, readFileSync } from 'node:fs';
import { registerHooks } from 'node:module';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import ts from 'typescript';

const root = new URL('../', import.meta.url);

// The app's files use extensionless imports and syntax Node can't strip, so compile them here.
registerHooks({
	resolve(specifier, context, nextResolve) {
		let url;
		if (specifier.startsWith('@/')) url = new URL(`${specifier.slice(2)}.ts`, root);
		else if (specifier.startsWith('.') && context.parentURL?.includes('.ts')) url = new URL(`${specifier}.ts`, context.parentURL);
		if (url && existsSync(url)) {
			// Each `?tab` of auth.ts is a browser tab with its own memory.
			const tab = ['./auth', './fileTransfer'].includes(specifier) ? new URL(context.parentURL).search : '';
			return { url: url.href + tab, shortCircuit: true };
		}
		return nextResolve(specifier, context);
	},
	load(url, context, nextLoad) {
		const { pathname } = new URL(url);
		if (!pathname.endsWith('.ts')) return nextLoad(url, context);
		const { outputText } = ts.transpileModule(readFileSync(fileURLToPath(new URL(pathname, url)), 'utf8'), {
			compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022, verbatimModuleSyntax: false },
		});
		return { format: 'module', source: outputText, shortCircuit: true };
	},
});

let tabs = 0;
const openTab = () => import(`../lib/auth.ts?tab${++tabs}`);

const ACCESS = 'ck:auth_token';
const REFRESH = 'ck:refresh_token';
const MARKER = 'ck:session_expires';
const USER = 'ck:auth_user';
const PENDING = 'ck:signout_pending';
const HOUR = 3_600_000;
const USER_JSON = JSON.stringify({ id: 'u1', email: 'a@b.c', name: 'A', tier: 'member', org_ids: [] });
const SESSION = {
	expires_in: 3600,
	expires_at: 1,
	user: { id: 'u1', email: 'a@b.c', app_metadata: { tier: 'member' }, user_metadata: { name: 'A' } },
};

const json = (body, status = 200) => new Response(JSON.stringify(body), { status });

let data;
let calls;
/** Answers to the requests, in order. The last one repeats. */
let answers;

function setNavigator(value) {
	Object.defineProperty(globalThis, 'navigator', { configurable: true, value });
}

/** navigator.locks for one lock name, shared by all tabs. */
function createLocks() {
	let tail = Promise.resolve();
	return {
		request(_name, fn) {
			const run = tail.then(fn);
			tail = run.catch(() => {});
			return run;
		},
	};
}

const oldSession = () => {
	data.set(ACCESS, 'old-access');
	data.set(REFRESH, 'old-refresh');
	data.set(USER, USER_JSON);
};
const cookieSession = (endsIn = -1) => {
	data.set(MARKER, String(Date.now() + endsIn));
	data.set(USER, USER_JSON);
};
const noTokens = () => assert.ok(!data.has(ACCESS) && !data.has(REFRESH));

test.beforeEach(() => {
	data = new Map();
	calls = [];
	answers = [() => json(SESSION)];
	globalThis.localStorage = {
		getItem: (k) => data.get(k) ?? null,
		setItem: (k, v) => data.set(k, String(v)),
		removeItem: (k) => data.delete(k),
	};
	globalThis.window = { localStorage, location: { pathname: '/clips', href: '/clips' } };
	setNavigator({ locks: createLocks() });
	globalThis.fetch = async (url, init = {}) => {
		calls.push({ url, headers: init.headers ?? {} });
		const answer = answers.length > 1 ? answers.shift() : answers[0];
		return answer();
	};
});

/** Run with the 1 second wait before a second try skipped. */
async function skipWaits(t, promise) {
	let done = false;
	const end = promise.finally(() => (done = true));
	while (!done) {
		await new Promise((resolve) => setImmediate(resolve));
		t.mock.timers.tick(1000);
	}
	return end;
}

test('login stores no token, only the user and when to renew', async () => {
	const auth = await openTab();
	oldSession();
	data.set(PENDING, '1');
	const session = await auth.login('a@b.c', 'pw');
	assert.equal(session.user.tier, 'member');
	assert.equal(calls[0].headers['X-CK-Session'], 'cookie');
	assert.deepEqual([...data.keys()].sort(), [USER, MARKER].sort());
	assert.ok(Math.abs(Number(data.get(MARKER)) - Date.now() - HOUR) < 5000);
	assert.equal(data.get(USER), USER_JSON);
});

test('the user record from email confirmation is understood', async () => {
	const auth = await openTab();
	auth.storeSession({ expires_in: 60, user: { user_id: 'u9', email: 'x@y.z', name: 'X', tier: 'member' } });
	assert.deepEqual(auth.getStoredUser(), { id: 'u9', email: 'x@y.z', name: 'X', tier: 'member', org_ids: [] });
});

test('an old session becomes a cookie session once', async () => {
	const auth = await openTab();
	oldSession();
	assert.equal(await auth.ensureSession(), 'ok');
	assert.equal(calls[0].headers['X-Refresh-Token'], 'old-refresh');
	assert.equal(calls[0].headers['X-CK-Session'], 'cookie');
	noTokens();
	assert.equal(auth.oldToken(), null);
	assert.equal(await auth.ensureSession(), 'ok');
	assert.equal(calls.length, 1);
});

for (const [name, answer] of [
	['403 bad_origin', () => json({ code: 'bad_origin' }, 403)],
	['403 from a proxy', () => new Response('<html>', { status: 403 })],
	['429', () => json({}, 429)],
	['502', () => json({}, 502)],
	['a network error', () => { throw new TypeError('Failed to fetch'); }],
]) {
	test(`a conversion that fails with ${name} keeps the old tokens and tries again later`, async (t) => {
		t.mock.timers.enable({ apis: ['Date'], now: 1_700_000_000_000 });
		const auth = await openTab();
		oldSession();
		answers = [answer];
		assert.equal(await auth.ensureSession(), 'later');
		assert.equal(data.get(REFRESH), 'old-refresh');
		assert.equal(auth.oldToken(), 'old-access');
		assert.ok(auth.hasSession());
		assert.equal(await auth.ensureSession(), 'later');
		assert.equal(calls.length, 1);
		t.mock.timers.tick(5000);
		answers = [() => json(SESSION)];
		assert.equal(await auth.ensureSession(), 'ok');
		noTokens();
	});
}

test('a cookie session survives a login service that is down', async () => {
	const auth = await openTab();
	cookieSession();
	answers = [() => json({}, 502)];
	assert.equal(await auth.refreshSession(), 'later');
	assert.ok(auth.hasSession());
});

test('one refusal is tried again', async (t) => {
	t.mock.timers.enable({ apis: ['setTimeout'] });
	const auth = await openTab();
	cookieSession();
	answers = [() => json({}, 401), () => json(SESSION)];
	assert.equal(await skipWaits(t, auth.refreshSession()), 'ok');
	assert.equal(calls.length, 2);
});

test('two refusals end the session without calling logout', async (t) => {
	t.mock.timers.enable({ apis: ['setTimeout'] });
	const auth = await openTab();
	cookieSession();
	answers = [() => json({}, 401)];
	assert.equal(await skipWaits(t, auth.refreshSession()), 'over');
	assert.equal(data.size, 0);
	assert.deepEqual(calls.map((c) => c.url), ['/api/auth/refresh', '/api/auth/refresh']);
	assert.equal(await auth.ensureSession(), 'over');
	assert.equal(calls.length, 2);
});

test('a ban ends the session', async () => {
	const auth = await openTab();
	cookieSession();
	answers = [() => json({ code: 'banned' }, 403)];
	assert.equal(await auth.refreshSession(), 'over');
	assert.equal(data.size, 0);
});

test('dead old tokens do not end a cookie session that is still good', async (t) => {
	t.mock.timers.enable({ apis: ['setTimeout'] });
	const auth = await openTab();
	oldSession();
	cookieSession();
	answers = [() => json({}, 401), () => json({}, 401), () => json(SESSION)];
	assert.equal(await skipWaits(t, auth.refreshSession()), 'ok');
	assert.equal(calls[2].headers['X-Refresh-Token'], undefined);
	noTokens();
});

test('tabs that refresh together send one request', async () => {
	const [one, two] = [await openTab(), await openTab()];
	cookieSession();
	assert.deepEqual(await Promise.all([one.refreshSession(), two.refreshSession()]), ['ok', 'ok']);
	assert.equal(calls.length, 1);
});

test('without locks, a tab that was refused uses what the other tab renewed', async (t) => {
	t.mock.timers.enable({ apis: ['setTimeout'] });
	setNavigator({});
	const [one, two] = [await openTab(), await openTab()];
	cookieSession();
	answers = [() => json(SESSION), () => json({}, 401)];
	assert.deepEqual(await skipWaits(t, Promise.all([one.refreshSession(), two.refreshSession()])), ['ok', 'ok']);
	assert.equal(calls.length, 2);
	assert.ok(one.hasSession());
});

test('tokens an old tab writes during the conversion are converted next', async () => {
	const auth = await openTab();
	oldSession();
	answers = [
		() => {
			data.set(REFRESH, 'newer-refresh');
			return json(SESSION);
		},
		() => json(SESSION),
	];
	assert.equal(await auth.ensureSession(), 'ok');
	assert.equal(data.get(REFRESH), 'newer-refresh');
	assert.equal(await auth.ensureSession(), 'ok');
	assert.equal(calls[1].headers['X-Refresh-Token'], 'newer-refresh');
	noTokens();
});

test('an API that still answers with tokens keeps working and is not asked every time', async () => {
	const auth = await openTab();
	oldSession();
	answers = [() => json({ ...SESSION, access_token: 'a2', refresh_token: 'r2' })];
	assert.equal(await auth.refreshSession(), 'ok');
	assert.equal(auth.oldToken(), 'a2');
	assert.equal(data.get(REFRESH), 'r2');
	await auth.ensureSession();
	assert.equal(calls.length, 1);
});

test('signing out clears this browser and tells the server', async () => {
	const auth = await openTab();
	oldSession();
	answers = [() => new Response(null, { status: 204 })];
	await auth.logout();
	assert.deepEqual(calls, [
		{ url: '/api/auth/logout', headers: { Authorization: 'Bearer old-access', 'X-Refresh-Token': 'old-refresh' } },
	]);
	assert.equal(data.size, 0);
});

test('signing out removes the preview cookie an old version left on the file host', async (t) => {
	process.env.NEXT_PUBLIC_CKWEB_FILE_BASE = 'https://files.example.test';
	t.after(() => delete process.env.NEXT_PUBLIC_CKWEB_FILE_BASE);
	const auth = await openTab();
	cookieSession(HOUR);
	answers = [() => { throw new TypeError('offline'); }, () => new Response(null, { status: 204 })];
	await auth.logout();
	assert.deepEqual(calls.map((c) => c.url), ['https://files.example.test/api/auth/media-cookie/clear', '/api/auth/logout']);
	assert.equal(data.size, 0);
});

test('without locks, a login waits for the sign-out that runs before it', async () => {
	setNavigator({});
	const auth = await openTab();
	data.set(PENDING, '1');
	let finish;
	answers = [() => new Promise((resolve) => (finish = resolve)), () => json(SESSION)];
	const signOut = auth.finishSignOut();
	const login = auth.login('a@b.c', 'pw');
	await new Promise((resolve) => setImmediate(resolve));
	assert.deepEqual(calls.map((c) => c.url), ['/api/auth/logout']);
	finish(new Response(null, { status: 204 }));
	await Promise.all([signOut, login]);
	assert.deepEqual(calls.map((c) => c.url), ['/api/auth/logout', '/api/auth/login']);
	assert.ok(auth.hasSession());
});

test('a sign-out while offline is completed on the next visit', async () => {
	const auth = await openTab();
	cookieSession(HOUR);
	answers = [() => { throw new TypeError('offline'); }];
	await auth.logout();
	assert.equal(auth.hasSession(), false);
	assert.equal(auth.isInterrupted(), false);
	assert.equal(await auth.ensureSession(), 'over');

	const next = await openTab();
	answers = [() => new Response(null, { status: 204 })];
	await next.finishSignOut();
	assert.equal(calls.at(-1).url, '/api/auth/logout');
	assert.equal(data.size, 0);
	const sent = calls.length;
	await next.finishSignOut();
	assert.equal(calls.length, sent);
});

test('a session whose user is gone is only restored on request', async () => {
	const auth = await openTab();
	cookieSession();
	data.delete(USER);
	assert.equal(auth.isInterrupted(), true);
	assert.equal(await auth.ensureSession(), 'over');
	assert.equal(await auth.refreshSession(), 'over');
	assert.equal(calls.length, 0);
	assert.equal(await auth.refreshSession({ restore: true }), 'ok');
	assert.equal(auth.isInterrupted(), false);
	assert.equal(data.get(USER), USER_JSON);
});

test('an upload stops before sending when the sign-in has run out and cannot be renewed', async () => {
	const { api } = await import('../lib/api.ts?upload');
	let sent = 0;
	globalThis.XMLHttpRequest = class {
		upload = {};
		open() {}
		setRequestHeader() {}
		send() {
			sent++;
			assert.equal(this.withCredentials, true);
			this.status = 200;
			this.responseText = '{}';
			this.onloadend();
			this.onload();
		}
	};
	globalThis.window.addEventListener = () => {};
	answers = [() => json({}, 502)];
	cookieSession();
	await assert.rejects(api.upload.mask('clip', new Blob(['x'])), /Could not renew your sign-in/);
	assert.equal(sent, 0);
	// Still valid for a moment: the server checks the sign-in before it reads the file.
	cookieSession(30_000);
	await api.upload.mask('clip', new Blob(['x']));
	assert.equal(sent, 1);
});
