const MAX_NAMES = 3;

function clips(count: number): string {
	return count === 1 ? '1 clip' : `${count} clips`;
}

/** Message for a submission that hit a limit partway, or null if nothing was left out. */
export function leftOutMessage(batch: { queued: unknown[]; left_out: { clip_name: string; reason: string }[] }): string | null {
	const left = batch.left_out.length;
	if (left === 0) return null;
	const names = batch.left_out.slice(0, MAX_NAMES).map((c) => c.clip_name);
	if (left > MAX_NAMES) names.push(`and ${left - MAX_NAMES} more`);
	return `Queued ${clips(batch.queued.length)}. ${clips(left)} left out (${names.join(', ')}): ${batch.left_out[0].reason}`;
}
