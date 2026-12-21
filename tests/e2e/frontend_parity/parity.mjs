// Old (SvelteKit) vs new (Next.js) route-by-route parity capture + diff report.
import fs from 'node:fs';
import path from 'node:path';
import { PNG } from 'pngjs';
import pixelmatch from 'pixelmatch';
import { CFG, APPS, ensureDir, apiLogin, sessionToStorage, tourDismissed, launch, newContext, attachRecorders, settle, extract } from './lib.mjs';

const PIXEL_TOLERANCE = Number(process.env.PARITY_PIXEL_TOLERANCE || 0.1); // pixelmatch per-pixel colour threshold
const VISUAL_OK = Number(process.env.PARITY_VISUAL_OK || 0.03); // <= 3% differing pixels counts as visually equal

// Differences here follow the auth contract and UI wave changes by design.
const EXPECTED = {
	'/': 'new navigation drawer, shared contrast tokens and control sizing',
	'/privacy': 'shared contrast tokens and control sizing',
	'/terms': 'shared contrast tokens and control sizing',
	'/status': 'shared contrast tokens and control sizing',
	'/profile': 'shared contrast tokens and control sizing',
	'/settings': 'shared contrast tokens and control sizing',
	'/clips': 'shared contrast tokens, clip list controls and layout sizing',
	'/clips/': 'clip detail controls and shared contrast sizing',
	'/jobs': 'jobs controls and shared contrast sizing',
	'/nodes': 'nodes controls and shared contrast sizing',
	'/nodes/setup': 'shared contrast tokens and control sizing',
	'/orgs': 'shared contrast tokens and control sizing',
	'/orgs/': 'shared contrast tokens and control sizing',
	'/admin/users': 'admin users overview and shared contrast/control sizing',
	'/admin/audit': 'audit actions request, shared async states and control sizing',
	'/admin/system': 'shared contrast tokens and control sizing',
	'/login': 'auth v2 contract (email_not_confirmed / banned handling)',
	'/signup': 'auth v2 contract (open signup, email confirmation)',
	'/pending': 'auth v2 contract (pending = unconfirmed email)',
	'/auth/confirm': 'auth v2 contract (new route, no old equivalent)',
	'/admin/users': 'admin users page is now a user overview',
	'/admin/audit': 'paginated actor lookup across /api/admin/users and /api/admin/users/pending',
	'/admin': 'admin overview reads /api/admin/users/overview (pending confirmation instead of pending approval)',
	'/does-not-exist': 'new styled not-found page (old app rendered a blank shell)',
};

const adminLogin = await apiLogin(CFG.adminEmail);
const adminStorage = { ...sessionToStorage(adminLogin), ...tourDismissed() };
const clips = await (await fetch(`${CFG.api}/api/clips`, { headers: { authorization: `Bearer ${adminLogin.access_token}` } })).json();
const orgs = await (await fetch(`${CFG.api}/api/orgs`, { headers: { authorization: `Bearer ${adminLogin.access_token}` } })).json();
const clipName = clips.clips?.[0]?.name || 'parity-missing-clip';
const orgId = orgs.orgs?.[0]?.org_id || 'parity-missing-org';

const ROUTES = [
	'/', '/login', '/signup', '/pending', '/auth/confirm', '/privacy', '/terms', '/status',
	'/profile', '/settings', '/clips', `/clips/${clipName}`, '/jobs', '/nodes', '/nodes/setup',
	'/orgs', `/orgs/${orgId}`, '/admin', '/admin/users', '/admin/audit', '/admin/system',
	'/does-not-exist',
];
const STATES = { anon: tourDismissed(), admin: adminStorage };

const slug = (r) => (r === '/' ? 'root' : r.replace(/^\//, '').replace(/[^\w]+/g, '_'));
const out = ensureDir(CFG.out);
const shots = ensureDir(path.join(out, 'screenshots'));
const diffs = ensureDir(path.join(out, 'diffs'));

const browser = await launch();
const results = [];

for (const [state, storage] of Object.entries(STATES)) {
	for (const route of ROUTES) {
		const entry = { route, state, apps: {} };
		for (const app of APPS) {
			const base = CFG[app];
			const ctx = await newContext(browser, base, storage);
			const page = await ctx.newPage();
			const rec = attachRecorders(page, base);
			let status = null;
			try {
				const resp = await page.goto(base + route, { waitUntil: 'domcontentloaded', timeout: 30000 });
				status = resp?.status() ?? null;
				await settle(page);
				const info = await extract(page);
				const file = path.join(shots, `${state}__${slug(route)}__${app}.png`);
				await page.screenshot({ path: file, fullPage: true, animations: 'disabled' });
				entry.apps[app] = {
					status, finalPath: new URL(page.url()).pathname, ...info,
					api: [...rec.api].sort(),
					consoleErrors: [...new Set(rec.consoleErrors)], pageErrors: [...new Set(rec.pageErrors)],
					failedRequests: [...new Set(rec.failed)], screenshot: file,
				};
			} catch (e) {
				entry.apps[app] = { error: String(e.message || e), status };
			}
			await ctx.close();
		}
		results.push(entry);
		console.log(`${state} ${route}`);
	}
}
await browser.close();

function readPng(f) { return PNG.sync.read(fs.readFileSync(f)); }
function padded(img, w, h) {
	const o = new PNG({ width: w, height: h });
	o.data.fill(255);
	PNG.bitblt(img, o, 0, 0, img.width, img.height, 0, 0);
	return o;
}
const setDiff = (a, b) => ({ onlyOld: a.filter((x) => !b.includes(x)), onlyNew: b.filter((x) => !a.includes(x)) });

for (const e of results) {
	const o = e.apps.old, n = e.apps.new;
	if (o.error || n.error) { e.verdict = 'error'; continue; }
	const a = readPng(o.screenshot), b = readPng(n.screenshot);
	const w = Math.max(a.width, b.width), h = Math.max(a.height, b.height);
	const A = padded(a, w, h), B = padded(b, w, h), D = new PNG({ width: w, height: h });
	const nd = pixelmatch(A.data, B.data, D.data, w, h, { threshold: PIXEL_TOLERANCE });
	const diffFile = path.join(diffs, `${e.state}__${slug(e.route)}.png`);
	fs.writeFileSync(diffFile, PNG.sync.write(D));
	const d = {
		status: o.status === n.status ? null : { old: o.status, new: n.status },
		finalPath: o.finalPath === n.finalPath ? null : { old: o.finalPath, new: n.finalPath },
		title: o.title === n.title ? null : { old: o.title, new: n.title },
		headings: setDiff(o.headings, n.headings),
		nav: setDiff(o.landmarks.nav, n.landmarks.nav),
		buttons: setDiff(o.landmarks.buttons, n.landmarks.buttons),
		labels: setDiff(o.landmarks.labels, n.landmarks.labels),
		placeholders: setDiff(o.landmarks.placeholders, n.landmarks.placeholders),
		tableHeaders: setDiff(o.landmarks.tableHeaders, n.landmarks.tableHeaders),
		api: setDiff(o.api, n.api),
		consoleErrors: setDiff(o.consoleErrors.concat(o.pageErrors), n.consoleErrors.concat(n.pageErrors)),
		visual: { pixels: nd, total: w * h, ratio: +(nd / (w * h)).toFixed(4), sizeOld: [a.width, a.height], sizeNew: [b.width, b.height], diffImage: diffFile },
	};
	const empty = (s) => !s.onlyOld.length && !s.onlyNew.length;
	const structural = [d.status, d.finalPath, d.title].some(Boolean) || !(empty(d.headings) && empty(d.api) && empty(d.consoleErrors));
	const minor = !(empty(d.nav) && empty(d.buttons) && empty(d.labels) && empty(d.placeholders) && empty(d.tableHeaders)) || d.visual.ratio > VISUAL_OK;
	e.diff = d;
	const expected = EXPECTED[e.route.replace(/\/[^/]+$/, (m) => m)] || EXPECTED[e.route];
	e.verdict = !structural && !minor ? 'match' : expected ? 'expected-diff' : structural ? 'diff' : 'minor-diff';
	if (expected && e.verdict === 'expected-diff') e.expectedReason = expected;
}

fs.writeFileSync(path.join(out, 'parity.json'), JSON.stringify({ generated: new Date().toISOString(), config: { ...CFG, password: undefined }, results }, null, 2));

const lines = ['# Frontend parity: old (SvelteKit) vs new (Next.js)', '', `Generated ${new Date().toISOString()}. Pixel tolerance ${PIXEL_TOLERANCE}, visual-equal threshold ${VISUAL_OK * 100}%.`, '',
	'Verdicts: `match`, `minor-diff` (landmark or visual only), `diff` (title/heading/API/console/status differ, needs triage), `expected-diff` (by design), `error`.', '',
	'| state | route | verdict | status old/new | title | headings Δ | API Δ | console Δ | visual Δ |', '|---|---|---|---|---|---|---|---|---|'];
const n = (s) => (s ? s.onlyOld.length + s.onlyNew.length : 0);
for (const e of results) {
	const d = e.diff;
	if (!d) { lines.push(`| ${e.state} | ${e.route} | error | | | | | | |`); continue; }
	lines.push(`| ${e.state} | \`${e.route}\` | ${e.verdict} | ${e.apps.old.status}/${e.apps.new.status} | ${d.title ? 'differs' : 'same'} | ${n(d.headings)} | ${n(d.api)} | ${n(d.consoleErrors)} | ${(d.visual.ratio * 100).toFixed(1)}% |`);
}
lines.push('', '## Details', '');
for (const e of results) {
	const d = e.diff;
	if (!d || e.verdict === 'match') continue;
	lines.push(`### ${e.state} \`${e.route}\` — ${e.verdict}${e.expectedReason ? ` (${e.expectedReason})` : ''}`, '');
	if (d.status) lines.push(`- status: old ${d.status.old}, new ${d.status.new}`);
	if (d.finalPath) lines.push(`- final path: old \`${d.finalPath.old}\`, new \`${d.finalPath.new}\``);
	if (d.title) lines.push(`- title: old "${d.title.old}", new "${d.title.new}"`);
	for (const k of ['headings', 'nav', 'buttons', 'labels', 'placeholders', 'tableHeaders', 'api', 'consoleErrors']) {
		if (d[k].onlyOld.length) lines.push(`- ${k} only in old: ${d[k].onlyOld.map((x) => '`' + x + '`').join(', ')}`);
		if (d[k].onlyNew.length) lines.push(`- ${k} only in new: ${d[k].onlyNew.map((x) => '`' + x + '`').join(', ')}`);
	}
	lines.push(`- visual: ${(d.visual.ratio * 100).toFixed(1)}% pixels differ (old ${d.visual.sizeOld.join('x')}, new ${d.visual.sizeNew.join('x')})`);
	lines.push(`- screenshots: old \`${e.apps.old.screenshot}\`, new \`${e.apps.new.screenshot}\`, diff \`${d.visual.diffImage}\``, '');
}
fs.writeFileSync(path.join(out, 'parity.md'), lines.join('\n'));
const tally = {};
for (const e of results) tally[e.verdict] = (tally[e.verdict] || 0) + 1;
console.log('verdicts', tally, '->', path.join(out, 'parity.md'));
