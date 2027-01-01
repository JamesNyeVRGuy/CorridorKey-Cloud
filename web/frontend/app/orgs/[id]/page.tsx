'use client';

import { useCallback, useEffect, useState, useSyncExternalStore } from 'react';
import { useParams, useRouter } from 'next/navigation';
import { LoadError, LoadingState } from '@/components/AsyncState';
import { authFetch } from '@/lib/api';
import { getStoredUser } from '@/lib/auth';
import { canShowOrgsNav } from '@/lib/orgAccess';
import { formatDeletedStorageHint, formatGracePeriod } from '@/lib/orgs';
import { loadUserOrgs, useOrgs } from '@/lib/stores/orgs';
import { toast } from '@/lib/stores/toasts';
import ConfirmDialog from '@/components/ConfirmDialog';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import {
	Badge,
	Card,
	CardGrid,
	Hint,
	InlineForm,
	Message,
	OrgTypeBadge,
	Page,
	PageHeader,
	RoleBadge,
	Row,
	Rows,
	Select,
	Stat,
	Stats,
	ToggleRow,
} from '@/components/page';
import RemoveButton from './RemoveButton';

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
	/** null = no limit */
	available_seconds: number | null;
}

interface Storage {
	used_gb: number;
	quota_gb: number;
	percent_used: number;
	/** Other team orgs of the same owner on the same quota */
	shared_with: number;
	shared_used_gb: number;
	/** Files of the owner's deleted team orgs that still count */
	deleted_gb?: number;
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

const WEBHOOK_EVENTS = [
	{ value: 'job_completed', label: 'Job finished' },
	{ value: 'job_failed', label: 'Job failed' },
];
const FORMATS: Record<string, string> = { json: 'JSON', discord: 'Discord', slack: 'Slack' };

const subscribeNoop = () => () => {};
const getUserIdSnapshot = () => getStoredUser()?.id ?? '';
const getUserTierSnapshot = () => getStoredUser()?.tier ?? '';
const getUserServerSnapshot = () => '';

async function fetchJson<T>(path: string, opts?: RequestInit): Promise<T> {
	const res = await authFetch(path, { ...opts, headers: { 'Content-Type': 'application/json' } });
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
	const [confirmDelete, setConfirmDelete] = useState(false);
	const [newCidr, setNewCidr] = useState('');
	const [newWebhookUrl, setNewWebhookUrl] = useState('');
	const [newWebhookEvents, setNewWebhookEvents] = useState<Set<string>>(
		new Set(['job_completed', 'job_failed']),
	);
	const [newWebhookFormat, setNewWebhookFormat] = useState('json');

	const userId = useSyncExternalStore(subscribeNoop, getUserIdSnapshot, getUserServerSnapshot);
	const userTier = useSyncExternalStore(subscribeNoop, getUserTierSnapshot, getUserServerSnapshot);
	const userOrgs = useOrgs((s) => s.userOrgs);
	const deletedOrgs = useOrgs((s) => s.deletedOrgs);
	const deleteGraceDays = useOrgs((s) => s.deleteGraceDays);
	const showOrgsNav = canShowOrgsNav(userTier, userOrgs, deletedOrgs);
	const graceText = formatGracePeriod(deleteGraceDays);

	const loadAll = useCallback(async () => {
		const [orgRes, membersRes, creditsRes, storageRes, alRes, prefsRes, hooksRes] =
			await Promise.all([
				fetchJson<Org>(`/api/orgs/${orgId}`),
				fetchJson<{ members: Member[] }>(`/api/orgs/${orgId}/members`),
				fetchJson<Credits>(`/api/orgs/${orgId}/credits`).catch(() => null),
				fetchJson<Storage>(`/api/orgs/${orgId}/storage`).catch(() => null),
				fetchJson<{ cidrs?: string[] }>(`/api/orgs/${orgId}/ip-allowlist`).catch(
					() => ({ cidrs: [] as string[] }),
				),
				fetchJson<Preferences>(`/api/orgs/${orgId}/preferences`).catch(() => ({
					allow_shared_nodes: true,
				})),
				fetchJson<{ webhooks?: Webhook[] }>(`/api/orgs/${orgId}/webhooks`).catch(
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
			await fetchJson(`/api/orgs/${orgId}/members`, {
				method: 'POST',
				body: JSON.stringify({ email: addEmail.trim(), role: addRole }),
			});
			setAddEmail('');
			await loadAll();
		} catch (e) {
			setAddError(e instanceof Error ? e.message : 'Failed');
		}
	};

	const [removingMember, setRemovingMember] = useState<{ id: string; name: string } | null>(null);
	const removeMember = async (uid: string) => {
		await fetchJson(`/api/orgs/${orgId}/members/${encodeURIComponent(uid)}`, {
			method: 'DELETE',
		});
		await loadAll();
	};

	const changeRole = async (uid: string, role: string) => {
		await fetchJson(`/api/orgs/${orgId}/members/${encodeURIComponent(uid)}/role`, {
			method: 'PATCH',
			body: JSON.stringify({ role }),
		});
		await loadAll();
	};

	const savePreferences = async (next: Preferences) => {
		await fetchJson(`/api/orgs/${orgId}/preferences`, {
			method: 'PUT',
			body: JSON.stringify(next),
		});
	};

	const addCidr = async () => {
		if (!newCidr.trim()) return;
		const updated = [...ipAllowlist, newCidr.trim()];
		await fetchJson(`/api/orgs/${orgId}/ip-allowlist`, {
			method: 'PUT',
			body: JSON.stringify({ cidrs: updated }),
		});
		setIpAllowlist(updated);
		setNewCidr('');
	};

	const removeCidr = async (cidr: string) => {
		const updated = ipAllowlist.filter((c) => c !== cidr);
		await fetchJson(`/api/orgs/${orgId}/ip-allowlist`, {
			method: 'PUT',
			body: JSON.stringify({ cidrs: updated }),
		});
		setIpAllowlist(updated);
	};

	const addWebhook = async () => {
		if (!newWebhookUrl.trim()) return;
		await fetchJson(`/api/orgs/${orgId}/webhooks`, {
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
		await fetchJson(`/api/orgs/${orgId}/webhooks/${hookId}`, { method: 'DELETE' });
		await loadAll();
	};

	const testWebhook = async (hookId: string) => {
		await fetchJson(`/api/orgs/${orgId}/webhooks/${hookId}/test`, { method: 'POST' });
		toast.success('Test event sent');
	};

	const toggleWebhookEvent = (event: string) => {
		const next = new Set(newWebhookEvents);
		if (next.has(event)) next.delete(event);
		else next.add(event);
		setNewWebhookEvents(next);
	};

	const deleteOrg = async () => {
		await fetchJson(`/api/orgs/${orgId}`, { method: 'DELETE' });
		await loadUserOrgs();
		const { userOrgs: refreshed, deletedOrgs: refreshedDeleted } = useOrgs.getState();
		router.push(canShowOrgsNav(getStoredUser()?.tier, refreshed, refreshedDeleted) ? '/orgs' : '/clips');
	};

	/** Runs a change and reports a failure instead of losing it. */
	const attempt = (action: () => Promise<void>) => {
		action().catch((e) => toast.error(e instanceof Error ? e.message : 'Something went wrong'));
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
		<Page>
			{loading ? (
				<LoadingState label="Loading organization" />
			) : error ? (
				<LoadError title="Could not load organization" message={error} onRetry={retryLoad} />
			) : org ? (
				<>
					<PageHeader
						title={org.name}
						badge={<OrgTypeBadge personal={org.personal} />}
						back={showOrgsNav ? { href: '/orgs', label: 'Organizations' } : { href: '/settings?tab=account', label: 'Account' }}
					/>

					<Stats>
						{credits && (
							<Stat
								label="GPU hours left"
								value={credits.available_seconds === null ? 'No limit' : `${(Math.max(0, credits.available_seconds) / 3600).toFixed(1)}h`}
								tone={credits.available_seconds === null || credits.available_seconds > 0 ? 'good' : 'bad'}
								detail={`${credits.consumed_hours}h used so far`}
							/>
						)}
						{storage && (() => {
							const baseDetail =
								storage.shared_with > 0
									? `${storage.shared_used_gb} of ${storage.quota_gb} GB used by all the owner's teams`
									: `of ${storage.quota_gb} GB`;
							const deletedHint = !org.personal ? formatDeletedStorageHint(storage.deleted_gb) : null;
							return (
								<Stat
									label="Storage"
									value={<span className="tabular-nums">{storage.used_gb} GB</span>}
									detail={deletedHint ? `${baseDetail} · ${deletedHint}` : baseDetail}
									percent={storage.percent_used}
								/>
							);
						})()}
						<Stat label="Members" value={members.length} />
					</Stats>

					<CardGrid>
						<Card title="Members">
							<Rows>
								{members.map((m) => (
									<Row key={m.user_id} label={m.email || `${m.user_id.substring(0, 16)}...`}>
										{isOwner && m.role !== 'owner' ? (
											<>
												<Select
													aria-label={`Role of ${m.email || m.user_id}`}
													value={m.role}
													onChange={(e) => attempt(() => changeRole(m.user_id, e.target.value))}
												>
													<option value="member">Member</option>
													<option value="admin">Admin</option>
												</Select>
												<RemoveButton
													label={`Remove ${m.email || m.user_id}`}
													onClick={() => setRemovingMember({ id: m.user_id, name: m.email || m.user_id })}
												/>
											</>
										) : (
											<RoleBadge role={m.role} />
										)}
									</Row>
								))}
							</Rows>
							{isOwner && (
								<>
									{addError && <Message>{addError}</Message>}
									<InlineForm onSubmit={() => void addMember()}>
										<Input
											type="email"
											aria-label="Email of the new member"
											value={addEmail}
											onChange={(e) => setAddEmail(e.target.value)}
											placeholder="name@studio.com"
										/>
										<Select
											aria-label="Role of the new member"
											value={addRole}
											onChange={(e) => setAddRole(e.target.value)}
										>
											<option value="member">Member</option>
											<option value="admin">Admin</option>
										</Select>
										<Button type="submit" disabled={!addEmail.trim()}>
											Add
										</Button>
									</InlineForm>
								</>
							)}
						</Card>

						<Card title="Processing">
							<Rows>
								<ToggleRow
									label="Allow shared community nodes"
									hint="When off, only this organization's own nodes process its jobs."
									checked={preferences.allow_shared_nodes}
									onChange={(checked) => {
										const previous = preferences;
										const next = { ...preferences, allow_shared_nodes: checked };
										setPreferences(next);
										attempt(async () => {
											try {
												await savePreferences(next);
											} catch (e) {
												setPreferences(previous);
												throw e;
											}
										});
									}}
								/>
							</Rows>
						</Card>

						{isOwner && (
							<Card title="Webhooks" hint="Tell another service when a job finishes or fails.">
								{webhooks.length > 0 && (
									<Rows>
										{webhooks.map((hook) => (
											<Row
												key={hook.id}
												label={<span className="mono">{hook.url}</span>}
												hint={hook.events
													.map((ev) => WEBHOOK_EVENTS.find((w) => w.value === ev)?.label ?? ev)
													.join(', ')}
											>
												<Badge>{FORMATS[hook.format ?? 'json'] ?? hook.format}</Badge>
												<Button variant="outline" size="sm" onClick={() => attempt(() => testWebhook(hook.id))}>
													Test
												</Button>
												<RemoveButton
													label={`Delete webhook ${hook.url}`}
													onClick={() => attempt(() => deleteWebhook(hook.id))}
												/>
											</Row>
										))}
									</Rows>
								)}
								<Rows>
									{WEBHOOK_EVENTS.map((ev) => (
										<ToggleRow
											key={ev.value}
											label={ev.label}
											checked={newWebhookEvents.has(ev.value)}
											onChange={() => toggleWebhookEvent(ev.value)}
										/>
									))}
								</Rows>
								<InlineForm onSubmit={() => attempt(addWebhook)}>
									<Input
										type="url"
										aria-label="Webhook address"
										value={newWebhookUrl}
										onChange={(e) => setNewWebhookUrl(e.target.value)}
										placeholder="https://hooks.example.com/..."
									/>
									<Select
										aria-label="Webhook format"
										value={newWebhookFormat}
										onChange={(e) => setNewWebhookFormat(e.target.value)}
									>
										{Object.entries(FORMATS).map(([value, label]) => (
											<option key={value} value={value}>
												{label}
											</option>
										))}
									</Select>
									<Button type="submit" disabled={!newWebhookUrl.trim() || newWebhookEvents.size === 0}>
										Add
									</Button>
								</InlineForm>
							</Card>
						)}

						{isOwner && (
							<Card title="IP allowlist" hint="Only these addresses can use this organization. Leave it empty to allow all.">
								{ipAllowlist.length > 0 ? (
									<Rows>
										{ipAllowlist.map((cidr) => (
											<Row key={cidr} label={<span className="mono">{cidr}</span>}>
												<RemoveButton label={`Remove ${cidr}`} onClick={() => attempt(() => removeCidr(cidr))} />
											</Row>
										))}
									</Rows>
								) : (
									<Hint>All addresses are allowed.</Hint>
								)}
								<InlineForm onSubmit={() => attempt(addCidr)}>
									<Input
										type="text"
										aria-label="Address or range"
										value={newCidr}
										onChange={(e) => setNewCidr(e.target.value)}
										placeholder="192.168.1.0/24"
									/>
									<Button type="submit" disabled={!newCidr.trim()}>
										Add
									</Button>
								</InlineForm>
							</Card>
						)}

						{isOwner && !org.personal && (
							<Card
								title="Delete organization"
								hint={`Jobs stop now and everyone loses access right away. Clips are deleted ${graceText}.`}
								tone="danger"
								wide
								action={
									<Button variant="destructive" onClick={() => setConfirmDelete(true)}>
										Delete
									</Button>
								}
							/>
						)}
					</CardGrid>

					{removingMember && (
						<ConfirmDialog
							role="alertdialog"
							title={`Remove ${removingMember.name}?`}
							body={`They lose access to ${org.name} right away. Nodes they registered for it are removed, and their node tokens for it stop working.`}
							confirmLabel="Remove member"
							danger
							onCancel={() => setRemovingMember(null)}
							onConfirm={() => {
								setRemovingMember(null);
								attempt(() => removeMember(removingMember.id));
							}}
						/>
					)}

					{confirmDelete && (
						<ConfirmDialog
							role="alertdialog"
							title={`Delete ${org.name}?`}
							body={`Jobs stop now and everyone loses access right away. Clips are deleted ${graceText}. Until then, you can restore it from Organizations, and its files still use your team storage.`}
							confirmLabel="Delete organization"
							danger
							onCancel={() => setConfirmDelete(false)}
							onConfirm={() => {
								setConfirmDelete(false);
								attempt(deleteOrg);
							}}
						/>
					)}
				</>
			) : null}
		</Page>
	);
}
