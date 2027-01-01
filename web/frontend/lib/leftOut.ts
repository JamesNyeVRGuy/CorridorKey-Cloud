const MAX_NAMES = 3;

function clips(count: number): string {
	return count === 1 ? '1 clip' : `${count} clips`;
}

/** Message for a submission that ran out of credits partway, or null if nothing was left out. */
export function leftOutMessage(batch: { queued: unknown[]; left_out: { clip_name: string }[] }): string | null {
	const left = batch.left_out.length;
	if (left === 0) return null;
	const names = batch.left_out.slice(0, MAX_NAMES).map((c) => c.clip_name);
	if (left > MAX_NAMES) names.push(`and ${left - MAX_NAMES} more`);
	const verb = left === 1 ? 'was' : 'were';
	return `Queued ${clips(batch.queued.length)}. ${clips(left)} ${verb} left out: not enough GPU hours (${names.join(', ')}).`;
}
