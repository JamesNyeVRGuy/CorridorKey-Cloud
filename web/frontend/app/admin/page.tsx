'use client';

import { useEffect, useState } from 'react';
import { useRouter } from 'next/navigation';
import { adminFetch } from './adminFetch';
import { LoadError, LoadingState } from '@/components/AsyncState';
import styles from './page.module.css';

/* eslint-disable @typescript-eslint/no-explicit-any */

export default function AdminOverviewPage() {
	const router = useRouter();
	const [stats, setStats] = useState<any>(null);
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

	return (
		<>
			{/* Quick stats cards */}
			<div className={styles['stat-grid']}>
				<button className={styles['stat-card']} onClick={() => router.push('/admin/users')}>
					<span className={styles['stat-value']}>{pendingCount}</span>
					<span className={`${styles['stat-label']} mono`}>PENDING CONFIRMATION</span>
					{pendingCount > 0 && <span className={styles['stat-alert']}></span>}
				</button>
				<button className={styles['stat-card']} onClick={() => router.push('/admin/users')}>
					<span className={styles['stat-value']}>{userCount}</span>
					<span className={`${styles['stat-label']} mono`}>TOTAL USERS</span>
				</button>
				<div className={styles['stat-card']}>
					<span className={styles['stat-value']}>{orgCount}</span>
					<span className={`${styles['stat-label']} mono`}>ORGANIZATIONS</span>
				</div>
				<div className={styles['stat-card']}>
					<span className={styles['stat-value']}>
						{stats?.nodes?.online ?? 0}
						<span className={styles['stat-sub']}>/{stats?.nodes?.total ?? 0}</span>
					</span>
					<span className={`${styles['stat-label']} mono`}>NODES ONLINE</span>
				</div>
				<div className={styles['stat-card']}>
					<span className={styles['stat-value']}>{stats?.nodes?.gpus ?? 0}</span>
					<span className={`${styles['stat-label']} mono`}>TOTAL GPUs</span>
				</div>
				<button className={styles['stat-card']} onClick={() => router.push('/admin/system')}>
					<span className={`${styles['stat-value']} mono`} style={{ fontSize: 14 }}>
						{stats?.queue?.running ?? 0} run / {stats?.queue?.queued ?? 0} queue
					</span>
					<span className={`${styles['stat-label']} mono`}>JOB QUEUE</span>
				</button>
			</div>

			{/* Platform stats breakdown */}
			{stats && (
				<div className={styles['section-grid']}>
					<div className={styles['section-card']}>
						<h3 className={`${styles['section-title']} mono`}>USERS BY TIER</h3>
						<div className={styles['tier-list']}>
							{Object.entries(stats.users?.by_tier ?? {}).map(([tier, count]) => (
								<div className={styles['tier-row']} key={tier}>
									<span className={`${styles['tier-badge']} mono`} data-tier={tier}>
										{tier}
									</span>
									<span className={`${styles['tier-count']} mono`}>{String(count)}</span>
								</div>
							))}
						</div>
					</div>
					<div className={styles['section-card']}>
						<h3 className={`${styles['section-title']} mono`}>GPU CREDITS</h3>
						<div className={styles['credit-stats']}>
							<div className={styles['credit-row']}>
								<span className={styles['credit-label']}>Contributed</span>
								<span className={`${styles['credit-value']} mono`} style={{ color: 'var(--state-complete)' }}>
									{((stats.credits?.total_contributed ?? 0) / 3600).toFixed(1)}h
								</span>
							</div>
							<div className={styles['credit-row']}>
								<span className={styles['credit-label']}>Consumed</span>
								<span className={`${styles['credit-value']} mono`} style={{ color: 'var(--state-error)' }}>
									{((stats.credits?.total_consumed ?? 0) / 3600).toFixed(1)}h
								</span>
							</div>
						</div>
					</div>
					<div className={styles['section-card']}>
						<h3 className={`${styles['section-title']} mono`}>ORGANIZATIONS</h3>
						<div className={styles['tier-list']}>
							<div className={styles['tier-row']}>
								<span>Personal</span>
								<span className={`${styles['tier-count']} mono`}>{stats.orgs?.personal ?? 0}</span>
							</div>
							<div className={styles['tier-row']}>
								<span>Team</span>
								<span className={`${styles['tier-count']} mono`}>{stats.orgs?.team ?? 0}</span>
							</div>
						</div>
					</div>
				</div>
			)}
		</>
	);
}
