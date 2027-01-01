import assert from 'node:assert/strict';
import { registerHooks } from 'node:module';
import test from 'node:test';

const authState = {
	hasSession: false,
	token: null,
	user: null,
	refreshClearsSession: false,
};

function createMemoryStorage() {
	const data = new Map();
	return {
		data,
		getItem(key) {
			return data.has(key) ? data.get(key) : null;
		},
		setItem(key, value) {
			data.set(key, String(value));
		},
		removeItem(key) {
			data.delete(key);
		},
	};
}

const mockAuthUrl = 'data:text/javascript,' + encodeURIComponent(`
	export function hasSession() { return globalThis.__mockAuth.hasSession; }
	export async function getToken() {
		if (globalThis.__mockAuth.refreshClearsSession) {
			globalThis.__mockAuth.hasSession = false;
			return null;
		}
		return globalThis.__mockAuth.token;
	}
	export function getStoredUser() { return globalThis.__mockAuth.user; }
`);

globalThis.__mockAuth = authState;

registerHooks({
	resolve(specifier, context, nextResolve) {
		if (specifier === './auth' && context.parentURL?.endsWith('/lib/entry.ts')) {
			return { url: mockAuthUrl, shortCircuit: true };
		}
		return nextResolve(specifier, context);
	},
});

const {
	AFTER_AUTH_KEY,
	AFTER_AUTH_TTL_MS,
	appEntryPath,
	clearAfterAuthPath,
	consumeAfterAuthPath,
	setAfterAuthPath,
} = await import('../lib/entry.ts');

test.beforeEach(() => {
	globalThis.localStorage = createMemoryStorage();
	authState.hasSession = false;
	authState.token = null;
	authState.user = null;
	authState.refreshClearsSession = false;
});

test('appEntryPath returns null when signed out', async () => {
	assert.equal(await appEntryPath(), null);
});

test('appEntryPath returns null when getToken clears an invalid session', async () => {
	authState.hasSession = true;
	authState.refreshClearsSession = true;
	assert.equal(await appEntryPath(), null);
});

test('appEntryPath returns /clips when signed in', async () => {
	authState.hasSession = true;
	authState.token = 'tok';
	authState.user = { id: 'u1', email: 'artist@example.com', name: 'Artist', tier: 'member', org_ids: [] };
	assert.equal(await appEntryPath(), '/clips');
});

test('appEntryPath returns /pending with email for unconfirmed users', async () => {
	authState.hasSession = true;
	authState.token = 'tok';
	authState.user = { id: 'u1', email: 'new+user@example.com', name: '', tier: 'pending', org_ids: [] };
	assert.equal(await appEntryPath(), '/pending?email=new%2Buser%40example.com');
});

test('consumeAfterAuthPath returns allowlisted path once and clears storage', () => {
	const now = 1_700_000_000_000;
	setAfterAuthPath('/nodes/setup', now);
	assert.equal(consumeAfterAuthPath(now + 1000), '/nodes/setup');
	assert.equal(globalThis.localStorage.getItem(AFTER_AUTH_KEY), null);
	assert.equal(consumeAfterAuthPath(now + 2000), '/clips');
});

test('consumeAfterAuthPath rejects disallowed paths and clears storage', () => {
	const now = 1_700_000_000_000;
	for (const bad of ['/admin', 'https://evil.example', '//evil.example', '/nodes/setup?next=//evil', '']) {
		globalThis.localStorage.setItem(AFTER_AUTH_KEY, JSON.stringify({ path: bad, at: now }));
		assert.equal(consumeAfterAuthPath(now + 1000), '/clips');
		assert.equal(globalThis.localStorage.getItem(AFTER_AUTH_KEY), null);
	}
	setAfterAuthPath('/admin', now);
	assert.equal(globalThis.localStorage.getItem(AFTER_AUTH_KEY), null);
});

test('consumeAfterAuthPath rejects expired and future timestamps and clears storage', () => {
	const now = 1_700_000_000_000;
	setAfterAuthPath('/nodes/setup', now);
	assert.equal(consumeAfterAuthPath(now + AFTER_AUTH_TTL_MS), '/clips');
	assert.equal(globalThis.localStorage.getItem(AFTER_AUTH_KEY), null);

	setAfterAuthPath('/nodes/setup', now + 5_000);
	assert.equal(consumeAfterAuthPath(now), '/clips');
	assert.equal(globalThis.localStorage.getItem(AFTER_AUTH_KEY), null);
});

test('consumeAfterAuthPath handles malformed JSON and invalid payloads', () => {
	const now = 1_700_000_000_000;
	for (const raw of ['{not json', 'null', '[]', '"nodes/setup"', JSON.stringify({ path: '/nodes/setup' }), JSON.stringify({ path: '/nodes/setup', at: 'now' })]) {
		globalThis.localStorage.setItem(AFTER_AUTH_KEY, raw);
		assert.equal(consumeAfterAuthPath(now), '/clips');
		assert.equal(globalThis.localStorage.getItem(AFTER_AUTH_KEY), null);
	}
});

test('clearAfterAuthPath removes stored destination', () => {
	setAfterAuthPath('/nodes/setup');
	clearAfterAuthPath();
	assert.equal(globalThis.localStorage.getItem(AFTER_AUTH_KEY), null);
	assert.equal(consumeAfterAuthPath(), '/clips');
});

test('storage errors fail safely to /clips', () => {
	Object.defineProperty(globalThis, 'localStorage', {
		configurable: true,
		value: {
			getItem() { throw new Error('blocked'); },
			setItem() { throw new Error('blocked'); },
			removeItem() { throw new Error('blocked'); },
		},
	});
	assert.doesNotThrow(() => setAfterAuthPath('/nodes/setup'));
	assert.doesNotThrow(() => clearAfterAuthPath());
	assert.equal(consumeAfterAuthPath(), '/clips');
});
