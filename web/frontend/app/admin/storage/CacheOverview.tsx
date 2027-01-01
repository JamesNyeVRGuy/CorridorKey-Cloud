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
import { Badge, Card, Hint, Row, Rows } from '@/components/page';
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
		<Card
			title="Preview cache"
			tone={warning.active ? 'warning' : undefined}
			action={warning.active && <Badge tone="orange">Overflow warning</Badge>}
		>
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
				<Rows>
					<Row
						label={
							<>
								<span className={`${styles.swatch} ${styles['seg-previews']}`} aria-hidden /> Previews
							</>
						}
					>
						{formatBytes(sizes.previews_bytes)} · {sizes.preview_files} files
					</Row>
					<Row
						label={
							<>
								<span className={`${styles.swatch} ${styles['seg-videos']}`} aria-hidden /> MP4s
							</>
						}
					>
						{formatBytes(sizes.videos_bytes)} · {sizes.video_files} files
					</Row>
					<Row label="Thumbnails (not capped)">
						{formatBytes(sizes.thumbnails_bytes)} · {sizes.thumbnail_files} files
					</Row>
				</Rows>
			)}
			<Hint>
				Expiry: {stats.ttl_days > 0 ? `${stats.ttl_days} days` : 'none'} · Cap: {stats.cap_gb} GB
				{stats.sizes_measured_at !== null && ` · Measured ${formatWhen(stats.sizes_measured_at)}`}
			</Hint>
		</Card>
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
				<Hint>No runs recorded.</Hint>
			)}
			<Hint>Next scheduled run (estimate): {next}</Hint>
		</div>
	);
}

export function LastRuns({ stats }: { stats: CacheStats }) {
	return (
		<Card title="Last runs">
			<LastRun title="Preview sweep" run={stats.last_runs.preview_cache_sweep} nextRunAt={stats.next_run_at} />
			<LastRun title="Clip retention" run={stats.last_runs.clip_retention} nextRunAt={stats.next_run_at} />
		</Card>
	);
}
