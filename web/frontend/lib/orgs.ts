/** Format a deleted organization's purge timestamp (unix seconds) as "Clips are deleted on Jan 7". */
export function formatPurgeNotice(purgeAt: number, timeZone?: string): string {
	if (!Number.isFinite(purgeAt) || purgeAt <= 0) return 'Clips are deleted after 7 days';
	const date = new Date(purgeAt * 1000).toLocaleDateString('en-US', {
		month: 'short',
		day: 'numeric',
		...(timeZone ? { timeZone } : {}),
	});
	return `Clips are deleted on ${date}`;
}

/** Format the storage hint when deleted team organizations still count toward the quota. */
export function formatDeletedStorageHint(deletedGb: number | null | undefined): string | null {
	if (deletedGb == null || !Number.isFinite(deletedGb) || deletedGb <= 0) return null;
	const rounded = Number(deletedGb.toFixed(1));
	const value = rounded > 0 ? String(rounded) : '<0.1';
	return `Includes ${value} GB from deleted organizations`;
}
