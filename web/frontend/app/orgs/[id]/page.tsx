'use client';

import Link from 'next/link';
import { useCallback, useEffect, useState, useSyncExternalStore } from 'react';
import { useParams, useRouter } from 'next/navigation';
import { LoadError, LoadingState } from '@/components/AsyncState';
import { getStoredUser } from '@/lib/auth';
import { loadUserOrgs } from '@/lib/stores/orgs';
import styles from './page.module.css';

interface Org {
	org_id: string;
	name: string;
	owner_id: string;
	personal: boolean;
}

interface Member {
	user_id: string;
	org_id: string;
	role: string;
	joined_at: number;
	email: string;
}

interface Credits {
	contributed_hours: number;
	consumed_hours: number;
	balance_seconds: number;
}

interface Storage {
	used_gb: number;
	quota_gb: number;
	percent_used: number;
}

interface Preferences {
	allow_shared_nodes: boolean;
}

interface Webhook {
	id: string;
	url: string;
	events: string[];
	format: string;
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

export default function OrgDetailPage() {
	const { id: orgId } = useParams<{ id: string }>();
	const router = useRouter();

	const [org, setOrg] = useState<Org | null>(null);
	const [members, setMembers] = useState<Member[]>([]);
	const [credits, setCredits] = useState<Credits | null>(null);
	const [storage, setStorage] = useState<Storage | null>(null);
	const [ipAllowlist, setIpAllowlist] = useState<string[]>([]);
	const [preferences, setPreferences] = useState<Preferences>({ allow_shared_nodes: true });
	const [webhooks, setWebhooks] = useState<Webhook[]>([]);
	const [loading, setLoading] = useState(true);
	const [error, setError] = useState<string | null>(null);

	const [addEmail, setAddEmail] = useState('');
	const [addRole, setAddRole] = useState('member');
	const [addError, setAddError] = useState('');
	const [newCidr, setNewCidr] = useState('');
	const [newWebhookUrl, setNewWebhookUrl] = useState('');
	const [newWebhookEvents, setNewWebhookEvents] = useState<Set<string>>(
		new Set(['job_completed', 'job_failed']),
	);
	const [newWebhookFormat, setNewWebhookFormat] = useState('json');

	const userId = useSyncExternalStore(subscribeNoop, getUserIdSnapshot, getUserIdServerSnapshot);

	const loadAll = useCallback(async () => {
		const [orgRes, membersRes, creditsRes, storageRes, alRes, prefsRes, hooksRes] =
			await Promise.all([
				authFetch<Org>(`/api/orgs/${orgId}`),
				authFetch<{ members: Member[] }>(`/api/orgs/${orgId}/members`),
				authFetch<Credits>(`/api/orgs/${orgId}/credits`).catch(() => null),
				authFetch<Storage>(`/api/orgs/${orgId}/storage`).catch(() => null),
				authFetch<{ cidrs?: string[] }>(`/api/orgs/${orgId}/ip-allowlist`).catch(
					() => ({ cidrs: [] as string[] }),
				),
				authFetch<Preferences>(`/api/orgs/${orgId}/preferences`).catch(() => ({
					allow_shared_nodes: true,
				})),
				authFetch<{ webhooks?: Webhook[] }>(`/api/orgs/${orgId}/webhooks`).catch(
					() => ({ webhooks: [] as Webhook[] }),
				),
			]);
		setOrg(orgRes);
		setMembers(membersRes.members);
		setCredits(creditsRes);
		setStorage(storageRes);
		setIpAllowlist(alRes.cidrs || []);
		setPreferences(prefsRes);
		setWebhooks(hooksRes.webhooks || []);
	}, [orgId]);

	const retryLoad = useCallback(async () => {
		setError(null);
		try {
			await loadAll();
		} catch (e) {
			setError(e instanceof Error ? e.message : 'Failed to load organization');
		}
	}, [loadAll]);

	const addMember = async () => {
		if (!addEmail.trim()) return;
		setAddError('');
		try {
			await authFetch(`/api/orgs/${orgId}/members`, {
				method: 'POST',
				body: JSON.stringify({ email: addEmail.trim(), role: addRole }),
			});
			setAddEmail('');
			await loadAll();
		} catch (e) {
			setAddError(e instanceof Error ? e.message : 'Failed');
		}
	};

	const removeMember = async (uid: string) => {
		await authFetch(`/api/orgs/${orgId}/members/${encodeURIComponent(uid)}`, {
			method: 'DELETE',
		});
		await loadAll();
	};

	const changeRole = async (uid: string, role: string) => {
		await authFetch(`/api/orgs/${orgId}/members/${encodeURIComponent(uid)}/role`, {
			method: 'PATCH',
			body: JSON.stringify({ role }),
		});
		await loadAll();
	};

	const savePreferences = async (next: Preferences) => {
		await authFetch(`/api/orgs/${orgId}/preferences`, {
			method: 'PUT',
			body: JSON.stringify(next),
		});
	};

	const addCidr = async () => {
		if (!newCidr.trim()) return;
		const updated = [...ipAllowlist, newCidr.trim()];
		await authFetch(`/api/orgs/${orgId}/ip-allowlist`, {
			method: 'PUT',
			body: JSON.stringify({ cidrs: updated }),
		});
		setIpAllowlist(updated);
		setNewCidr('');
	};

	const removeCidr = async (cidr: string) => {
		const updated = ipAllowlist.filter((c) => c !== cidr);
		await authFetch(`/api/orgs/${orgId}/ip-allowlist`, {
			method: 'PUT',
			body: JSON.stringify({ cidrs: updated }),
		});
		setIpAllowlist(updated);
	};

	const addWebhook = async () => {
		if (!newWebhookUrl.trim()) return;
		await authFetch(`/api/orgs/${orgId}/webhooks`, {
			method: 'POST',
			body: JSON.stringify({
				url: newWebhookUrl.trim(),
				events: [...newWebhookEvents],
				format: newWebhookFormat,
			}),
		});
		setNewWebhookUrl('');
		await loadAll();
	};

	const deleteWebhook = async (hookId: string) => {
		await authFetch(`/api/orgs/${orgId}/webhooks/${hookId}`, { method: 'DELETE' });
		await loadAll();
	};

	const testWebhook = async (hookId: string) => {
		try {
			await authFetch(`/api/orgs/${orgId}/webhooks/${hookId}/test`, { method: 'POST' });
		} catch {}
	};

	const toggleWebhookEvent = (event: string) => {
		const next = new Set(newWebhookEvents);
		if (next.has(event)) next.delete(event);
		else next.add(event);
		setNewWebhookEvents(next);
	};

	const deleteOrg = async () => {
		if (!confirm(`Delete "${org?.name}" and all data? This cannot be undone.`)) return;
		await authFetch(`/api/orgs/${orgId}`, { method: 'DELETE' });
		void loadUserOrgs();
		router.push('/orgs');
	};

	const isOwner = org?.owner_id === userId;

	useEffect(() => {
		document.title = `${org?.name ?? 'Org'} — CorridorKey`;
	}, [org]);

	useEffect(() => {
		void (async () => {
			try {
				await loadAll();
			} catch (e) {
				setError(e instanceof Error ? e.message : 'Failed to load organization');
			} finally {
				setLoading(false);
			}
		})();
	}, [loadAll]);

	return (
		<div className={styles.page}>
			{loading ? (
				<LoadingState label="Loading organization" />
			) : error ? (
				<LoadError title="Could not load organization" message={error} onRetry={retryLoad} />
			) : org ? (
				<>
					<div className={styles['page-header']}>
						<Link href="/orgs" className={`${styles['back-link']} mono`}>
							← Organizations
						</Link>
						<div className={styles['title-row']}>
							<h1 className={styles['page-title']}>{org.name}</h1>
							{org.personal ? (
								<span className={`${styles.badge} ${styles.personal} mono`}>PERSONAL</span>
							) : (
								<span className={`${styles.badge} ${styles.team} mono`}>TEAM</span>
							)}
						</div>
					</div>

					<div className={styles['stats-grid']}>
						{credits && (
							<div className={styles['stat-card']}>
								<span className={`${styles['stat-label']} mono`}>CREDIT BALANCE</span>
								<span
									className={`${styles['stat-value']} mono ${
										credits.balance_seconds >= 0 ? styles.positive : styles.negative
									}`}
								>
									{(credits.balance_seconds / 3600).toFixed(1)}h
								</span>
								<span className={`${styles['stat-detail']} mono`}>
									{credits.contributed_hours}h in · {credits.consumed_hours}h out
								</span>
							</div>
						)}
						{storage && (
							<div className={styles['stat-card']}>
								<span className={`${styles['stat-label']} mono`}>STORAGE</span>
								<div className={styles['storage-bar']}>
									<div
										className={styles['storage-fill']}
										style={{ width: `${Math.min(100, storage.percent_used)}%` }}
									/>
								</div>
								<span className={`${styles['stat-detail']} mono`}>
									{storage.used_gb} / {storage.quota_gb} GB ({storage.percent_used}%)
								</span>
							</div>
						)}
						<div className={styles['stat-card']}>
							<span className={`${styles['stat-label']} mono`}>MEMBERS</span>
							<span className={`${styles['stat-value']} mono`}>{members.length}</span>
						</div>
					</div>

					<section className={styles['section-card']}>
						<h2 className={`${styles['section-title']} mono`}>MEMBERS</h2>
						<div className={styles['member-list']}>
							{members.map((m) => (
								<div key={m.user_id} className={styles['member-row']}>
									<span className={styles['member-email']}>
										{m.email || m.user_id.substring(0, 16) + '...'}
									</span>
									<span className={`${styles['role-badge']} mono`} data-role={m.role}>
										{m.role}
									</span>
									{isOwner && m.role !== 'owner' && (
										<>
											<select
												className={`${styles['select-sm']} mono`}
												value={m.role}
												onChange={(e) => void changeRole(m.user_id, e.target.value)}
											>
												<option value="member">member</option>
												<option value="admin">admin</option>
											</select>
											<button
												type="button"
												className={styles['btn-icon']}
												title="Remove"
												onClick={() => void removeMember(m.user_id)}
											>
												<svg width="14" height="14" viewBox="0 0 14 14" fill="none">
													<path
														d="M3 3l8 8M11 3l-8 8"
														stroke="currentColor"
														strokeWidth="1.5"
													/>
												</svg>
											</button>
										</>
									)}
								</div>
							))}
						</div>
						{isOwner && (
							<>
								{addError && <div className={`${styles['form-error']} mono`}>{addError}</div>}
								<div className={styles['form-row']}>
									<input
										type="email"
										className={`${styles.input} mono`}
										value={addEmail}
										onChange={(e) => setAddEmail(e.target.value)}
										placeholder="user@email.com"
									/>
									<select
										className={`${styles['select-sm']} mono`}
										value={addRole}
										onChange={(e) => setAddRole(e.target.value)}
									>
										<option value="member">member</option>
										<option value="admin">admin</option>
									</select>
									<button
										type="button"
										className={`${styles['btn-primary']} mono`}
										onClick={() => void addMember()}
									>
										ADD
									</button>
								</div>
							</>
						)}
					</section>

					<section className={styles['section-card']}>
						<h2 className={`${styles['section-title']} mono`}>PREFERENCES</h2>
						<label className={styles['toggle-row']}>
							<input
								type="checkbox"
								checked={preferences.allow_shared_nodes}
								onChange={(e) => {
									const next = {
										...preferences,
										allow_shared_nodes: e.target.checked,
									};
									setPreferences(next);
									void savePreferences(next);
								}}
								className={styles.toggle}
							/>
							<div className={styles['toggle-info']}>
								<span>Allow shared community nodes</span>
								<span className={`${styles['toggle-hint']} mono`}>
									When disabled, only your org's private nodes process jobs.
								</span>
							</div>
						</label>
					</section>

					{isOwner && (
						<section className={styles['section-card']}>
							<h2 className={`${styles['section-title']} mono`}>WEBHOOKS</h2>
							{webhooks.length > 0 ? (
								<div className={styles['webhook-list']}>
									{webhooks.map((hook) => (
										<div key={hook.id} className={styles['webhook-row']}>
											<span className={`${styles['webhook-url']} mono`}>{hook.url}</span>
											<span className={`${styles['webhook-events']} mono`}>
												{hook.events.join(', ')}
											</span>
											<span className={`${styles['webhook-format']} mono`}>
												{hook.format ?? 'json'}
											</span>
											<button
												type="button"
												className={`${styles['btn-test']} mono`}
												title="Send test event"
												onClick={() => void testWebhook(hook.id)}
											>
												TEST
											</button>
											<button
												type="button"
												className={styles['btn-icon']}
												title="Delete"
												onClick={() => void deleteWebhook(hook.id)}
											>
												<svg width="14" height="14" viewBox="0 0 14 14" fill="none">
													<path
														d="M3 3l8 8M11 3l-8 8"
														stroke="currentColor"
														strokeWidth="1.5"
													/>
												</svg>
											</button>
										</div>
									))}
								</div>
							) : (
								<p className={`${styles['section-hint']} mono`}>No webhooks configured.</p>
							)}
							<div className={styles['webhook-form']}>
								<input
									type="url"
									className={`${styles.input} mono`}
									value={newWebhookUrl}
									onChange={(e) => setNewWebhookUrl(e.target.value)}
									placeholder="https://hooks.example.com/..."
								/>
								<div className={styles['webhook-options']}>
									<div className={styles['event-toggles']}>
										{(['job_completed', 'job_failed'] as const).map((ev) => (
											<label key={ev} className={`${styles['event-toggle']} mono`}>
												<input
													type="checkbox"
													checked={newWebhookEvents.has(ev)}
													onChange={() => toggleWebhookEvent(ev)}
												/>
												{ev}
											</label>
										))}
									</div>
									<select
										className={`${styles['select-sm']} mono`}
										value={newWebhookFormat}
										onChange={(e) => setNewWebhookFormat(e.target.value)}
									>
										<option value="json">JSON</option>
										<option value="discord">Discord</option>
										<option value="slack">Slack</option>
									</select>
								</div>
								<button
									type="button"
									className={`${styles['btn-primary']} mono`}
									onClick={() => void addWebhook()}
									disabled={!newWebhookUrl.trim()}
								>
									ADD WEBHOOK
								</button>
							</div>
						</section>
					)}

					{isOwner && (
						<section className={styles['section-card']}>
							<h2 className={`${styles['section-title']} mono`}>IP ALLOWLIST</h2>
							{ipAllowlist.length === 0 ? (
								<p className={`${styles['section-hint']} mono`}>
									No restrictions — all IPs allowed.
								</p>
							) : (
								<div className={styles['cidr-list']}>
									{ipAllowlist.map((cidr) => (
										<div key={cidr} className={styles['cidr-row']}>
											<span className="mono">{cidr}</span>
											<button
												type="button"
												className={styles['btn-icon']}
												title="Remove"
												onClick={() => void removeCidr(cidr)}
											>
												<svg width="14" height="14" viewBox="0 0 14 14" fill="none">
													<path
														d="M3 3l8 8M11 3l-8 8"
														stroke="currentColor"
														strokeWidth="1.5"
													/>
												</svg>
											</button>
										</div>
									))}
								</div>
							)}
							<div className={styles['form-row']}>
								<input
									type="text"
									className={`${styles.input} mono`}
									value={newCidr}
									onChange={(e) => setNewCidr(e.target.value)}
									placeholder="192.168.1.0/24"
								/>
								<button
									type="button"
									className={`${styles['btn-primary']} mono`}
									onClick={() => void addCidr()}
								>
									ADD
								</button>
							</div>
						</section>
					)}

					{isOwner && !org.personal && (
						<section className={`${styles['section-card']} ${styles.danger}`}>
							<button
								type="button"
								className={`${styles['btn-danger']} mono`}
								onClick={() => void deleteOrg()}
							>
								DELETE ORGANIZATION
							</button>
						</section>
					)}
				</>
			) : null}
		</div>
	);
}