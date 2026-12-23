/** Types and pure helpers for the admin preview cache page. Times are epoch seconds. */

export type CacheJob = 'preview_cache_sweep' | 'clip_retention';
export type ClearMode = 'sweep_now' | 'clear_previews' | 'clear_all';

export interface CacheSizes {
	previews_bytes: number;
	preview_files: number;
	thumbnails_bytes: number;
	thumbnail_files: number;
	videos_bytes: number;
	video_files: number;
}

export interface CacheRun {
	id: string;
	job: CacheJob;
	trigger: 'scheduled' | 'manual';
	mode: ClearMode | null;
	started_at: number;
	finished_at: number;
	duration_seconds: number;
	expired: number;
	cap_evicted: number;
	orphan: number;
	cleared: number;
	retention_deleted: number;
	bytes_freed: number;
	error: string | null;
}

export interface CacheTotals {
	runs: number;
	errors: number;
	expired: number;
	cap_evicted: number;
	orphan: number;
	cleared: number;
	retention_deleted: number;
	bytes_freed: number;
}

export interface CacheStats {
	cap_gb: number;
	cap_bytes: number | null;
	ttl_days: number;
	sizes: CacheSizes | null;
	sizes_measured_at: number | null;
	capped_bytes: number | null;
	percent_used: number | null;
	last_runs: Record<CacheJob, CacheRun | null>;
	next_run_at: number | null;
	in_progress: boolean;
	totals: Record<'24h' | '7d', CacheTotals>;
	warning: {
		active: boolean;
		reasons: string[];
		cap_eviction_runs: number;
		window_runs: number;
	};
}

export const POLL_INTERVAL_MS = 2000;
export const POLL_TIMEOUT_MS = 120_000;

export const EVICTION_REASONS = [
	{ key: 'cap_evicted', label: 'Over cap' },
	{ key: 'expired', label: 'Expired' },
	{ key: 'orphan', label: 'Orphan MP4' },
	{ key: 'retention_deleted', label: 'Retention' },
	{ key: 'cleared', label: 'Cleared' },
] as const;

export function warningMessages(warning: CacheStats['warning']): string[] {
	return warning.reasons.map((reason) => {
		if (reason === 'frequent_cap_evictions') {
			return `The size cap removed previews in ${warning.cap_eviction_runs} of the last ${warning.window_runs} sweeps. The cap is probably too small.`;
		}
		if (reason === 'near_cap_after_sweep') {
			return 'The cache was still over 90% of the cap after the last sweep.';
		}
		return `Cache warning: ${reason}`;
	});
}

export function removedCount(run: CacheRun): number {
	return EVICTION_REASONS.reduce((sum, { key }) => sum + run[key], 0);
}

export function runTitle(run: CacheRun): string {
	if (run.job === 'clip_retention') return 'Clip retention';
	if (run.mode === 'clear_previews') return 'Clear previews';
	if (run.mode === 'clear_all') return 'Clear everything';
	return 'Sweep';
}

/** One-line result, e.g. "Removed 3: 2 over cap, 1 expired". */
export function removalSummary(run: CacheRun): string {
	const parts = EVICTION_REASONS.filter(({ key }) => run[key] > 0).map(({ key, label }) => {
		if (key === 'retention_deleted') return `${run[key]} by retention`;
		return `${run[key]} ${label === 'Orphan MP4' ? 'orphan MP4' : label.toLowerCase()}`;
	});
	return parts.length ? `Removed ${removedCount(run)}: ${parts.join(', ')}` : 'Nothing removed';
}

/** Merge both jobs' runs that started within the window, newest first. */
export function runsInWindow(runs: CacheRun[], windowSeconds: number, now: number): CacheRun[] {
	return runs
		.filter((run) => run.started_at >= now - windowSeconds)
		.sort((a, b) => b.started_at - a.started_at);
}

/** Usage bar segment widths in percent of the cap, never adding up to more than 100. */
export function usageSegments(sizes: CacheSizes, capBytes: number): { previews: number; videos: number } {
	const total = Math.max(capBytes, sizes.previews_bytes + sizes.videos_bytes);
	if (total <= 0) return { previews: 0, videos: 0 };
	return {
		previews: (sizes.previews_bytes / total) * 100,
		videos: (sizes.videos_bytes / total) * 100,
	};
}

/** Bytes a clear would free according to the last measurement, or null if never measured. */
export function clearableBytes(sizes: CacheSizes | null, mode: ClearMode): number | null {
	if (!sizes) return null;
	const capped = sizes.previews_bytes + sizes.videos_bytes;
	return mode === 'clear_all' ? capped + sizes.thumbnails_bytes : capped;
}

function parseInRange(text: string, min: number, max: number): number | null {
	if (text.trim() === '') return null;
	const value = Number(text);
	return Number.isFinite(value) && value >= min && value <= max ? value : null;
}

/** Same ranges as the server. */
export function validatePolicy(capText: string, ttlText: string) {
	const capGb = parseInRange(capText, 1, 10000);
	const ttlDays = parseInRange(ttlText, 0, 365);
	return {
		capGb,
		ttlDays,
		capError: capGb === null ? 'Enter a cap from 1 to 10000 GB.' : null,
		ttlError: ttlDays === null ? 'Enter 0 to 365 days (0 = no expiry).' : null,
	};
}

export function formatRunDuration(seconds: number): string {
	if (seconds < 1) return '<1s';
	if (seconds < 60) return `${Math.round(seconds)}s`;
	const total = Math.round(seconds);
	return `${Math.floor(total / 60)}m ${total % 60}s`;
}

/** "5m ago" / "in 12m" relative to `now`. */
export function formatRelative(ts: number, now: number): string {
	const diff = ts - now;
	const abs = Math.abs(diff);
	if (abs < 60) return diff > 0 ? 'in under a minute' : 'just now';
	let text: string;
	if (abs < 3600) text = `${Math.floor(abs / 60)}m`;
	else if (abs < 86400) text = `${Math.floor(abs / 3600)}h`;
	else text = `${Math.floor(abs / 86400)}d`;
	return diff > 0 ? `in ${text}` : `${text} ago`;
}
