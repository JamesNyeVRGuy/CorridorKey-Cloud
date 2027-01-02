export type RetentionDeletes = 'outputs' | 'clip';

export interface ClipRetention {
	deletes: RetentionDeletes;
	/** Unix timestamp in seconds. */
	delete_at: number;
}

export interface RetentionPolicy {
	deletes: RetentionDeletes;
	days: number;
}

export interface RetentionNotice {
	text: string;
	/** True when 3 days or less remain (or already past due). */
	urgent: boolean;
}

export interface RetentionTextInput {
	retention?: ClipRetention | null;
	hasOutputs?: boolean;
	policy?: RetentionPolicy | null;
	/** Current time in unix seconds. */
	now: number;
	/** Optional BCP 47 locale tag for formatting dates. */
	locale?: string;
	/** Optional IANA time zone (defaults to the runtime time zone). */
	timeZone?: string;
}

export interface RetentionText {
	notice: RetentionNotice | null;
	badge: string | null;
	policyHint: string | null;
}

function isValidDeletes(value: unknown): value is RetentionDeletes {
	return value === 'outputs' || value === 'clip';
}

function calendarParts(unixSeconds: number, timeZone?: string): { year: number; month: number; day: number } {
	const parts = new Intl.DateTimeFormat('en-US', {
		year: 'numeric',
		month: 'numeric',
		day: 'numeric',
		...(timeZone ? { timeZone } : {}),
	}).formatToParts(new Date(unixSeconds * 1000));
	const get = (type: string) => Number(parts.find((p) => p.type === type)?.value ?? 0);
	return { year: get('year'), month: get('month'), day: get('day') };
}

function utcDayNumber(parts: { year: number; month: number; day: number }): number {
	return Math.floor(Date.UTC(parts.year, parts.month - 1, parts.day) / 86400000);
}

function formatDate(unixSeconds: number, includeYear: boolean, locale?: string, timeZone?: string): string {
	return new Intl.DateTimeFormat(locale, {
		month: 'short',
		day: 'numeric',
		...(includeYear ? { year: 'numeric' } : {}),
		...(timeZone ? { timeZone } : {}),
	}).format(new Date(unixSeconds * 1000));
}

/** Build clip retention notice, urgent list badge, and upload policy hint from server settings. */
export function getRetentionText({
	retention,
	hasOutputs = false,
	policy,
	now,
	locale,
	timeZone,
}: RetentionTextInput): RetentionText {
	let notice: RetentionNotice | null = null;
	let badge: string | null = null;

	if (
		retention &&
		isValidDeletes(retention.deletes) &&
		Number.isFinite(retention.delete_at) &&
		Number.isFinite(now)
	) {
		const nowParts = calendarParts(now, timeZone);
		const targetParts = calendarParts(retention.delete_at, timeZone);
		const daysLeft = utcDayNumber(targetParts) - utcDayNumber(nowParts);
		const isPast = retention.delete_at <= now || daysLeft < 0;
		const urgent = isPast || daysLeft <= 3;

		if (urgent) {
			const when = isPast
				? 'soon'
				: daysLeft === 0
					? 'today'
					: daysLeft === 1
						? 'tomorrow'
						: `in ${daysLeft} days`;
			const downloadTail = hasOutputs
				? retention.deletes === 'outputs'
					? isPast
						? ' Download them now.'
						: ' Download them before then.'
					: isPast
						? ' Download the results now.'
						: ' Download the results before then.'
				: '';
			const text =
				retention.deletes === 'outputs'
					? hasOutputs
						? `Keyed results are deleted ${when}.${downloadTail} Your source clip stays.`
						: `Keyed results are deleted ${when}.`
					: `This clip and its results are deleted ${when}.${downloadTail}`;
			notice = { text, urgent: true };
			if (retention.deletes === 'clip' || hasOutputs) {
				badge = `Deletes ${when}`;
			}
		} else {
			const includeYear = targetParts.year !== nowParts.year;
			const dateLabel = formatDate(retention.delete_at, includeYear, locale, timeZone);
			const text =
				retention.deletes === 'outputs'
					? hasOutputs
						? `Keyed results are deleted on ${dateLabel}. Your source clip stays.`
						: `Keyed results are kept until ${dateLabel}.`
					: `This clip and its results are deleted on ${dateLabel}.`;
			notice = { text, urgent: false };
		}
	}

	let policyHint: string | null = null;
	if (policy && isValidDeletes(policy.deletes) && Number.isFinite(policy.days) && policy.days >= 0) {
		const days = Math.floor(policy.days);
		const after = days === 0 ? 'soon after' : days === 1 ? '1 day after' : `${days} days after`;
		policyHint =
			policy.deletes === 'outputs'
				? `Keyed results are deleted ${after} the last keying. Your source clips stay.`
				: `Clips are deleted ${after} upload or the last keying, whichever is later.`;
	}

	return { notice, badge, policyHint };
}
