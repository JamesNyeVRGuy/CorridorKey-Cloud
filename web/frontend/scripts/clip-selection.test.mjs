import assert from 'node:assert/strict';
import test from 'node:test';
import { projectClips, tickedClips } from '../lib/clipSelection.ts';

const clip = (root_path, name = 'a') => ({ name, root_path });
const project = (clips, folders = []) => ({ clips, folders: folders.map((c) => ({ name: 'f', clips: c })) });

test('delete all covers loose and folder clips, folder clips first', () => {
	const p = project([clip('/p/clips/a')], [[clip('/p/folders/f/b', 'b')], [clip('/p/folders/g/c', 'c')]]);
	assert.deepEqual(projectClips(p).map((c) => c.root_path), ['/p/folders/f/b', '/p/folders/g/c', '/p/clips/a']);
});

test('a ticked clip does not tick a same-named clip elsewhere', () => {
	const projects = [project([clip('/p/clips/a')]), project([], [[clip('/q/folders/f/a')]])];
	assert.deepEqual(tickedClips(projects, new Set(['/q/folders/f/a'])), [clip('/q/folders/f/a')]);
	assert.deepEqual(tickedClips(projects, new Set(['/gone'])), []);
});
