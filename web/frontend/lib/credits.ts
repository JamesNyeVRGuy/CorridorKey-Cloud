/** Format remaining GPU credit seconds as "4.0h left" or "45 min left". Returns null when there is no limit. */
export function formatCreditsLeft(seconds: number | null): string | null {
	if (seconds == null || !Number.isFinite(seconds)) return null;
	const clamped = Math.max(0, seconds);
	if (clamped < 3600) {
		return `${Math.floor(clamped / 60)} min left`;
	}
	return `${(clamped / 3600).toFixed(1)}h left`;
}

/** Format the confirmation message after granting or removing GPU hours. */
export function formatGrantResult(hours: number, availableSeconds: number | null): string {
	const leftText = formatCreditsLeft(availableSeconds) ?? 'No limit';
	const action = hours < 0 ? `${Math.abs(hours)}h removed` : `+${hours}h granted`;
	return `${action}. ${leftText}.`;
}

/** Number of frames covered by an optional inclusive 0-based range, or null if invalid or empty. */
export function countSelectedFrames(
	frameStart: number | null | undefined,
	frameEnd: number | null | undefined,
	frameCount: number,
): number | null {
	if (!Number.isFinite(frameCount) || frameCount <= 0) return null;
	const ranged = frameStart != null || frameEnd != null;
	if (!ranged) return frameCount;
	const start = frameStart ?? 0;
	const end = frameEnd ?? frameCount - 1;
	if (start < 0 || end >= frameCount || start > end) return null;
	return end - start + 1;
}

/** Scale a GPU-minute quote to the selected frame count using exact seconds when available. */
export function scaleEstimateMinutes(
	quotedMinutes: number,
	quotedFrames: number,
	selectedFrames: number,
	quotedSeconds?: number | null,
): number | null {
	if (
		!Number.isFinite(quotedFrames) ||
		quotedFrames <= 0 ||
		!Number.isFinite(selectedFrames) ||
		selectedFrames <= 0
	) {
		return null;
	}
	if (quotedSeconds != null && Number.isFinite(quotedSeconds) && quotedSeconds >= 0) {
		const scaledSeconds =
			selectedFrames === quotedFrames ? quotedSeconds : (quotedSeconds / quotedFrames) * selectedFrames;
		return scaledSeconds / 60;
	}
	if (!Number.isFinite(quotedMinutes) || quotedMinutes < 0) {
		return null;
	}
	if (selectedFrames === quotedFrames) return quotedMinutes;
	return (quotedMinutes / quotedFrames) * selectedFrames;
}
