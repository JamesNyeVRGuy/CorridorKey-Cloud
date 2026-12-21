// Shared helpers for the old-vs-new frontend parity harness.
import { chromium } from 'playwright';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

export const CFG = {
	old: process.env.PARITY_OLD_URL || 'http://127.0.0.1:5174',
	new: process.env.PARITY_NEW_URL || 'http://127.0.0.1:5173',
	api: process.env.PARITY_API_URL || 'http://127.0.0.1:3000',
	out: process.env.PARITY_OUT || path.join(os.homedir(), '.local/state/ck-orch/parity'),
	adminEmail: process.env.PARITY_ADMIN_EMAIL || 'parity-admin@example.com',
	userEmail: process.env.PARITY_USER_EMAIL || 'parity-user@example.com',
	password: process.env.PARITY_PASSWORD || 'Parity-pass-123',
	viewport: { width: 1280, height: 800 },
};

export const APPS = ['old', 'new'];

export function ensureDir(d) {
	fs.mkdirSync(d, { recursive: true });
	return d;
}

export async function apiLogin(email, password = CFG.password) {
	const r = await fetch(`${CFG.api}/api/auth/login`, {
		method: 'POST',
		headers: { 'content-type': 'application/json' },
		body: JSON.stringify({ email, password }),
	});
	if (!r.ok) throw new Error(`login ${email}: ${r.status} ${await r.text()}`);
	return r.json();
}

/** Same shape lib/auth.ts keeps in localStorage. */
export function sessionToStorage(session) {
	const u = session.user || {};
	const app = u.app_metadata || {};
	const meta = u.user_metadata || {};
	return {
		'ck:auth_token': session.access_token,
		'ck:refresh_token': session.refresh_token,
		'ck:auth_user': JSON.stringify({
			id: u.id ?? '',
			email: u.email ?? '',
			name: meta.name ?? '',
			tier: app.tier ?? 'pending',
			org_ids: app.org_ids ?? [],
		}),
	};
}

/** Dismiss every guided-tour step so the overlay does not cover the page under test. */
export function tourDismissed() {
	const here = path.dirname(new URL(import.meta.url).pathname);
	const src = fs.readFileSync(path.join(here, '../../../web/frontend/components/GuidedTour.tsx'), 'utf8');
	const ids = [...src.matchAll(/\{ id: '([\w-]+)'/g)].map((m) => m[1]);
	return { 'ck:tour': JSON.stringify(ids) };
}

export async function launch() {
	return chromium.launch({ headless: true });
}

/** New context; third-party hosts are stubbed so runs are offline-stable and identical for both apps. */
export async function newContext(browser, base, storage) {
	const ctx = await browser.newContext({ viewport: CFG.viewport, reducedMotion: 'reduce' });
	const host = new URL(base).host;
	await ctx.route('**/*', (route) => {
		const u = new URL(route.request().url());
		if (u.host === host || u.hostname === '127.0.0.1' || u.hostname === 'localhost') return route.continue();
		const type = route.request().resourceType();
		const ct = type === 'stylesheet' ? 'text/css' : type === 'script' ? 'application/javascript' : 'text/plain';
		return route.fulfill({ status: 200, contentType: ct, body: '' });
	});
	if (storage) {
		await ctx.addInitScript((kv) => {
			for (const [k, v] of Object.entries(kv)) localStorage.setItem(k, v);
		}, storage);
	}
	return ctx;
}

export function attachRecorders(page, base) {
	const rec = { api: new Set(), consoleErrors: [], pageErrors: [], failed: [] };
	const origin = new URL(base).origin;
	page.on('request', (req) => {
		const u = new URL(req.url());
		if (u.origin === origin && u.pathname.startsWith('/api/')) rec.api.add(`${req.method()} ${u.pathname}`);
	});
	page.on('console', (m) => {
		if (m.type() === 'error') rec.consoleErrors.push(m.text().slice(0, 300));
	});
	page.on('pageerror', (e) => rec.pageErrors.push(String(e.message || e).slice(0, 300)));
	page.on('requestfailed', (r) => {
		const u = new URL(r.url());
		if (u.origin === origin) rec.failed.push(`${r.method()} ${u.pathname} ${r.failure()?.errorText}`);
	});
	return rec;
}

export async function settle(page, ms = 1500) {
	await page.waitForLoadState('networkidle', { timeout: 6000 }).catch(() => {});
	await page.waitForTimeout(ms);
}

export async function extract(page) {
	return page.evaluate(() => {
		const txt = (el) => (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
		const uniq = (a) => [...new Set(a.filter(Boolean))];
		const vis = (el) => !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
		const q = (sel) => [...document.querySelectorAll(sel)].filter(vis);
		return {
			title: document.title,
			headings: uniq(q('h1,h2,h3').map(txt)),
			landmarks: {
				nav: uniq(q('nav a, aside a, header a').map(txt)),
				buttons: uniq(q('button, [role=button]').map(txt)).slice(0, 40),
				labels: uniq(q('label').map(txt)).slice(0, 30),
				placeholders: uniq(q('input[placeholder],textarea[placeholder]').map((e) => e.getAttribute('placeholder'))),
				tableHeaders: uniq(q('th').map(txt)),
			},
			bodyTextLen: document.body.innerText.length,
			bodyText: uniq(document.body.innerText.split('\n').map((s) => s.trim()).filter((s) => s.length > 2)).slice(0, 80),
		};
	});
}
