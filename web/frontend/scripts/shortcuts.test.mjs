import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const read = (path) => readFileSync(new URL(`../${path}`, import.meta.url), 'utf8');

test('settings and the ? overlay list the zoom keys the viewer uses', () => {
	const viewer = read('components/FrameViewer.tsx');
	assert.match(viewer, /case '0': case '1': [^\n]*RESET_VIEW/);
	assert.match(viewer, /case '2': [^\n]*zoom: 2 /);
	assert.match(viewer, /case '4': [^\n]*zoom: 4 /);
	assert.match(read('app/settings/page.tsx'), /\['1 2 4', 'Zoom fit \/ 200% \/ 400%'\]/);
	assert.match(read('components/KeyboardHelp.tsx'), /keys: '1 2 4', desc: 'Zoom fit \/ 200% \/ 400%'/);
});
