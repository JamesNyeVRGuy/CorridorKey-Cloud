'use client';

import { useState } from 'react';
import { Button } from '@/components/ui/button';
import { formatBytes } from '@/lib/uploadProgress';
import {
	EVICTION_REASONS,
	removedCount,
	runTitle,
	runsInWindow,
	type CacheRun,
	type CacheStats,
} from '@/lib/previewCache';
import styles from './page.module.css';

const WINDOWS = { '24h': 86400, '7d': 7 * 86400 } as const;

export function RunHistory({ runs, totals }: { runs: CacheRun[]; totals: CacheStats['totals'] }) {
	const [range, setRange] = useState<keyof typeof WINDOWS>('24h');
	const rows = runsInWindow(runs, WINDOWS[range], Date.now() / 1000);
	const total = totals[range];
	const bars = rows.filter((run) => removedCount(run) > 0).reverse();
	const peak = Math.max(1, ...bars.map(removedCount));
	const summary = `${total.runs} runs, ${total.errors} with errors, ${formatBytes(total.bytes_freed)} freed`;
	const byReason = EVICTION_REASONS.map(({ key, label }) => `${label} ${total[key]}`).join(' · ');

	return (
		<section className={`${styles.card} ${styles.wide}`} aria-labelledby="history-heading">
			<div className={styles['card-header']}>
				<h2 id="history-heading" className={`${styles.title} mono`}>HISTORY</h2>
				<div role="group" aria-label="History range" className={styles.toggle}>
					{(Object.keys(WINDOWS) as (keyof typeof WINDOWS)[]).map((key) => (
						<Button
							key={key}
							variant={range === key ? 'secondary' : 'ghost'}
							aria-pressed={range === key}
							onClick={() => setRange(key)}
						>
							{key}
						</Button>
					))}
				</div>
			</div>
			<p>{summary}</p>
			<p className={styles.muted}>Removed: {byReason}</p>
			{bars.length > 0 && (
				<>
					<div
						className={styles.chart}
						style={{ gap: bars.length > 80 ? 0 : 2 }}
						role="img"
						aria-label={`Items removed per run, oldest first, last ${range}. ${byReason}. Details in the table below.`}
					>
						{bars.map((run) => (
							<div
								key={run.id}
								className={styles.column}
								title={`${new Date(run.started_at * 1000).toLocaleString()}: ${removedCount(run)} removed`}
							>
								{EVICTION_REASONS.map(({ key }) => (
									<span key={key} data-reason={key} style={{ height: `${(run[key] / peak) * 100}%` }} />
								))}
							</div>
						))}
					</div>
					<ul className={styles.legend} aria-hidden>
						{EVICTION_REASONS.map(({ key, label }) => (
							<li key={key}>
								<span className={styles.swatch} data-reason={key} />
								{label}
							</li>
						))}
					</ul>
				</>
			)}
			{rows.length === 0 ? (
				<p className={styles.muted}>No runs in the last {range}.</p>
			) : (
				<div className={styles['table-wrap']} tabIndex={0} role="region" aria-label="Run history table">
					<table className={styles.table}>
						<thead>
							<tr>
								<th scope="col">Started</th>
								<th scope="col">Job</th>
								{EVICTION_REASONS.map(({ key, label }) => (
									<th scope="col" key={key}>{label}</th>
								))}
								<th scope="col">Freed</th>
								<th scope="col">Error</th>
							</tr>
						</thead>
						<tbody>
							{rows.map((run) => (
								<tr key={run.id} className={run.error ? styles['row-error'] : undefined}>
									<td>{new Date(run.started_at * 1000).toLocaleString()}</td>
									<td>{runTitle(run)}{run.trigger === 'manual' && ' (manual)'}</td>
									{EVICTION_REASONS.map(({ key }) => (
										<td key={key}>{run[key]}</td>
									))}
									<td>{formatBytes(run.bytes_freed)}</td>
									<td className={styles.error}>{run.error}</td>
								</tr>
							))}
						</tbody>
					</table>
				</div>
			)}
		</section>
	);
}
