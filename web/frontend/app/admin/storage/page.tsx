'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { LoadError, LoadingState } from '@/components/AsyncState';
import { api } from '@/lib/api';
import { toast } from '@/lib/stores/toasts';
import type { CacheRun, CacheStats } from '@/lib/previewCache';
import { CacheActions } from './CacheActions';
import { CacheCard, LastRuns } from './CacheOverview';
import { RetentionCard } from './RetentionCard';
import { RunHistory } from './RunHistory';
import styles from './page.module.css';

/** How often to check whether someone else's run (or a scheduled one) has ended. */
const BUSY_REFRESH_MS = 5000;

export default function AdminStoragePage() {
	const [data, setData] = useState<{ stats: CacheStats; runs: CacheRun[] } | null>(null);
	const [loadError, setLoadError] = useState(false);
	const latest = useRef(0);

	const load = useCallback(async () => {
		const request = ++latest.current;
		const [stats, sweeps, retention] = await Promise.all([
			api.previewCache.stats(),
			api.previewCache.runs('preview_cache_sweep'),
			api.previewCache.runs('clip_retention'),
		]);
		// Drop responses that a newer load has overtaken.
		if (request === latest.current) setData({ stats, runs: [...sweeps.runs, ...retention.runs] });
	}, []);

	const initialLoad = useCallback(async () => {
		setLoadError(false);
		try {
			await load();
		} catch {
			setLoadError(true);
		}
	}, [load]);

	const refresh = useCallback(async () => {
		try {
			await load();
		} catch (e) {
			toast.error(`Could not refresh: ${e instanceof Error ? e.message : String(e)}`);
		}
	}, [load]);

	useEffect(() => {
		void initialLoad();
	}, [initialLoad]);

	const inProgress = data?.stats.in_progress ?? false;
	useEffect(() => {
		if (!inProgress) return;
		const timer = setInterval(async () => {
			try {
				const stats = await api.previewCache.stats();
				if (!stats.in_progress) await load();
			} catch {
				// Try again on the next tick.
			}
		}, BUSY_REFRESH_MS);
		return () => clearInterval(timer);
	}, [inProgress, load]);

	let content;
	if (data) {
		content = (
			<div className={styles.grid}>
				<CacheCard stats={data.stats} />
				<LastRuns stats={data.stats} />
				<CacheActions stats={data.stats} onChanged={refresh} />
				<RetentionCard />
				<RunHistory runs={data.runs} totals={data.stats.totals} />
			</div>
		);
	} else if (loadError) {
		content = (
			<LoadError
				title="Could not load storage status"
				message="The admin API did not respond. Check the connection and try again."
				onRetry={initialLoad}
			/>
		);
	} else {
		content = <LoadingState label="Loading storage status" />;
	}

	return (
		<>
			<title>Storage — Admin — CorridorKey</title>
			{content}
		</>
	);
}
