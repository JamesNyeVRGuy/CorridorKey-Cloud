import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';
import {
	CHUNK_RECOVERY_MOUNTED_FLAG,
	CHUNK_RELOAD_COOLDOWN_MS,
	CHUNK_RELOAD_KEY,
	holdReloads,
	isChunkLoadError,
	isNextStaticUrl,
	isReloadHeld,
	isStylesheetLink,
	shouldReloadOnce,
	withReloadsHeld,
} from '../lib/chunkRecovery.ts';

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
	};
}

test('exports expected storage key, cooldown duration, and mounted flag', () => {
	assert.equal(CHUNK_RELOAD_KEY, 'ck:chunk_reload_at');
	assert.equal(CHUNK_RELOAD_COOLDOWN_MS, 60_000);
	assert.equal(CHUNK_RECOVERY_MOUNTED_FLAG, '__ckChunkRecoveryMounted');
});

test('isNextStaticUrl matches /_next/static/ relative and absolute URLs', () => {
	assert.equal(isNextStaticUrl('/_next/static/chunks/app.js'), true);
	assert.equal(isNextStaticUrl('/_next/static/css/styles.css?dpl=123'), true);
	assert.equal(isNextStaticUrl('https://corridorkey.cloud/_next/static/chunks/main.js'), true);
	assert.equal(isNextStaticUrl('//corridorkey.cloud/_next/static/chunks/main.js'), true);
});

test('isNextStaticUrl rejects non-static and malformed URLs', () => {
	assert.equal(isNextStaticUrl('/_next/static'), false);
	assert.equal(isNextStaticUrl('/_next/image?url=/foo.png'), false);
	assert.equal(isNextStaticUrl('/api/_next/static/app.js'), false);
	assert.equal(isNextStaticUrl('https://example.com/page?next=/_next/static/a.js'), false);
	assert.equal(isNextStaticUrl('https://example.com/assets/app.js'), false);
	assert.equal(isNextStaticUrl(''), false);
	assert.equal(isNextStaticUrl(null), false);
	assert.equal(isNextStaticUrl(undefined), false);
	assert.equal(isNextStaticUrl(42), false);
	assert.equal(isNextStaticUrl('http://[::1'), false);
});

test('isStylesheetLink accepts only rel=stylesheet', () => {
	assert.equal(isStylesheetLink('stylesheet'), true);
	assert.equal(isStylesheetLink('STYLESHEET'), true);
	assert.equal(isStylesheetLink(' stylesheet '), true);
	assert.equal(isStylesheetLink('prefetch'), false);
	assert.equal(isStylesheetLink('preload'), false);
	assert.equal(isStylesheetLink('modulepreload'), false);
	assert.equal(isStylesheetLink('alternate stylesheet'), false);
	assert.equal(isStylesheetLink('icon'), false);
	assert.equal(isStylesheetLink(''), false);
	assert.equal(isStylesheetLink(null), false);
	assert.equal(isStylesheetLink(undefined), false);
});

test('isChunkLoadError detects known chunk and dynamic import errors', () => {
	const named = new Error('Loading failed');
	named.name = 'ChunkLoadError';
	assert.equal(isChunkLoadError(named), true);
	assert.equal(isChunkLoadError({ name: 'ChunkLoadError', message: '' }), true);
	assert.equal(isChunkLoadError(new Error('Loading chunk 42 failed.')), true);
	assert.equal(isChunkLoadError(new Error('Loading CSS chunk main-abc failed.')), true);
	assert.equal(
		isChunkLoadError(
			new TypeError('Failed to fetch dynamically imported module: https://corridorkey.cloud/_next/static/chunks/a.js'),
		),
		true,
	);
	assert.equal(isChunkLoadError(new Error('Importing a module script failed.')), true);
	assert.equal(isChunkLoadError(new Error('error loading dynamically imported module')), true);
	assert.equal(isChunkLoadError(new Error('Could not load /_next/static/chunks/page.js')), true);
	assert.equal(isChunkLoadError('ChunkLoadError: timeout'), true);
});

test('isChunkLoadError ignores unrelated errors and non-errors', () => {
	assert.equal(isChunkLoadError(new Error('Network error')), false);
	assert.equal(isChunkLoadError(new TypeError('Failed to fetch')), false);
	assert.equal(isChunkLoadError(new TypeError('Cannot read properties of undefined')), false);
	assert.equal(isChunkLoadError('Plain failure'), false);
	assert.equal(isChunkLoadError(null), false);
	assert.equal(isChunkLoadError(undefined), false);
	assert.equal(isChunkLoadError(500), false);
	assert.equal(isChunkLoadError({}), false);
});

test('shouldReloadOnce allows one reload and suppresses repeats within cooldown', () => {
	const storage = createMemoryStorage();
	const start = 1_700_000_000_000;

	assert.equal(shouldReloadOnce(storage, start), true);
	assert.equal(storage.getItem(CHUNK_RELOAD_KEY), String(start));

	assert.equal(shouldReloadOnce(storage, start + 1_000), false);
	assert.equal(shouldReloadOnce(storage, start + CHUNK_RELOAD_COOLDOWN_MS - 1), false);
	assert.equal(storage.getItem(CHUNK_RELOAD_KEY), String(start));
});

test('shouldReloadOnce permits retry once cooldown elapses', () => {
	const storage = createMemoryStorage();
	const start = 1_700_000_000_000;

	assert.equal(shouldReloadOnce(storage, start), true);
	const after = start + CHUNK_RELOAD_COOLDOWN_MS;
	assert.equal(shouldReloadOnce(storage, after), true);
	assert.equal(storage.getItem(CHUNK_RELOAD_KEY), String(after));
	assert.equal(shouldReloadOnce(storage, after + 5_000), false);
});

test('shouldReloadOnce recovers from corrupt stored values', () => {
	const storage = createMemoryStorage();
	storage.setItem(CHUNK_RELOAD_KEY, 'not-a-timestamp');
	const now = 1_700_000_000_000;

	assert.equal(shouldReloadOnce(storage, now), true);
	assert.equal(storage.getItem(CHUNK_RELOAD_KEY), String(now));
	assert.equal(shouldReloadOnce(storage, now + 100), false);
});

test('holdReloads blocks automatic reloads without consuming cooldown and nests safely', () => {
	const storage = createMemoryStorage();
	const start = 1_700_000_000_000;

	assert.equal(isReloadHeld(), false);
	const releaseA = holdReloads();
	const releaseB = holdReloads();
	assert.equal(isReloadHeld(), true);

	assert.equal(shouldReloadOnce(storage, start), false);
	assert.equal(storage.getItem(CHUNK_RELOAD_KEY), null);

	// Double-releasing A must not release B.
	releaseA();
	releaseA();
	assert.equal(isReloadHeld(), true);
	assert.equal(shouldReloadOnce(storage, start + 1_000), false);
	assert.equal(storage.getItem(CHUNK_RELOAD_KEY), null);

	releaseB();
	assert.equal(isReloadHeld(), false);
	assert.equal(shouldReloadOnce(storage, start + 2_000), true);
	assert.equal(storage.getItem(CHUNK_RELOAD_KEY), String(start + 2_000));
});

test('shouldReloadOnce fails closed when sessionStorage is unavailable or throws', () => {
	assert.equal(shouldReloadOnce(null, 1_000), false);
	assert.equal(
		shouldReloadOnce(
			{
				getItem() {
					throw new Error('SecurityError');
				},
				setItem() {},
			},
			1_000,
		),
		false,
	);
	assert.equal(
		shouldReloadOnce(
			{
				getItem() {
					return null;
				},
				setItem() {
					throw new Error('QuotaExceededError');
				},
			},
			1_000,
		),
		false,
	);

	// Default lookup without global window returns false.
	assert.equal(shouldReloadOnce(), false);
});

test('shouldReloadOnce fails closed when window.sessionStorage getter throws', () => {
	const prev = globalThis.window;
	try {
		Object.defineProperty(globalThis, 'window', {
			configurable: true,
			value: {
				get sessionStorage() {
					throw new Error('SecurityError');
				},
			},
		});
		assert.equal(shouldReloadOnce(), false);
	} finally {
		if (prev === undefined) {
			delete globalThis.window;
		} else {
			Object.defineProperty(globalThis, 'window', { configurable: true, value: prev });
		}
	}
});

test('withReloadsHeld blocks reloads until the task settles, even when it fails', async () => {
	const storage = createMemoryStorage();
	let finish;
	const upload = withReloadsHeld(() => new Promise((resolve) => (finish = resolve)));
	assert.equal(shouldReloadOnce(storage, 1_000), false);
	assert.equal(storage.getItem(CHUNK_RELOAD_KEY), null, 'a held reload must not use the cooldown');
	finish('uploaded');
	assert.equal(await upload, 'uploaded');
	assert.equal(isReloadHeld(), false);

	await assert.rejects(withReloadsHeld(() => Promise.reject(new Error('network'))), /network/);
	assert.equal(isReloadHeld(), false);
	assert.equal(shouldReloadOnce(storage, 1_000), true);
});

test('layout.tsx inline head script filters links, respects mounted flag, and shares cooldown', () => {
	const layoutSource = readFileSync(new URL('../app/layout.tsx', import.meta.url), 'utf8');
	const match = layoutSource.match(/__html:\s*\n?\s*"([^"]*ck:chunk_reload_at[^"]*)"/);
	assert.ok(match, 'inline chunk recovery script not found in app/layout.tsx');
	const inlineScript = match[1];

	function runHarness({ sessionStorage, nowRef }) {
		let listener = null;
		let capture = null;
		let reloads = 0;
		const win = {
			addEventListener(type, fn, cap) {
				if (type === 'error') {
					listener = fn;
					capture = cap;
				}
			},
		};
		Object.defineProperty(win, 'sessionStorage', {
			get() {
				if (typeof sessionStorage === 'function') return sessionStorage();
				return sessionStorage;
			},
		});
		const context = {
			window: win,
			location: {
				href: 'https://corridorkey.cloud/clips',
				reload() {
					reloads += 1;
				},
			},
			URL,
			Date: { now: () => nowRef.value },
			isFinite,
		};
		vm.runInNewContext(inlineScript, context);
		assert.equal(capture, true, 'error listener must use capture phase');
		return {
			win,
			dispatch(event) {
				listener(event);
			},
			get reloads() {
				return reloads;
			},
		};
	}

	const storage = createMemoryStorage();
	const nowRef = { value: 1_700_000_000_000 };
	const h = runHarness({ sessionStorage: storage, nowRef });

	// Ignores non-script/link, non-stylesheet links, and non-static assets.
	h.dispatch({ target: { tagName: 'IMG', src: 'https://corridorkey.cloud/_next/static/media/a.png' } });
	h.dispatch({ target: { tagName: 'SCRIPT', src: 'https://example.com/other.js' } });
	h.dispatch({ target: { tagName: 'LINK', rel: 'stylesheet', href: 'https://example.com/page?next=/_next/static/a.css' } });
	h.dispatch({ target: { tagName: 'LINK', rel: 'prefetch', href: '/_next/static/chunks/next.js' } });
	h.dispatch({ target: { tagName: 'LINK', rel: 'preload', href: '/_next/static/css/app.css' } });
	h.dispatch({ target: { tagName: 'LINK', rel: 'modulepreload', href: '/_next/static/chunks/mod.js' } });
	h.dispatch({ target: { tagName: 'LINK', rel: '', href: '/_next/static/css/app.css' } });
	assert.equal(h.reloads, 0);

	// Reloads once on /_next/static/ script failure.
	h.dispatch({ target: { tagName: 'SCRIPT', src: 'https://corridorkey.cloud/_next/static/chunks/app.js' } });
	assert.equal(h.reloads, 1);
	assert.equal(storage.getItem(CHUNK_RELOAD_KEY), String(nowRef.value));

	// Suppresses repeat failures during cooldown.
	nowRef.value += CHUNK_RELOAD_COOLDOWN_MS - 1;
	h.dispatch({ target: { tagName: 'LINK', rel: 'stylesheet', href: 'https://corridorkey.cloud/_next/static/css/app.css' } });
	assert.equal(h.reloads, 1);

	// Retries once cooldown elapses for stylesheet links.
	nowRef.value += 1;
	h.dispatch({ target: { tagName: 'LINK', rel: 'STYLESHEET', href: '/_next/static/css/app.css' } });
	assert.equal(h.reloads, 2);

	// Stops acting once ChunkLoadRecovery has mounted (without touching cooldown).
	const freshStorage = createMemoryStorage();
	const mounted = runHarness({ sessionStorage: freshStorage, nowRef });
	mounted.win[CHUNK_RECOVERY_MOUNTED_FLAG] = true;
	mounted.dispatch({ target: { tagName: 'SCRIPT', src: '/_next/static/chunks/app.js' } });
	mounted.dispatch({ target: { tagName: 'LINK', rel: 'stylesheet', href: '/_next/static/css/app.css' } });
	assert.equal(mounted.reloads, 0);
	assert.equal(freshStorage.getItem(CHUNK_RELOAD_KEY), null);

	// Fails closed when sessionStorage throws.
	const blocked = runHarness({
		sessionStorage: () => {
			throw new Error('SecurityError');
		},
		nowRef,
	});
	blocked.dispatch({ target: { tagName: 'SCRIPT', src: '/_next/static/chunks/app.js' } });
	assert.equal(blocked.reloads, 0);
});

test('layout.tsx inline script reloads after load only when the app never started and a file is gone', async () => {
	const layoutSource = readFileSync(new URL('../app/layout.tsx', import.meta.url), 'utf8');
	const inlineScript = layoutSource.match(/__html:\s*\n?\s*"([^"]*ck:chunk_reload_at[^"]*)"/)[1];

	async function run({ status, mounted = false, storage = createMemoryStorage() }) {
		const listeners = {};
		const requested = [];
		let reloads = 0;
		const window = {
			sessionStorage: storage,
			__ckChunkRecoveryMounted: mounted,
			addEventListener: (type, fn) => (listeners[type] = fn),
		};
		vm.runInNewContext(inlineScript, {
			window,
			location: { href: 'https://ck.test/clips', reload: () => (reloads += 1) },
			document: {
				querySelectorAll: () => [
					{ src: 'https://ck.test/_next/static/chunks/app.js' },
					{ src: 'https://other.test/analytics.js' },
				],
			},
			fetch: async (url) => {
				requested.push(url);
				if (status === 'offline') throw new TypeError('Failed to fetch');
				return { status };
			},
			setTimeout: (fn) => fn(),
			URL,
			Date,
			isFinite,
		});
		listeners.load();
		await new Promise((resolve) => setImmediate(resolve));
		return { reloads, requested };
	}

	const storage = createMemoryStorage();
	const gone = await run({ status: 404, storage });
	assert.equal(gone.reloads, 1);
	assert.deepEqual(gone.requested, ['https://ck.test/_next/static/chunks/app.js']);
	assert.equal((await run({ status: 404, storage })).reloads, 0, 'the cooldown stops a loop');
	assert.equal((await run({ status: 200 })).reloads, 0);
	assert.equal((await run({ status: 'offline' })).reloads, 0);
	assert.deepEqual(await run({ status: 404, mounted: true }), { reloads: 0, requested: [] });
});
