'use client';

import { useCallback, useEffect, useState, useSyncExternalStore } from 'react';
import { LoadError, LoadingState } from '@/components/AsyncState';
import { getStoredUser } from '@/lib/auth';
import { loadUserOrgs } from '@/lib/stores/orgs';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Badge, Card, CardGrid, InlineForm, Message, Meter, OrgTypeBadge, Page, PageHeader, Row, Rows } from '@/components/page';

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
									<Row label="Members">{orgMembers.get(org.org_id) ?? '—'}</Row>
									<Row label="Credit balance">
										{credits ? `${(credits.balance_seconds / 3600).toFixed(1)}h` : '—'}
									</Row>
									<Row label="Storage">{storage ? `${storage.used_gb} of ${storage.quota_gb} GB` : '—'}</Row>
								</Rows>
								{storage && <Meter percent={storage.percent_used} />}
							</Card>
						);
					})}
					<Card title="New organization" hint="Share clips, storage and GPU credits with your team.">
						{createError && <Message>{createError}</Message>}
						<InlineForm onSubmit={() => void createOrg()}>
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
						</InlineForm>
					</Card>
				</CardGrid>
			)}
		</Page>
	);
}
