// Fails when a route that used to be prerendered now renders on every request.
// Run after `next build`. `--update` rewrites the baseline.
import { readFileSync, writeFileSync } from 'node:fs';

const manifestUrl = new URL('../.next/prerender-manifest.json', import.meta.url);
const baselineUrl = new URL('./static-routes.baseline.json', import.meta.url);

const manifest = JSON.parse(readFileSync(manifestUrl, 'utf8'));
// `routes` holds pages built ahead of time, `dynamicRoutes` pages cached on
// first request. Next's internal /_* entries are not ours to count.
const current = [...Object.keys(manifest.routes), ...Object.keys(manifest.dynamicRoutes)]
	.filter((route) => !route.startsWith('/_'))
	.sort();

if (process.argv.includes('--update')) {
	writeFileSync(baselineUrl, `${JSON.stringify(current, null, '\t')}\n`);
	console.log(`Baseline updated: ${current.length} static routes.`);
} else {
	const baseline = JSON.parse(readFileSync(baselineUrl, 'utf8'));
	const missing = baseline.filter((route) => !current.includes(route));
	if (missing.length > 0) {
		console.error(
			`Static route check failed: ${current.length} static routes, baseline ${baseline.length}.\n` +
				`No longer static:\n${missing.map((route) => `  ${route}`).join('\n')}\n` +
				'These would render on every request and bypass the CDN. Look for cookies(), headers(), ' +
				'searchParams or `dynamic`/`revalidate` exports in the page or its layouts.\n' +
				'If the change is intended, run: node scripts/check-static-routes.mjs --update',
		);
		process.exit(1);
	}
	console.log(`Static route check passed: ${current.length} static routes, baseline ${baseline.length}.`);
}
