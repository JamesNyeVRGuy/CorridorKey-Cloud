import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const playwrightPath = process.argv[2];
if (!playwrightPath) {
	throw new Error('Usage: node scripts/overflow-check.mjs <path-to-playwright-package>');
}
const { chromium } = require(playwrightPath);
const base = process.env.OVERFLOW_BASE_URL || 'http://localhost:3300';
const widths = [320, 375, 414, 768, 1280];
const publicRoutes = ['/', '/login', '/signup', '/pending', '/auth/confirm', '/privacy', '/terms', '/status', '/does-not-exist'];
const authenticatedRoutes = [
	'/clips', '/jobs', '/nodes', '/nodes/setup', '/orgs', '/profile', '/settings',
	'/admin', '/admin/users', '/admin/audit', '/admin/system',
];
const email = process.env.OVERFLOW_EMAIL;
const password = process.env.OVERFLOW_PASSWORD;
const failures = [];
const browser = await chromium.launch();

async function measure(page, route, width, state) {
	await page.setViewportSize({ width, height: 900 });
	await page.goto(new URL(route, base).href, { waitUntil: 'domcontentloaded' });
	if (/^\/clips\/[^/]+$/.test(route)) {
		await page.waitForFunction(() => {
			const viewport = document.querySelector('[class*=viewer-viewport]');
			if (!viewport) return false;
			const frame = [...viewport.querySelectorAll('img')].find((image) => image.alt.startsWith('Frame '));
			return frame ? frame.complete && frame.naturalWidth > 0 : Boolean(viewport.querySelector('[class*=overlay], [class*=not-ready-overlay]'));
		}, null, { timeout: 10000 });
	}
	await page.waitForTimeout(150);
	const result = await page.evaluate(() => {
		const vw = window.innerWidth;
		const offenders = [];
		for (const el of document.querySelectorAll('body *')) {
			const rect = el.getBoundingClientRect();
			if (rect.width > 0 && rect.right > vw + 1 && getComputedStyle(el).visibility !== 'hidden') {
				let clipped = false;
				for (let parent = el.parentElement; parent && parent !== document.body; parent = parent.parentElement) {
					const style = getComputedStyle(parent);
					if (!['auto', 'scroll', 'hidden', 'clip'].includes(style.overflowX)) continue;
					const clip = parent.getBoundingClientRect();
					if (rect.right > clip.right + 1 && clip.right <= vw + 1) { clipped = true; break; }
				}
				if (clipped) continue;
				const className = typeof el.className === 'string' ? el.className.trim().split(/\s+/)[0] : '';
				offenders.push({
					tag: `${el.tagName.toLowerCase()}${className ? `.${className}` : ''}`,
					left: Math.round(rect.left),
					right: Math.round(rect.right),
					width: Math.round(rect.width),
				});
			}
		}
		const controls = [...document.querySelectorAll('[class*=viewer-bar], [class*=transport], [class*=tools]')];
		const clippedControls = controls.flatMap((group) => {
			const style = getComputedStyle(group);
			const rect = group.getBoundingClientRect();
			const details = { clientWidth: group.clientWidth, scrollWidth: group.scrollWidth, overflowX: style.overflowX };
			const scrolling = group.scrollWidth > group.clientWidth + 1 || ['auto', 'scroll'].includes(style.overflowX);
			const outOfBounds = [...group.querySelectorAll('button, a')].some((el) => {
				const control = el.getBoundingClientRect();
				return control.left < rect.left - 1 || control.right > rect.right + 1;
			});
			return scrolling || outOfBounds ? [details] : [];
		});
		return { viewport: vw, bodyWidth: document.body.scrollWidth, offenders, clippedControls };
	});
	const failed = result.bodyWidth > width + 1 || result.offenders.length > 0 || result.clippedControls.length > 0;
	console.log(`${state} ${route} ${width}px ${failed ? 'OVERFLOW' : 'ok'} body=${result.bodyWidth} offenders=${JSON.stringify(result.offenders.slice(0, 8))} clippedControls=${JSON.stringify(result.clippedControls)}`);
	if (failed) failures.push({ state, route, width, bodyWidth: result.bodyWidth, offenders: result.offenders });
}

try {
	const publicPage = await browser.newPage({ viewport: { width: 375, height: 900 } });
	for (const route of publicRoutes) for (const width of widths) await measure(publicPage, route, width, 'public');
	await publicPage.close();

	if (!email || !password) {
		console.warn('Skipping authenticated routes: set OVERFLOW_EMAIL and OVERFLOW_PASSWORD.');
	} else {
		const context = await browser.newContext({ viewport: { width: 375, height: 900 } });
		const page = await context.newPage();
		await page.goto(new URL('/login', base).href, { waitUntil: 'domcontentloaded' });
		await page.getByPlaceholder('you@studio.com').fill(email);
		await page.locator('input[type="password"]').fill(password);
		await page.getByRole('button', { name: 'Sign In' }).click();
		await page.waitForURL(/\/clips(?:\?|$)/, { timeout: 15000, waitUntil: 'domcontentloaded' });
		const details = await page.evaluate(async () => {
			const token = localStorage.getItem('ck:auth_token');
			const headers = token ? { authorization: `Bearer ${token}` } : {};
			const [clips, orgs] = await Promise.all([
				fetch('/api/clips', { headers }).then((res) => res.json()).catch(() => ({})),
				fetch('/api/orgs', { headers }).then((res) => res.json()).catch(() => ({})),
			]);
			return { clip: clips.clips?.[0]?.name, org: orgs.orgs?.[0]?.org_id };
		});
		const detailRoutes = [`/clips/${encodeURIComponent(details.clip || 'overflow-check-missing-clip')}`, `/orgs/${encodeURIComponent(details.org || 'overflow-check-missing-org')}`];
		for (const route of [...authenticatedRoutes, ...detailRoutes]) for (const width of widths) await measure(page, route, width, 'authenticated');
		await context.close();
	}
} finally {
	await browser.close();
}
if (failures.length) {
	console.error(`${failures.length} overflow checks failed.`);
	process.exitCode = 1;
} else {
	console.log('No horizontal overflow detected in checked routes.');
}
