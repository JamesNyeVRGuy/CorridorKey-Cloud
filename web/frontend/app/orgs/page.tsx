'use client';

import { useCallback, useEffect, useState, useSyncExternalStore } from 'react';
import { LoadError, LoadingState } from '@/components/AsyncState';
import { getStoredUser } from '@/lib/auth';
import { formatDeletedStorageHint, formatPurgeNotice } from '@/lib/orgs';
import { loadUserOrgs, useOrgs } from '@/lib/stores/orgs';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Badge, Card, CardGrid, Hint, InlineForm, Message, Meter, OrgTypeBadge, Page, PageHeader, Row, Rows } from '@/components/page';

interface OrgInfo {
	org_id: string;
	name: string;
	owner_id: string;
	personal: boolean;
	created_at: number;
}

interface OrgCredits {
	/** null = no limit */
	available_seconds: number | null;
}

interface DeletedOrg {
	org_id: string;
	name: string;
	deleted_at: number;
	purge_at: number;
}

interface OrgStorage {
	used_gb: number;
	quota_gb: number;
	percent_used: number;
	deleted_gb?: number;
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
	const text = await res.text();
	return (text ? JSON.parse(text) : undefined) as T;
}

export default function OrgsPage() {
	const [orgs, setOrgs] = useState<OrgInfo[]>([]);
	const [deletedOrgs, setDeletedOrgs] = useState<DeletedOrg[]>([]);
	const [deleteGraceDays, setDeleteGraceDays] = useState<number | null>(null);
	const [loading, setLoading] = useState(true);
	const [error, setError] = useState<string | null>(null);
	const [newOrgName, setNewOrgName] = useState('');
	const [teams, setTeams] = useState<{ owned: number; limit: number | null }>({ owned: 0, limit: null });
	const [creating, setCreating] = useState(false);
	const [createError, setCreateError] = useState('');
	const [restoringId, setRestoringId] = useState<string | null>(null);
	const [restoreError, setRestoreError] = useState('');
	const [orgCredits, setOrgCredits] = useState<Map<string, OrgCredits>>(new Map());
	const [orgStorage, setOrgStorage] = useState<Map<string, OrgStorage>>(new Map());
	const [orgMembers, setOrgMembers] = useState<Map<string, number>>(new Map());

	const userId = useSyncExternalStore(subscribeNoop, getUserIdSnapshot, getUserIdServerSnapshot);

	const loadOrgs = useCallback(async () => {
		setError(null);
		try {
			const res = await authFetch<{
				orgs: OrgInfo[];
				deleted_orgs?: DeletedOrg[];
				org_delete_grace_days?: number;
				team_orgs_owned: number;
				team_orgs_limit: number | null;
			}>('/api/orgs');
			const list = res.orgs;
			const graceDays =
				typeof res.org_delete_grace_days === 'number' && Number.isFinite(res.org_delete_grace_days)
					? res.org_delete_grace_days
					: null;
			setOrgs(list);
			setDeletedOrgs(Array.isArray(res.deleted_orgs) ? res.deleted_orgs : []);
			setDeleteGraceDays(graceDays);
			useOrgs.setState({ deleteGraceDays: graceDays });
			setTeams({ owned: res.team_orgs_owned, limit: res.team_orgs_limit });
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

	const restoreOrg = async (orgId: string) => {
		setRestoringId(orgId);
		setRestoreError('');
		try {
			await authFetch(`/api/orgs/${encodeURIComponent(orgId)}/restore`, {
				method: 'POST',
			});
			await loadOrgs();
			await loadUserOrgs();
		} catch (e) {
			setRestoreError(e instanceof Error ? e.message : 'Failed to restore organization');
		} finally {
			setRestoringId(null);
		}
	};

	const full = teams.limit !== null && teams.owned >= teams.limit;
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
		<Page>
			<PageHeader title="Organizations" />

			{loading ? (
				<LoadingState label="Loading organizations" />
			) : error ? (
				<LoadError title="Could not load organizations" message={error} onRetry={loadOrgs} />
			) : (
				<CardGrid columns={3}>
					{orgs.map((org) => {
						const credits = orgCredits.get(org.org_id);
						const storage = orgStorage.get(org.org_id);
						const deletedHint = !org.personal ? formatDeletedStorageHint(storage?.deleted_gb) : null;
						return (
							<Card
								key={org.org_id}
								title={org.name}
								href={`/orgs/${org.org_id}`}
								action={
									<span className="flex shrink-0 gap-1">
										<OrgTypeBadge personal={org.personal} />
										{isOwner(org) && !org.personal && <Badge>Owner</Badge>}
									</span>
								}
							>
								<Rows>
									<Row label="Members">
										<span className="tabular-nums">{orgMembers.get(org.org_id) ?? '—'}</span>
									</Row>
									<Row label="GPU hours left">
										<span className="tabular-nums">
											{!credits ? '—' : credits.available_seconds === null ? 'No limit' : `${(Math.max(0, credits.available_seconds) / 3600).toFixed(1)}h`}
										</span>
									</Row>
									<Row label="Storage" hint={deletedHint ?? undefined}>
										<span className="tabular-nums">{storage ? `${storage.used_gb} of ${storage.quota_gb} GB` : '—'}</span>
									</Row>
								</Rows>
								{storage && <Meter percent={storage.percent_used} />}
							</Card>
						);
					})}
					{teams.limit !== 0 && (
						<Card title="New organization" hint="Share clips, storage and GPU credits with your team.">
							{createError && <Message>{createError}</Message>}
							{teams.limit !== null && (
								<Hint>
									{`${teams.owned} of ${teams.limit} team organizations used. Free hours and team storage are shared between all your organizations.`}
								</Hint>
							)}
							{!full && (<InlineForm onSubmit={() => void createOrg()}>
								<Input
									type="text"
									aria-label="Name of the new organization"
									value={newOrgName}
									onChange={(e) => setNewOrgName(e.target.value)}
									placeholder="Studio name"
								/>
								<Button type="submit" disabled={creating || !newOrgName.trim()}>
									{creating ? 'Creating…' : 'Create'}
								</Button>
							</InlineForm>)}
						</Card>
					)}
					{deletedOrgs.length > 0 && (
						<Card title="Recently deleted" wide>
							{restoreError && <Message>{restoreError}</Message>}
							<Rows>
								{deletedOrgs.map((org) => (
									<Row key={org.org_id} label={org.name} hint={formatPurgeNotice(org.purge_at, undefined, deleteGraceDays)}>
										<Button
											type="button"
											variant="outline"
											size="sm"
											disabled={restoringId !== null}
											onClick={() => void restoreOrg(org.org_id)}
										>
											{restoringId === org.org_id ? 'Restoring…' : 'Restore'}
										</Button>
									</Row>
								))}
							</Rows>
						</Card>
					)}
				</CardGrid>
			)}
		</Page>
	);
}
