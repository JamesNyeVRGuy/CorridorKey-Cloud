import assert from 'node:assert/strict';
import test from 'node:test';
import { isImage, unsupportedImagesMessage, UPLOAD_ACCEPT } from '../app/clips/uploadFormats.ts';

test('the picker offers only formats that can be keyed', () => {
	for (const ext of ['.tif', '.tiff', '.bmp', '.dpx']) assert.ok(!UPLOAD_ACCEPT.split(',').includes(ext), ext);
	for (const ext of ['.png', '.jpg', '.jpeg', '.exr', '.mp4', '.zip']) assert.ok(UPLOAD_ACCEPT.split(',').includes(ext), ext);
});

test('unsupported images are named, not dropped', () => {
	const message = unsupportedImagesMessage(['a.png', 'b.TIF', 'c.dpx']);
	assert.match(message, /b\.TIF, c\.dpx/);
	assert.match(message, /PNG, JPG or EXR/);
});

test('hidden files and sidecars pass through quietly', () => {
	assert.equal(unsupportedImagesMessage(['.DS_Store', '._a.tif', 'Thumbs.db', 'a.exr']), null);
	assert.equal(isImage('._a.png'), false);
});
