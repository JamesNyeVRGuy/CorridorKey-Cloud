// Contrast check for the colour tokens in app/globals.css (WCAG 2.x).
import { readFileSync } from 'node:fs';
const css = readFileSync(new URL('../app/globals.css', import.meta.url), 'utf8');
const root = css.slice(css.indexOf(':root'), css.indexOf('}', css.indexOf(':root')));
const tok = {};
for (const m of root.matchAll(/--([\w-]+):\s*(#[0-9a-fA-F]{6})\b/g)) tok[m[1]] = m[2];
const lum = (h) => {
	const c = [1, 3, 5].map((i) => parseInt(h.slice(i, i + 2), 16) / 255).map((v) => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
	return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
};
const ratio = (a, b) => {
	const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p);
	return (x + 0.05) / (y + 0.05);
};
const surfaces = ['surface-0', 'surface-1', 'surface-2', 'surface-3', 'surface-4'];
const text = ['text-primary', 'text-secondary', 'text-tertiary', 'state-raw', 'state-ready', 'state-complete', 'state-error', 'state-extracting', 'state-masked', 'state-running', 'state-queued', 'state-cancelled', 'accent', 'secondary'];
let fail = 0;
for (const t of text) {
	const row = surfaces.map((s) => ratio(tok[t], tok[s]));
	const bad = row.some((r) => r < 4.5);
	if (bad) fail++;
	console.log(`${bad ? 'FAIL' : 'ok  '} ${t.padEnd(18)} ${tok[t]}  ${row.map((r) => r.toFixed(2)).join(' / ')}`);
}
for (const t of ['border-control']) if (tok[t]) {
	const row = surfaces.map((s) => ratio(tok[t], tok[s]));
	const bad = row.some((r) => r < 3);
	if (bad) fail++;
	console.log(`${bad ? 'FAIL' : 'ok  '} ${t.padEnd(18)} ${tok[t]}  ${row.map((r) => r.toFixed(2)).join(' / ')} (>=3 UI)`);
}
process.exit(fail ? 1 : 0);
