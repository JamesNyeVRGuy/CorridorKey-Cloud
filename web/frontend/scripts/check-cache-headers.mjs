// Starts the built server and checks which responses a shared cache may store.
// Run after `next build`.
import { spawn } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

const PORT = 3917;
const BASE = `http://127.0.0.1:${PORT}`;
const server = fileURLToPath(new URL('../.next/standalone/server.js', import.meta.url));
const baseline = JSON.parse(readFileSync(new URL('./static-routes.baseline.json', import.meta.url), 'utf8'));

// Every prerendered page is shared-cacheable except /auth/*.
const cached = baseline.filter((route) => !route.startsWith('/auth/')).map((route) => route.replace(/\[\w+\]/g, 'x'));
const uncached = [
	['/auth/confirm'],
	['/auth/confirm?token_hash=x&type=recovery'],
	['/auth/unknown'],
	['/api'],
	['/ws'],
	['/no-such-page'],
	['/clips/x/y'],
	['/clips/%E0%A4%A'],
	['/login', { RSC: '1' }],
	['/login?_rsc', { RSC: '1' }],
];

// Next answers these before any header rule applies, so there is no header.
const slashRedirects = ['/api/', '/login/', '/auth/confirm/'];

const child = spawn(process.execPath, [server], {
	env: { ...process.env, PORT: String(PORT), HOSTNAME: '127.0.0.1' },
	stdio: ['ignore', 'ignore', 'inherit'],
});

async function get(path, headers) {
	return fetch(BASE + path, { headers, redirect: 'manual' });
}

async function ready() {
	for (let attempt = 0; attempt < 100; attempt++) {
		if (child.exitCode !== null) break;
		try {
			return await get('/');
		} catch {
			await new Promise((resolve) => setTimeout(resolve, 100));
		}
	}
	throw new Error(`Server did not start on port ${PORT}.`);
}

const failures = [];
try {
	await ready();
	for (const path of cached) {
		const res = await get(path);
		const value = res.headers.get('cache-control') ?? '';
		if (res.status !== 200 || !value.includes('s-maxage=')) {
			failures.push(`${path} should be shared-cacheable (add it to CACHED_PAGES): ${res.status} ${value}`);
		}
	}
	for (const [path, headers] of uncached) {
		const res = await get(path, headers);
		const value = res.headers.get('cache-control') ?? '';
		if (/public|s-maxage/.test(value) || !value.includes('no-store')) {
			failures.push(`${path} must not be stored: ${res.status} ${value}`);
		}
	}
	for (const path of slashRedirects) {
		const res = await get(path);
		const value = res.headers.get('cache-control') ?? '';
		if (res.status !== 308 || /public|s-maxage/.test(value)) {
			failures.push(`${path} should redirect without a shared-cache header: ${res.status} ${value}`);
		}
	}
} finally {
	child.kill();
}

if (failures.length > 0) {
	console.error(`Cache header check failed:\n${failures.map((line) => `  ${line}`).join('\n')}`);
	process.exit(1);
}
console.log(`Cache header check passed: ${cached.length} cached pages, ${uncached.length + slashRedirects.length} uncached requests.`);
