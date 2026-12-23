const RAW_FILE_BASE = `${process.env.NEXT_PUBLIC_CKWEB_FILE_BASE ?? ''}`.trim();

export function getFileTransferBase(): string {
	if (typeof window === 'undefined') return '';
	if (!RAW_FILE_BASE) return '';
	const withScheme = /^https?:\/\//i.test(RAW_FILE_BASE)
		? RAW_FILE_BASE
		: `${window.location.protocol}//${RAW_FILE_BASE}`;
	return withScheme.replace(/\/+$/, '');
}
