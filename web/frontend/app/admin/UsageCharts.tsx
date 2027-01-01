'use client';

import { useCallback, useEffect, useState } from 'react';
import { LoadError, LoadingState } from '@/components/AsyncState';
import { BarChart } from '@/components/charts/BarChart';
import { Card, CardGrid, Tabs } from '@/components/page';
import { adminFetch } from './adminFetch';
import { hours, type Usage } from './usage';

type UsageBucket = Usage['series'][number];
type Range = 'day' | 'month';
const COUNT: Record<Range, number> = { day: 30, month: 12 };

const date = (b: UsageBucket, options: Intl.DateTimeFormatOptions) =>
	new Date(`${b.start}T00:00:00Z`).toLocaleDateString(undefined, { timeZone: 'UTC', ...options });
const count = (n: number) => n.toLocaleString();

/** GPU hours, jobs and signups over time. */
export function UsageCharts() {
	const [range, setRange] = useState<Range>('day');
	const [data, setData] = useState<{ range: Range; series: UsageBucket[] } | null>(null);
	const [failed, setFailed] = useState(false);
	const [attempt, setAttempt] = useState(0);

	useEffect(() => {
		let cancelled = false;
		adminFetch(`/api/admin/usage?by=${range}&count=${COUNT[range]}`).then(
			(res) => {
				if (cancelled) return;
				setData({ range, series: res.series });
				setFailed(false);
			},
			() => !cancelled && setFailed(true),
		);
		return () => {
			cancelled = true;
		};
	}, [range, attempt]);

	const retry = useCallback(() => {
		setFailed(false);
		setAttempt((n) => n + 1);
	}, []);

	// Columns keep their old labels until the new range has loaded.
	const monthly = data?.range === 'month';
	const common = {
		data: data?.series ?? [],
		tick: (b: UsageBucket) => date(b, monthly ? { month: 'short' } : { month: 'short', day: 'numeric' }),
		name: (b: UsageBucket) =>
			date(b, monthly ? { month: 'long', year: 'numeric' } : { weekday: 'short', month: 'long', day: 'numeric' }),
	};

	return (
		<>
			<Tabs
				label="Time range"
				tabs={[
					{ value: 'day', label: 'Last 30 days' },
					{ value: 'month', label: 'Last 12 months' },
				]}
				value={range}
				onChange={setRange}
			/>
			{failed ? (
				<LoadError title="Could not load usage" message="The admin API did not respond." onRetry={retry} />
			) : !data ? (
				<LoadingState label="Loading usage" />
			) : (
				<div style={{ opacity: data.range === range ? 1 : 0.5, transition: 'opacity 0.15s' }}>
					<CardGrid>
						<Card title="GPU hours granted and used" hint="Granted is what the site gave away for free. Days are in UTC." wide>
							<BarChart
								{...common}
								label="GPU hours granted and used"
								series={[
									{ key: 'granted', label: 'Granted', color: '#338ced' },
									{ key: 'used', label: 'Used', color: '#e76624' },
								]}
								format={hours}
								details={(b) => [
									['Earned by nodes', hours(b.node)],
									['Active organizations', count(b.active_orgs)],
								]}
							/>
						</Card>
						<Card title="Where granted hours came from">
							<BarChart
								{...common}
								label="Granted GPU hours by source"
								stacked
								series={[
									{ key: 'monthly', label: 'Monthly credits', color: '#00a888' },
									{ key: 'starter', label: 'New accounts', color: '#d28e05' },
									{ key: 'admin', label: 'Given by admins', color: '#e24d8b' },
								]}
								format={hours}
							/>
						</Card>
						<Card title="GPU hours earned by nodes">
							<BarChart
								{...common}
								label="GPU hours earned by nodes"
								series={[{ key: 'node', label: 'Earned', color: '#0aac23' }]}
								format={hours}
							/>
						</Card>
						<Card title="Jobs">
							<BarChart
								{...common}
								label="Jobs finished and failed"
								stacked
								series={[
									{ key: 'jobs', label: 'Finished', color: '#9887ef' },
									{ key: 'failed_jobs', label: 'Failed', color: '#eb6263' },
								]}
								format={count}
								whole
								details={(b) => [['Lost to failed jobs', hours(b.failed)]]}
							/>
						</Card>
						<Card title="New accounts">
							<BarChart
								{...common}
								label="New accounts"
								series={[{ key: 'signups', label: 'Signups', color: '#0aac23' }]}
								format={count}
								whole
							/>
						</Card>
					</CardGrid>
				</div>
			)}
		</>
	);
}
