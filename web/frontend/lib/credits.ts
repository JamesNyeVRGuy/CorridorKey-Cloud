/** Format remaining GPU credit seconds as "4.0h left" or "45 min left". Returns null when there is no limit. */
export function formatCreditsLeft(seconds: number | null): string | null {
	if (seconds == null || !Number.isFinite(seconds)) return null;
	const clamped = Math.max(0, seconds);
	if (clamped < 3600) {
		return `${Math.floor(clamped / 60)} min left`;
	}
	return `${(clamped / 3600).toFixed(1)}h left`;
}
