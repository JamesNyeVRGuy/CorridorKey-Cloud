// Must match FRAME_EXTS in backend/frame_numbers.py.
export const VIDEO_EXTS = ['.mp4', '.mov', '.avi', '.mkv', '.mxf', '.webm', '.m4v'];
export const IMAGE_EXTS = ['.png', '.jpg', '.jpeg', '.exr'];
const UNSUPPORTED_IMAGE_EXTS = ['.tif', '.tiff', '.bmp', '.dpx', '.cin', '.tga', '.psd', '.webp', '.gif', '.heic', '.jp2', '.hdr'];

export const FRAME_FORMATS_HINT = 'Image frames can be PNG, JPG or EXR.';

const endsWithAny = (name: string, exts: string[]) => exts.some((ext) => name.toLowerCase().endsWith(ext));

export const isVideo = (name: string) => endsWithAny(name, VIDEO_EXTS);
export const isImage = (name: string) => !name.startsWith('.') && endsWithAny(name, IMAGE_EXTS);
export const isZip = (name: string) => name.toLowerCase().endsWith('.zip');

export const UPLOAD_ACCEPT = [...VIDEO_EXTS, '.zip', ...IMAGE_EXTS].join(',');

/** Message for a selection holding images that can't be keyed, or null. */
export function unsupportedImagesMessage(names: string[]): string | null {
	const bad = names.filter((name) => !name.startsWith('.') && endsWithAny(name, UNSUPPORTED_IMAGE_EXTS));
	if (bad.length === 0) return null;
	const shown = bad.slice(0, 5).join(', ') + (bad.length > 5 ? ` and ${bad.length - 5} more` : '');
	return `These files can't be keyed: ${shown}. ${FRAME_FORMATS_HINT}`;
}
