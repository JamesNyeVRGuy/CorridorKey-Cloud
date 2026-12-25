import { formatBytes } from '@/lib/uploadProgress';
import {
	formatRelative,
	formatRunDuration,
	removalSummary,
	runTitle,
	usageSegments,
	warningMessages,
	type CacheRun,
	type CacheStats,
} from '@/lib/previewCache';
import styles from './page.module.css';

export function formatWhen(ts: number): string {
	return `${new Date(ts * 1000).toLocaleString()} (${formatRelative(ts, Date.now() / 1000)})`;
}

export function CacheCard({ stats }: { stats: CacheStats }) {
	const { sizes, cap_bytes: capBytes, capped_bytes: capped, warning } = stats;
	const segments = sizes && capBytes ? usageSegments(sizes, capBytes) : null;
	const usage =
		capped === null
			? 'Not measured yet. Run a sweep to measure the cache.'
			: `${formatBytes(capped)} of ${capBytes ? formatBytes(capBytes) : 'no limit'}${
					stats.percent_used === null ? '' : ` (${stats.percent_used}%)`
				}`;

	return (
		<section className={`${styles.card}${warning.active ? ` ${styles.alert}` : ''}`} aria-labelledby="cache-heading">
			<div className={styles['card-header']}>
				<h2 id="cache-heading" className={`${styles.title} mono`}>PREVIEW CACHE</h2>
				{warning.active && <span className={`${styles.badge} mono`}>OVERFLOW WARNING</span>}
			</div>
			{warning.active && (
				<ul className={styles.warnings}>
					{warningMessages(warning).map((message) => (
						<li key={message}>{message}</li>
					))}
				</ul>
			)}
			<p className={styles.usage}>{usage}</p>
			{segments && (
				<div className={styles.bar} role="img" aria-label={`Cache usage against the cap: ${usage}`}>
					<span className={styles['seg-previews']} style={{ width: `${segments.previews}%` }} />
					<span className={styles['seg-videos']} style={{ width: `${segments.videos}%` }} />
				</div>
			)}
			{sizes && (
				<dl className={styles.facts}>
					<div>
						<dt><span className={`${styles.swatch} ${styles['seg-previews']}`} aria-hidden />Previews</dt>
						<dd>{formatBytes(sizes.previews_bytes)} · {sizes.preview_files} files</dd>
					</div>
					<div>
						<dt><span className={`${styles.swatch} ${styles['seg-videos']}`} aria-hidden />MP4s</dt>
						<dd>{formatBytes(sizes.videos_bytes)} · {sizes.video_files} files</dd>
					</div>
					<div>
						<dt>Thumbnails (not capped)</dt>
						<dd>{formatBytes(sizes.thumbnails_bytes)} · {sizes.thumbnail_files} files</dd>
					</div>
				</dl>
			)}
			<p className={styles.muted}>
				Expiry: {stats.ttl_days > 0 ? `${stats.ttl_days} days` : 'none'} · Cap: {stats.cap_gb} GB
				{stats.sizes_measured_at !== null && ` · Measured ${formatWhen(stats.sizes_measured_at)}`}
			</p>
		</section>
	);
}

function LastRun({ title, run, nextRunAt }: { title: string; run: CacheRun | null; nextRunAt: number | null }) {
	const next =
		nextRunAt === null ? 'unknown' : nextRunAt <= Date.now() / 1000 ? 'due now' : formatWhen(nextRunAt);
	return (
		<div className={styles.run}>
			<h3 className={styles.subtitle}>{title}</h3>
			{run ? (
				<>
					<p>
						{formatWhen(run.finished_at)} · {run.trigger}
						{run.trigger === 'manual' && ` (${runTitle(run)})`} · took {formatRunDuration(run.duration_seconds)}
					</p>
					<p>
						{removalSummary(run)} · {formatBytes(run.bytes_freed)} freed
					</p>
					{run.error && <p className={styles.error}>Failed: {run.error}</p>}
				</>
			) : (
				<p className={styles.muted}>No runs recorded.</p>
			)}
			<p className={styles.muted}>Next scheduled run (estimate): {next}</p>
		</div>
	);
}

export function LastRuns({ stats }: { stats: CacheStats }) {
	return (
		<section className={styles.card} aria-labelledby="runs-heading">
			<h2 id="runs-heading" className={`${styles.title} mono`}>LAST RUNS</h2>
			<LastRun title="Preview sweep" run={stats.last_runs.preview_cache_sweep} nextRunAt={stats.next_run_at} />
			<LastRun title="Clip retention" run={stats.last_runs.clip_retention} nextRunAt={stats.next_run_at} />
		</section>
	);
}
