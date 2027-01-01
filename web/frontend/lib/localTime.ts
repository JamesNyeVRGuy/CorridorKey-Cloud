/** Times from a datetime-local input carry no zone. The server stores UTC. */

/** Convert a datetime-local value in the browser's time zone to UTC, or null when empty. */
export function localInputToUtc(value: string): string | null {
	const date = new Date(value);
	return value && !Number.isNaN(date.getTime()) ? date.toISOString() : null;
}

/** Convert a stored time to a datetime-local value. A time without a zone is UTC, as on the server. */
export function utcToLocalInput(value: string | null | undefined): string {
	if (!value) return '';
	const date = new Date(/(Z|[+-]\d\d:?\d\d)$/i.test(value) ? value : `${value}Z`);
	if (Number.isNaN(date.getTime())) return '';
	const pad = (n: number) => String(n).padStart(2, '0');
	return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
}
