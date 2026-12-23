export const UPLOAD_PASS_LABELS: Record<string, string> = {
	fg: 'FG',
	matte: 'Matte',
	comp: 'Comp',
	processed: 'Processed',
	alpha: 'Alpha',
};

export function formatBytes(bytes: number): string {
	if (!Number.isFinite(bytes) || bytes <= 0) return '0 B';
	if (bytes < 1024) return `${Math.round(bytes)} B`;
	const kb = bytes / 1024;
	if (kb < 1024) return `${Math.round(kb)} KB`;
	const mb = kb / 1024;
	if (mb < 1024) return `${mb >= 10 ? Math.round(mb) : mb.toFixed(1)} MB`;
	const gb = mb / 1024;
	return `${gb.toFixed(gb >= 10 ? 1 : 2)} GB`;
}

export function formatUploadPassLabel(uploadPass?: string | null): string {
	if (!uploadPass) return 'Uploading';
	return `Uploading ${UPLOAD_PASS_LABELS[uploadPass] ?? uploadPass}`;
}
