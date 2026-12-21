// Guided-tour anchoring check: on each page, walk every tour step ("GOT IT") and
// compare the titles shown with the steps expected for that page. Jobs and nodes
// data are mocked so every step has something to anchor to.
// Usage: node tour.mjs [new|old]   (default new)
import fs from 'node:fs';
import path from 'node:path';
import { CFG, ensureDir, apiLogin, sessionToStorage, launch, newContext, settle } from './lib.mjs';

const app = process.argv[2] || 'new';
const base = CFG[app];
const login = await apiLogin(CFG.adminEmail);
const storage = {
	...sessionToStorage(login),
	// nav steps are dismissed so each page only shows its own steps
	'ck:tour': JSON.stringify(['nav-clips', 'nav-jobs', 'nav-nodes', 'nav-settings']),
};

const now = Date.now() / 1000;
const job = (id, over) => ({ id, job_type: 'inference', clip_name: 'parity-clip', status: 'running', current_frame: 3, total_frames: 10, error_message: null, claimed_by: 'local', started_at: now - 30, completed_at: 0, duration_seconds: 30, fps: 1, priority: 0, shard_group: null, shard_index: 0, shard_total: 1, queue_position: null, estimated_wait_seconds: null, ...over });
const jobs = {
	current: null,
	running: [job('j1', {}), job('s1', { shard_group: 'g1', shard_index: 0, shard_total: 2 }), job('s2', { shard_group: 'g1', shard_index: 1, shard_total: 2 })],
	queued: [job('q1', { status: 'queued', queue_position: 1, estimated_wait_seconds: 120, started_at: 0 })],
	history: [],
};
const farm = [{ node_id: 'n1', name: 'parity-node', host: 'h', gpus: [{ index: 0, name: 'GPU', vram_total_gb: 12, vram_free_gb: 6 }], gpu_name: 'GPU', vram_total_gb: 12, vram_free_gb: 6, status: 'online', current_job_id: null, last_heartbeat: now, capabilities: [], shared_storage: null, paused: false, schedule: { enabled: false }, accepted_types: [], org_id: null, visibility: 'private', can_manage: true, reputation: { score: 80 }, cpu_stats: {} }];

const PAGES = [
	['/clips', ['UPLOAD']],
	['/clips/parity-clip', ['FRAME VIEWER', 'CLIP STATE', 'INFERENCE SETTINGS', 'OUTPUT PASSES', 'RUN PIPELINE', 'INDIVIDUAL STEPS', 'GPU COST ESTIMATE']],
	['/jobs', ['JOB DASHBOARD', 'JOB PROGRESS', 'SHARDED JOBS', 'CANCEL & MANAGE']],
	['/nodes', ['RENDER FARM', 'SETUP GUIDE', 'LOCAL GPU', 'REPUTATION SCORE']],
	['/settings', ['DEFAULT SETTINGS']],
];

const browser = await launch();
const results = [];
for (const [route, expected] of PAGES) {
	const ctx = await newContext(browser, base, storage);
	await ctx.route('**/api/jobs', (r) => (r.request().method() === 'GET' ? r.fulfill({ json: jobs }) : r.continue()));
	await ctx.route('**/api/farm', (r) => (r.request().method() === 'GET' ? r.fulfill({ json: farm }) : r.continue()));
	const page = await ctx.newPage();
	await page.setViewportSize({ width: 1280, height: 1800 });
	await page.goto(base + route);
	await settle(page, 2500);
	const seen = [];
	for (let i = 0; i < 12; i++) {
		const title = page.locator('[class*="tour-title"]').first();
		if (!(await title.isVisible().catch(() => false))) {
			await page.waitForTimeout(1500);
			if (!(await title.isVisible().catch(() => false))) break;
		}
		seen.push((await title.innerText()).trim());
		await page.evaluate(() => [...document.querySelectorAll('button')].find((b) => /got it/i.test(b.textContent || ''))?.click());
		await page.waitForTimeout(300);
	}
	const missing = expected.filter((t) => !seen.includes(t));
	const extra = seen.filter((t) => !expected.includes(t));
	if (route === '/jobs') {
		// QUEUE POSITION only anchors on the Queue tab (same as the old app): check the attribute is present there.
		await page.getByRole('button', { name: /queue/i }).first().click().catch(() => {});
		await page.waitForTimeout(400);
		const ok = (await page.locator('[data-tour~="jobs-queue"]').count()) > 0;
		console.log(ok ? 'ok  ' : 'FAIL', '/jobs queue tab: [data-tour~="jobs-queue"] present');
		if (!ok) expected.push('QUEUE POSITION');
	}
	results.push({ route, expected, seen, missing, extra, ok: !missing.length });
	console.log(missing.length ? 'FAIL' : 'ok  ', route, 'seen:', seen.join(' | '), missing.length ? `MISSING: ${missing.join(', ')}` : '');
	await ctx.close();
}
await browser.close();
const out = ensureDir(CFG.out);
fs.writeFileSync(path.join(out, `tour-${app}.json`), JSON.stringify(results, null, 2));
process.exitCode = 0;
