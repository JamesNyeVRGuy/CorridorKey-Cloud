'use client';

import Link from 'next/link';
import { useCallback, useEffect, useState, useSyncExternalStore } from 'react';
import { LoadError, LoadingState } from '@/components/AsyncState';
import { getStoredUser } from '@/lib/auth';
import { loadUserOrgs } from '@/lib/stores/orgs';
import styles from './page.module.css';

interface OrgInfo {
	org_id: string;
	name: string;
	owner_id: string;
	personal: boolean;
	created_at: number;
}

interface OrgCredits {
	balance_seconds: number;
}

interface OrgStorage {
	used_gb: number;
	quota_gb: number;
	percent_used: number;
}

interface OrgMembers {
	members?: { user_id: string }[];
}

const subscribeNoop = () => () => {};
const getUserIdSnapshot = () => getStoredUser()?.id ?? '';
const getUserIdServerSnapshot = () => '';

async function authFetch<T>(path: string, opts?: RequestInit): Promise<T> {
	const token = localStorage.getItem('ck:auth_token');
	const headers: Record<string, string> = { 'Content-Type': 'application/json' };
	if (token) headers['Authorization'] = `Bearer ${token}`;
	const res = await fetch(path, { ...opts, headers });
	if (!res.ok) {
		throw new Error(
			((await res.json().catch(() => ({}))) as { detail?: string }).detail || res.statusText,
		);
	}
	return res.json() as Promise<T>;
}

export default function OrgsPage() {
	const [orgs, setOrgs] = useState<OrgInfo[]>([]);
	const [loading, setLoading] = useState(true);
	const [error, setError] = useState<string | null>(null);
	const [newOrgName, setNewOrgName] = useState('');
	const [creating, setCreating] = useState(false);
	const [createError, setCreateError] = useState('');
	const [orgCredits, setOrgCredits] = useState<Map<string, OrgCredits>>(new Map());
	const [orgStorage, setOrgStorage] = useState<Map<string, OrgStorage>>(new Map());
	const [orgMembers, setOrgMembers] = useState<Map<string, number>>(new Map());

	const userId = useSyncExternalStore(subscribeNoop, getUserIdSnapshot, getUserIdServerSnapshot);

	const loadOrgs = useCallback(async () => {
		setError(null);
		try {
			const res = await authFetch<{ orgs: OrgInfo[] }>('/api/orgs');
			const list = res.orgs;
			setOrgs(list);
			for (const org of list) {
				authFetch<OrgCredits>(`/api/orgs/${org.org_id}/credits`)
					.then((c) => setOrgCredits((prev) => new Map(prev).set(org.org_id, c)))
					.catch(() => {});
				authFetch<OrgStorage>(`/api/orgs/${org.org_id}/storage`)
					.then((s) => setOrgStorage((prev) => new Map(prev).set(org.org_id, s)))
					.catch(() => {});
				authFetch<OrgMembers>(`/api/orgs/${org.org_id}/members`)
					.then((m) =>
						setOrgMembers((prev) =>
							new Map(prev).set(org.org_id, m.members?.length ?? 0),
						),
					)
					.catch(() => {});
			}
		} catch (e) {
			setError(e instanceof Error ? e.message : 'Failed to load organizations');
		}
	}, []);

	const createOrg = async () => {
		if (!newOrgName.trim()) return;
		setCreating(true);
		setCreateError('');
		try {
			await authFetch('/api/orgs', {
				method: 'POST',
				body: JSON.stringify({ name: newOrgName.trim() }),
			});
			setNewOrgName('');
			await loadOrgs();
			void loadUserOrgs();
		} catch (e) {
			setCreateError(e instanceof Error ? e.message : 'Failed');
		} finally {
			setCreating(false);
		}
	};

	const isOwner = (org: OrgInfo): boolean => org.owner_id === userId;

	useEffect(() => {
		document.title = 'Organizations — CorridorKey';
	}, []);

	useEffect(() => {
		void (async () => {
			try {
				await loadOrgs();
			} finally {
				setLoading(false);
			}
		})();
	}, [loadOrgs]);

	return (
		<div className={styles.page}>
			<div className={styles['page-header']}>
				<h1 className={styles['page-title']}>Organizations</h1>
			</div>

			<div className={styles['create-bar']}>
				<input
					type="text"
					className={`${styles.input} mono`}
					value={newOrgName}
					onChange={(e) => setNewOrgName(e.target.value)}
					placeholder="New organization name..."
				/>
				<button
					type="button"
					className={`${styles['btn-primary']} mono`}
					onClick={() => void createOrg()}
					disabled={creating || !newOrgName.trim()}
				>
					{creating ? 'Creating...' : '+ Create'}
				</button>
				{createError && (
					<span className={`${styles['error-text']} mono`}>{createError}</span>
				)}
			</div>

			{loading ? (
				<LoadingState label="Loading organizations" />
			) : error ? (
				<LoadError title="Could not load organizations" message={error} onRetry={loadOrgs} />
			) : orgs.length === 0 ? (
				<div className={styles['empty-state']}>
					<p className={styles['empty-text']}>No organizations yet</p>
					<p className={`${styles['empty-hint']} mono`}>Create one above to get started.</p>
				</div>
			) : (
				<div className={styles['org-grid']}>
					{orgs.map((org) => {
						const credits = orgCredits.get(org.org_id);
						const storage = orgStorage.get(org.org_id);
						const memberCount = orgMembers.get(org.org_id) ?? 0;
						const hrs = credits ? credits.balance_seconds / 3600 : 0;
						return (
							<Link
								key={org.org_id}
								href={`/orgs/${org.org_id}`}
								className={styles['org-card']}
							>
								<div className={styles['card-top']}>
									<span className={styles['org-name']}>{org.name}</span>
									<div className={styles['card-badges']}>
										{org.personal ? (
											<span className={`${styles.badge} ${styles.personal} mono`}>
												PERSONAL
											</span>
										) : (
											<span className={`${styles.badge} ${styles.team} mono`}>
												TEAM
											</span>
										)}
										{isOwner(org) && (
											<span className={`${styles.badge} ${styles.owner} mono`}>
												OWNER
											</span>
										)}
									</div>
								</div>
								<div className={styles['card-stats']}>
									<span className={`${styles['card-stat']} mono`}>
										{memberCount} member{memberCount !== 1 ? 's' : ''}
									</span>
									{credits && (
										<span
											className={`${styles['card-stat']} mono ${hrs >= 0 ? styles.positive : styles.negative}`}
										>
											{hrs >= 0 ? '+' : ''}{hrs.toFixed(1)}h credits
										</span>
									)}
								</div>
								{storage && (
									<div className={styles['card-storage']}>
										<div className={styles['storage-bar']}>
											<div
												className={styles['storage-fill']}
												style={{ width: `${Math.min(100, storage.percent_used)}%` }}
											/>
										</div>
										<span className={`${styles['storage-text']} mono`}>
											{storage.used_gb} / {storage.quota_gb} GB
										</span>
									</div>
								)}
							</Link>
						);
					})}
				</div>
			)}
		</div>
	);
}