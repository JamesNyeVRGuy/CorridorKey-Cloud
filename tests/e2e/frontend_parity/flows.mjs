// Critical-flow e2e checks, run against the new app and, where the flow exists, the old app.
// Results: <out>/flows.json and flows.md. Never throws on a failed flow; it records it.
import fs from 'node:fs';
import path from 'node:path';
import { CFG, ensureDir, apiLogin, sessionToStorage, tourDismissed, launch, newContext, attachRecorders, settle } from './lib.mjs';

const out = ensureDir(CFG.out);
const shotDir = ensureDir(path.join(out, 'flow-shots'));
const browser = await launch();
const adminLogin = await apiLogin(CFG.adminEmail);
const userLogin = await apiLogin(CFG.userEmail);
const adminStore = { ...sessionToStorage(adminLogin), ...tourDismissed() };
const userStore = { ...sessionToStorage(userLogin), ...tourDismissed() };
const results = [];

async function expectText(page, re, timeout = 8000) {
	await page.getByText(re).first().waitFor({ state: 'visible', timeout });
}

async function flow(name, app, opts, fn) {
	const base = CFG[app];
	const ctx = await newContext(browser, base, opts.storage ?? tourDismissed());
	const page = await ctx.newPage();
	const rec = attachRecorders(page, base);
	const r = { flow: name, app, live: opts.live ?? 'live API' };
	try {
		const note = await fn(page, base, ctx);
		r.status = 'pass';
		if (note) r.notes = note;
	} catch (e) {
		r.status = 'fail';
		r.notes = String(e.message || e).split('\n')[0];
		const f = path.join(shotDir, `${name}__${app}.png`);
		await page.screenshot({ path: f, fullPage: true }).catch(() => {});
		r.screenshot = f;
	}
	r.pageErrors = [...new Set(rec.pageErrors)];
	await ctx.close();
	results.push(r);
	console.log(r.status.toUpperCase(), name, app, r.notes ?? '');
}
const na = (name, app, why) => { results.push({ flow: name, app, status: 'n/a', notes: why }); console.log('N/A', name, app, why); };

async function uiLogin(page, base, email, password) {
	await page.goto(base + '/login');
	await page.getByPlaceholder('you@studio.com').fill(email);
	await page.getByPlaceholder('••••••••').fill(password);
	await page.getByRole('button', { name: /sign in/i }).click();
}

for (const app of ['old', 'new']) {
	// --- auth flows
	await flow('login-success', app, {}, async (page, base) => {
		await uiLogin(page, base, CFG.adminEmail, CFG.password);
		await page.waitForURL(/\/clips/, { timeout: 10000 });
		const tok = await page.evaluate(() => localStorage.getItem('ck:auth_token'));
		if (!tok) throw new Error('no token stored after login');
	});
	await flow('login-bad-password', app, {}, async (page, base) => {
		await uiLogin(page, base, CFG.adminEmail, 'wrong-password-x');
		await expectText(page, /invalid|incorrect|failed/i);
		if (!/\/login/.test(page.url())) throw new Error('left /login after bad password');
	});
	if (app === 'old') na('login-email-not-confirmed (mocked 401 code=email_not_confirmed)', app, 'N/A: old app has no auth v2 handling');
	else await flow('login-email-not-confirmed (mocked 401 code=email_not_confirmed)', app, { live: 'mocked API response; live API returns plain 401' }, async (page, base) => {
		await page.route('**/api/auth/login', (r) => r.fulfill({ status: 401, contentType: 'application/json', body: JSON.stringify({ code: 'email_not_confirmed', msg: 'Email not confirmed', email: 'parity-unconfirmed@example.com' }) }));
		await uiLogin(page, base, 'parity-unconfirmed@example.com', CFG.password);
		await page.waitForURL(/\/pending/, { timeout: 8000 });
	});
	if (app === 'old') na('login-banned (mocked 403 code=banned)', app, 'N/A: old app has no auth v2 handling');
	else await flow('login-banned (mocked 403 code=banned)', app, { live: 'mocked API response; live API does not enforce bans on login' }, async (page, base) => {
		await page.route('**/api/auth/login', (r) => r.fulfill({ status: 403, contentType: 'application/json', body: JSON.stringify({ code: 'banned', msg: 'User is banned' }) }));
		await uiLogin(page, base, 'parity-banned@example.com', CFG.password);
		await expectText(page, /suspended/i);
	});
	await flow('signup-without-invite', app, {}, async (page, base) => {
		await page.goto(base + '/signup');
		await page.getByPlaceholder('you@studio.com').fill(`parity-noinvite-${Date.now()}@example.com`);
		await page.getByPlaceholder('••••••••').fill(CFG.password);
		const name = page.getByPlaceholder('Your name');
		if (await name.count()) await name.fill('Parity NoInvite');
		const tos = page.locator('input[type=checkbox]').first();
		if (await tos.count()) await tos.check();
		await page.getByRole('button', { name: /sign up|create account|register/i }).first().click();
		if (app === 'old') {
			// Old app posts to /api/auth/register (open registration, admin approval), not /api/auth/signup.
			await page.waitForURL(/\/pending/, { timeout: 12000 });
			return 'old contract: /api/auth/register accepted, landed on /pending (EXPECTED difference)';
		}
		await expectText(page, /invite/i);
		return 'API rejected signup without invite; error shown in UI';
	});
	await flow('signup-with-invite', app, {}, async (page, base) => {
		const r = await fetch(`${CFG.api}/api/auth/invite/generate`, { method: 'POST', headers: { authorization: `Bearer ${adminLogin.access_token}`, 'content-type': 'application/json' }, body: '{}' });
		if (!r.ok) throw new Error(`invite generate: ${r.status}`);
		const inv = await r.json();
		const token = inv.token || inv.invite_token || inv.code;
		if (!token) throw new Error('no invite token in ' + JSON.stringify(inv).slice(0, 100));
		await page.goto(`${base}/signup?invite=${token}`);
		await page.getByPlaceholder('you@studio.com').fill(`parity-signup-${app}-${Date.now()}@example.com`);
		await page.getByPlaceholder('••••••••').fill(CFG.password);
		const name = page.getByPlaceholder('Your name');
		if (await name.count()) await name.fill('Parity Signup');
		const tos = page.locator('input[type=checkbox]').first();
		if (await tos.count()) await tos.check();
		await page.getByRole('button', { name: /sign up|create account|register/i }).first().click();
		await page.waitForURL(/\/(clips|pending)/, { timeout: 12000 });
		return `landed on ${new URL(page.url()).pathname}`;
	});

	// --- authenticated flows
	await flow('clips-list-to-detail', app, { storage: adminStore }, async (page, base) => {
		await page.goto(base + '/clips');
		await expectText(page, /parity-clip/);
		// Projects are expanded by default; the clip card is the second text match (project row is first).
		await page.getByText(/parity-clip/).last().click();
		await page.waitForURL(/\/clips\/parity-clip/, { timeout: 8000 });
		await expectText(page, /parity-clip/);
		await settle(page, 500);
		const body = await page.locator('body').innerText();
		if (!/RAW|frames?/i.test(body)) throw new Error('detail page shows no clip state/frames');
	});
	await flow('jobs-page', app, { storage: adminStore }, async (page, base) => {
		await page.goto(base + '/jobs');
		await expectText(page, /no running jobs|running|queued|history/i);
	});
	await flow('nodes-page', app, { storage: adminStore }, async (page, base) => {
		await page.goto(base + '/nodes');
		await expectText(page, /nodes?/i);
	});
	await flow('node-setup-page', app, { storage: adminStore }, async (page, base) => {
		await page.goto(base + '/nodes/setup');
		await settle(page, 500);
		const body = await page.locator('body').innerText();
		if (!/node/i.test(body) || !/docker|token|install|setup/i.test(body)) throw new Error('setup page missing node setup content');
	});
	await flow('orgs-list', app, { storage: adminStore }, async (page, base) => {
		await page.goto(base + '/orgs');
		await expectText(page, /parity-admin's workspace/);
	});
	for (const sub of ['', '/users', '/audit', '/system']) {
		await flow(`admin${sub || '-dashboard'}`, app, { storage: adminStore }, async (page, base) => {
			await page.goto(base + '/admin' + sub);
			await settle(page, 800);
			if (!new RegExp('/admin' + sub).test(page.url())) throw new Error(`redirected away to ${page.url()}`);
			const body = await page.locator('body').innerText();
			if (/access denied|forbidden|not authorized/i.test(body)) throw new Error('admin denied');
			if (body.trim().length < 50) throw new Error('page nearly empty');
			const errBox = await page.getByText(/failed to load|unexpected error|something went wrong/i).count();
			if (errBox) throw new Error('error state visible: ' + (await page.getByText(/failed to load|unexpected error|something went wrong/i).first().innerText()).slice(0, 80));
		});
	}
	await flow('admin-blocked-for-member', app, { storage: userStore }, async (page, base) => {
		await page.goto(base + '/admin/users');
		await settle(page, 800);
		const body = await page.locator('body').innerText();
		const redirected = !/\/admin\/users/.test(page.url());
		const denied = /access denied|forbidden|not authorized|admin only|platform admin/i.test(body);
		if (!redirected && !denied) throw new Error('member could view /admin/users');
		return redirected ? `redirected to ${new URL(page.url()).pathname}` : 'denied message shown';
	});
}

await browser.close();
fs.writeFileSync(path.join(out, 'flows.json'), JSON.stringify({ generated: new Date().toISOString(), results }, null, 2));
const names = [...new Set(results.map((r) => r.flow))];
const cell = (r) => (r ? `${r.status}${r.notes ? ` — ${r.notes}` : ''}` : 'n/a');
const md = ['# Critical-flow e2e results', '', '| flow | old | new |', '|---|---|---|'];
for (const n of names) md.push(`| ${n} | ${cell(results.find((r) => r.flow === n && r.app === 'old'))} | ${cell(results.find((r) => r.flow === n && r.app === 'new'))} |`);
fs.writeFileSync(path.join(out, 'flows.md'), md.join('\n') + '\n');
console.log('wrote', path.join(out, 'flows.md'));
