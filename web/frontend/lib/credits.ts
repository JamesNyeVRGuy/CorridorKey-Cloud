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
