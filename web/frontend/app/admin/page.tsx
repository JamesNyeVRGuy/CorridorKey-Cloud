'use client';

import { useCallback, useEffect, useState } from 'react';
import { adminFetch } from './adminFetch';
import { LoadError, LoadingState } from '@/components/AsyncState';
import { Card, CardGrid, Row, Rows, Stat, Stats, TierBadge } from '@/components/page';
import { UsageCharts } from './UsageCharts';
import { hours, type Usage } from './usage';

/** GET /api/admin/stats */
interface PlatformStats {
	users: { total: number; by_tier: Record<string, number> };
	orgs: { total: number; personal: number; team: number };
	gpu: { total_contributed_hours: number; total_consumed_hours: number; balance_hours: number };
	jobs: { running: number; queued: number };
	nodes: { total: number; online: number; busy: number };
}

export default function AdminOverviewPage() {
	const [data, setData] = useState<{ stats: PlatformStats; usage: Usage } | null>(null);
	const [loadError, setLoadError] = useState(false);

	const load = useCallback(async () => {
		setLoadError(false);
		try {
			const [stats, usage] = await Promise.all([
				adminFetch('/api/admin/stats'),
				adminFetch('/api/admin/usage?by=month&count=1'),
			]);
			setData({ stats, usage });
		} catch {
			setLoadError(true);
		}
	}, []);

	useEffect(() => {
		void load();
	}, [load]);

	if (loadError) {
		return (
			<LoadError
				title="Could not load admin overview"
				message="The admin API did not respond. Check the connection and try again."
				onRetry={load}
			/>
		);
	}
	if (!data) return <LoadingState label="Loading admin overview" />;

	const { stats, usage } = data;
	const { this_month: month, last_month: last, monthly_grant: grant } = usage;
	const pending = stats.users.by_tier.pending ?? 0;

	return (
		<>
			<Stats>
				<Stat
					label="Granted this month"
					value={hours(month.granted)}
					detail={`Last month ${hours(last.granted)}`}
				/>
				<Stat
					label="Used this month"
					value={hours(month.used)}
					detail={`Last month ${hours(last.used)}`}
				/>
				<Stat
					label="Jobs running"
					value={stats.jobs.running}
					detail={`${stats.jobs.queued} queued`}
					href="/jobs"
				/>
				<Stat
					label="Nodes online"
					value={stats.nodes.online}
					of={`of ${stats.nodes.total}`}
					detail={`${stats.nodes.busy} busy`}
					href="/nodes"
				/>
				<Stat
					label="Users"
					value={stats.users.total}
					detail={`${usage.series[0].signups} new this month${pending ? `, ${pending} unconfirmed` : ''}`}
					href="/admin/users"
				/>
			</Stats>

			<UsageCharts />

			<CardGrid columns={3}>
				<Card title="Monthly credits" hint="Given once a month to every confirmed account that isn't banned.">
					<Rows>
						<Row label="Accounts">{grant.accounts.toLocaleString()}</Row>
						<Row label="Each">{hours(grant.hours_each)}</Row>
						<Row label="Total per month">{hours(grant.hours_total)}</Row>
					</Rows>
				</Card>
				<Card title="Credits since launch" hint="Free and earned hours together.">
					<Rows>
						<Row label="Added">{hours(stats.gpu.total_contributed_hours)}</Row>
						<Row label="Used">{hours(stats.gpu.total_consumed_hours)}</Row>
						<Row label="Balance">{hours(stats.gpu.balance_hours)}</Row>
					</Rows>
				</Card>
				<Card title="Accounts" hint={`${stats.orgs.personal} personal and ${stats.orgs.team} team organizations.`}>
					<Rows>
						{Object.entries(stats.users.by_tier)
							.filter(([, n]) => n > 0)
							.map(([tier, n]) => (
								<Row key={tier} label={<TierBadge tier={tier} />}>
									{n}
								</Row>
							))}
					</Rows>
				</Card>
			</CardGrid>
		</>
	);
}
