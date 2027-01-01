'use client';

import { useEffect, useState } from 'react';
import { adminFetch } from './adminFetch';
import { LoadError, LoadingState } from '@/components/AsyncState';
import { Card, CardGrid, Row, Rows, Stat, Stats, TierBadge } from '@/components/page';

/** GET /api/admin/stats */
interface PlatformStats {
	users: { total: number; by_tier: Record<string, number> };
	orgs: { total: number; personal: number; team: number };
	gpu: { total_contributed_hours: number; total_consumed_hours: number };
	jobs: { running: number; queued: number };
	nodes: { total: number; online: number; busy: number };
}

export default function AdminOverviewPage() {
	const [stats, setStats] = useState<PlatformStats | null>(null);
	const [pendingCount, setPendingCount] = useState(0);
	const [userCount, setUserCount] = useState(0);
	const [orgCount, setOrgCount] = useState(0);
	const [loading, setLoading] = useState(true);
	const [loadError, setLoadError] = useState(false);
	const [loadAttempt, setLoadAttempt] = useState(0);

	useEffect(() => {
		let cancelled = false;
		setLoading(true);
		setLoadError(false);
		(async () => {
			try {
				// /api/admin/users is paginated
				// (CRKY-179) and return {users, total, limit, offset}. We want
				// the real count, not the size of the first page, so read total.
				// /api/admin/stats already walks every user server-side for the
				// by-tier breakdown, so we prefer its numbers when present and
				// fall back to the paginated total only if stats is missing.
				const [statsRes, usersRes, pendingRes, orgsRes] = await Promise.all([
					adminFetch('/api/admin/stats'),
					adminFetch('/api/admin/users?limit=1'),
					adminFetch('/api/admin/users/overview'),
					adminFetch('/api/admin/orgs'),
				]);
				if (cancelled) return;
				setStats(statsRes);
				setUserCount(statsRes?.users?.total ?? pendingRes?.counts?.total ?? usersRes.total ?? usersRes.users?.length ?? 0);
				setPendingCount(pendingRes?.counts?.pending ?? 0);
				setOrgCount(statsRes?.orgs?.total ?? orgsRes.orgs?.length ?? 0);
			} catch {
				if (!cancelled) setLoadError(true);
			} finally {
				if (!cancelled) setLoading(false);
			}
		})();
		return () => { cancelled = true; };
	}, [loadAttempt]);

	if (loading) {
		return <LoadingState label="Loading admin overview" />;
	}

	if (loadError) {
		return (
			<LoadError
				title="Could not load admin overview"
				message="The admin API did not respond. Check the connection and try again."
				onRetry={() => setLoadAttempt((n) => n + 1)}
			/>
		);
	}

	const running = stats?.jobs.running ?? 0;
	const queued = stats?.jobs.queued ?? 0;

	return (
		<>
			<Stats>
				<Stat label="Users" value={userCount} href="/admin/users" />
				<Stat
					label="Pending confirmation"
					value={pendingCount}
					tone={pendingCount > 0 ? 'attention' : undefined}
					href="/admin/users"
				/>
				<Stat label="Organizations" value={orgCount} />
				<Stat label="Nodes online" value={stats?.nodes.online ?? 0} of={`of ${stats?.nodes.total ?? 0}`} href="/nodes" />
				<Stat label="Nodes busy" value={stats?.nodes.busy ?? 0} href="/nodes" />
				<Stat label="Jobs running" value={running} of={`+ ${queued} queued`} href="/jobs" />
			</Stats>

			{stats && (
				<CardGrid columns={3}>
					<Card title="Users by tier">
						<Rows>
							{Object.entries(stats.users.by_tier).map(([tier, count]) => (
								<Row key={tier} label={<TierBadge tier={tier} />}>
									{count}
								</Row>
							))}
						</Rows>
					</Card>
					<Card title="GPU credits">
						<Rows>
							<Row label="Contributed">{stats.gpu.total_contributed_hours.toFixed(1)}h</Row>
							<Row label="Consumed">{stats.gpu.total_consumed_hours.toFixed(1)}h</Row>
						</Rows>
					</Card>
					<Card title="Organizations">
						<Rows>
							<Row label="Personal">{stats.orgs.personal}</Row>
							<Row label="Team">{stats.orgs.team}</Row>
						</Rows>
					</Card>
				</CardGrid>
			)}
		</>
	);
}
