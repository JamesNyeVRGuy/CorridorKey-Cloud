'use client';

import { useCallback, useEffect, useRef, useState, Fragment } from 'react';
import { adminFetch } from '../adminFetch';
import { getStoredUser } from '@/lib/auth';
import UserOverview from './UserOverview';
import BanDialog from './BanDialog';
import { displayName, timeAgo, type Overview, type UserRecord } from './types';
import styles from './page.module.css';

/* eslint-disable @typescript-eslint/no-explicit-any */

interface GrantResult {
	msg: string;
	ok: boolean;
	failures?: { org_id: string; error: string }[];
}

const TIERS = ['pending', 'member', 'contributor', 'org_admin', 'platform_admin'];
const PAGE_SIZES = [25, 50, 100, 200];
const STATUS_TABS = [
	{ value: 'all', label: 'All' },
	{ value: 'active', label: 'Active' },
	{ value: 'pending', label: 'Pending confirmation' },
	{ value: 'banned', label: 'Banned' },
];

function formatDate(ts: number | null | undefined): string {
	if (!ts) return '—';
	return new Date(ts * 1000).toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' });
}

export default function AdminUsersPage() {
	const [users, setUsers] = useState<UserRecord[]>([]);
	const [loading, setLoading] = useState(true);
	const [actionInProgress, setActionInProgress] = useState<string | null>(null);
	const [searchQuery, setSearchQuery] = useState('');
	const [status, setStatus] = useState('all');
	const [overview, setOverview] = useState<Overview | null>(null);
	const [banTarget, setBanTarget] = useState<UserRecord | null>(null);
	const [myId, setMyId] = useState<string | null>(null);
	const listRef = useRef<HTMLDivElement>(null);
	const [inviteUrl, setInviteUrl] = useState('');
	const [inviteError, setInviteError] = useState('');
	const [inviteGenerating, setInviteGenerating] = useState(false);

	// Server-side pagination state
	const [page, setPage] = useState(1);
	const [pageSize, setPageSize] = useState(50);
	const [total, setTotal] = useState(0);
	const [listLoading, setListLoading] = useState(false);
	const searchDebounce = useRef<ReturnType<typeof setTimeout> | null>(null);

	// Expandable user detail
	const [expandedUser, setExpandedUser] = useState<string | null>(null);
	const [userActivity, setUserActivity] = useState<any>(null);
	const [activityLoading, setActivityLoading] = useState(false);

	// Credit grant (single user)
	const [grantHours, setGrantHours] = useState('');
	const [grantInProgress, setGrantInProgress] = useState(false);
	const [grantResult, setGrantResult] = useState<{ msg: string; ok: boolean } | null>(null);

	// Bulk selection
	const [selectedUsers, setSelectedUsers] = useState<Set<string>>(new Set());
	const [bulkHours, setBulkHours] = useState('');
	const [bulkInProgress, setBulkInProgress] = useState(false);
	const [bulkResult, setBulkResult] = useState<GrantResult | null>(null);

	const [actionError, setActionError] = useState<string | null>(null);

	const hasSelection = selectedUsers.size > 0;
	const totalPages = Math.max(1, Math.ceil(total / pageSize));
	const pageStart = total === 0 ? 0 : (page - 1) * pageSize + 1;
	const pageEnd = Math.min(page * pageSize, total);

	// The list query takes explicit params so callers can load with just-changed
	// values (Svelte's synchronous state assignment has no React equivalent).
	const loadUsers = useCallback(
		async (p: { page: number; pageSize: number; status: string; q: string }) => {
			setListLoading(true);
			try {
				const params = new URLSearchParams();
				params.set('status', p.status);
				params.set('page', String(p.page));
				params.set('page_size', String(p.pageSize));
				if (p.q.trim()) params.set('q', p.q.trim());
				const res = await adminFetch(`/api/admin/users?${params.toString()}`);
				setUsers(res.users);
				setTotal(res.total ?? res.users.length);
			} finally {
				setListLoading(false);
			}
		},
		[],
	);

	const loadOverview = useCallback(async () => {
		setOverview(await adminFetch('/api/admin/users/overview'));
	}, []);

	// Latest filter values, so the debounced search never acts on stale ones.
	const filtersRef = useRef({ page, pageSize, status, q: searchQuery });
	useEffect(() => {
		filtersRef.current = { page, pageSize, status, q: searchQuery };
	}, [page, pageSize, status, searchQuery]);
	const current = () => filtersRef.current;
	const reload = () => loadUsers(current());
	const refreshAll = () => Promise.all([reload(), loadOverview()]).catch(() => {});

	useEffect(() => {
		(async () => {
			try {
				setMyId(getStoredUser()?.id ?? null);
				await Promise.all([loadUsers({ page: 1, pageSize: 50, status: 'all', q: '' }), loadOverview()]);
			} catch (e) {
				setActionError(e instanceof Error ? e.message : String(e));
			} finally {
				setLoading(false);
			}
		})();
	}, [loadUsers, loadOverview]);

	function toggleSelect(userId: string, e: React.SyntheticEvent) {
		e.stopPropagation();
		const next = new Set(selectedUsers);
		if (next.has(userId)) next.delete(userId);
		else next.add(userId);
		setSelectedUsers(next);
	}

	function toggleSelectAll() {
		// Operates on the currently visible page, not the full result set.
		if (selectedUsers.size === users.length && users.length > 0) {
			setSelectedUsers(new Set());
		} else {
			setSelectedUsers(new Set(users.map((u) => u.user_id)));
		}
	}

	function clearSelection() {
		setSelectedUsers(new Set());
		setBulkResult(null);
	}

	async function bulkGrantCredits() {
		const hours = parseFloat(bulkHours);
		if (!hours || isNaN(hours)) {
			setBulkResult({ msg: 'Enter a valid number of hours', ok: false });
			return;
		}

		const targets = users.filter((u) => selectedUsers.has(u.user_id) && u.orgs?.length);
		if (!targets.length) {
			setBulkResult({ msg: 'No selected users have orgs', ok: false });
			return;
		}

		const orgIds = targets.map((u) => u.orgs![0].org_id);

		setBulkInProgress(true);
		setBulkResult(null);
		try {
			const res = await adminFetch('/api/admin/credits/grant/bulk', {
				method: 'POST',
				body: JSON.stringify({ org_ids: orgIds, hours }),
			});
			const sign = hours > 0 ? '+' : '';
			const failures = (res.results ?? [])
				.filter((r: any) => !r.ok)
				.map((r: any) => ({ org_id: r.org_id, error: r.error || 'Unknown error' }));
			setBulkResult({
				msg: `${sign}${hours}h granted to ${res.granted} org${res.granted !== 1 ? 's' : ''}${res.failed ? `, ${res.failed} failed` : ''}`,
				ok: res.failed === 0,
				failures: failures.length > 0 ? failures : undefined,
			});
		} catch (e) {
			setBulkResult({ msg: e instanceof Error ? e.message : 'Bulk grant failed', ok: false });
		}
		setBulkHours('');
		setBulkInProgress(false);
	}

	function onFiltersChanged(next: { pageSize?: number; status?: string; q?: string }) {
		const p = {
			page: 1,
			pageSize: next.pageSize ?? filtersRef.current.pageSize,
			status: next.status ?? filtersRef.current.status,
			q: next.q ?? filtersRef.current.q,
		};
		setPage(1);
		setSelectedUsers(new Set());
		loadUsers(p).catch((e) => setActionError(e instanceof Error ? e.message : String(e)));
	}

	function onSearchInput(value: string) {
		setSearchQuery(value);
		if (searchDebounce.current) clearTimeout(searchDebounce.current);
		searchDebounce.current = setTimeout(() => {
			onFiltersChanged({ q: value });
		}, 300);
	}

	function goToPage(p: number) {
		const maxPage = Math.max(1, Math.ceil(total / pageSize));
		const nextPage = Math.min(Math.max(1, p), maxPage);
		setPage(nextPage);
		setSelectedUsers(new Set());
		loadUsers({ ...current(), page: nextPage }).catch(() => {});
	}

	function canBan(u: UserRecord): boolean {
		return !u.banned && u.tier !== 'platform_admin' && u.user_id !== myId;
	}

	async function banUser(u: UserRecord, reason: string) {
		await adminFetch(`/api/admin/users/${encodeURIComponent(u.user_id)}/ban`, {
			method: 'POST',
			body: JSON.stringify({ reason }),
		});
		setBanTarget(null);
		setActionError(null);
		await refreshAll();
	}

	async function unbanUser(u: UserRecord) {
		setActionInProgress(u.user_id);
		setActionError(null);
		try {
			await adminFetch(`/api/admin/users/${encodeURIComponent(u.user_id)}/unban`, { method: 'POST' });
		} catch (e) {
			setActionError(e instanceof Error ? e.message : String(e));
		} finally {
			setActionInProgress(null);
		}
		await refreshAll();
	}

	function focusUser(u: { user_id: string; email?: string }) {
		if (!u.email) return;
		if (searchDebounce.current) clearTimeout(searchDebounce.current);
		setSearchQuery(u.email);
		setStatus('all');
		onFiltersChanged({ status: 'all', q: u.email });
		listRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' });
	}

	function lookupUser(id: string): UserRecord | undefined {
		if (!overview) return undefined;
		return (
			overview.flagged.find((f) => f.user.user_id === id)?.user ??
			overview.new_accounts.find((x) => x.user_id === id) ??
			overview.top_users.find((t) => t.user.user_id === id)?.user ??
			users.find((x) => x.user_id === id)
		);
	}

	async function setTier(userId: string, tier: string) {
		setActionInProgress(userId);
		try {
			await adminFetch(`/api/admin/users/${encodeURIComponent(userId)}/tier`, {
				method: 'POST',
				body: JSON.stringify({ tier }),
			});
			await refreshAll();
		} finally {
			setActionInProgress(null);
		}
	}

	async function generateInvite() {
		setInviteGenerating(true);
		setInviteUrl('');
		setInviteError('');
		try {
			const res = await adminFetch('/api/auth/invite/generate', { method: 'POST' });
			setInviteUrl(`${window.location.origin}${res.signup_url}`);
		} catch (e) {
			setInviteError(e instanceof Error ? e.message : 'Failed');
		} finally {
			setInviteGenerating(false);
		}
	}

	async function grantCredits(orgId: string) {
		const hours = parseFloat(grantHours);
		if (!hours || isNaN(hours)) {
			setGrantResult({ msg: 'Enter a valid number of hours', ok: false });
			return;
		}
		setGrantInProgress(true);
		setGrantResult(null);
		try {
			const res = await adminFetch('/api/admin/credits/grant', {
				method: 'POST',
				body: JSON.stringify({ org_id: orgId, hours }),
			});
			const bal = (res.balance_seconds / 3600).toFixed(1);
			setGrantResult({ msg: `${hours > 0 ? '+' : ''}${hours}h applied. Balance: ${bal}h`, ok: true });
			setGrantHours('');
		} catch (e) {
			setGrantResult({ msg: e instanceof Error ? e.message : 'Failed', ok: false });
		} finally {
			setGrantInProgress(false);
		}
	}

	async function toggleExpand(userId: string) {
		if (expandedUser === userId) {
			setExpandedUser(null);
			return;
		}
		setExpandedUser(userId);
		setGrantHours('');
		setGrantResult(null);
		setActivityLoading(true);
		setUserActivity(null);
		try {
			setUserActivity(await adminFetch(`/api/admin/users/${encodeURIComponent(userId)}/activity`));
		} catch {
			/* ignore */
		} finally {
			setActivityLoading(false);
		}
	}

	if (loading) {
		return (
			<>
				<title>Users — Admin — CorridorKey</title>
				<div className={`${styles.loading} mono`}>Loading users...</div>
			</>
		);
	}

	return (
		<>
			<title>Users — Admin — CorridorKey</title>
			{actionError && (
				<div className={`${styles['action-error']} mono`} role="alert">
					<span>{actionError}</span>
					<button
						className={styles['action-error-close']}
						onClick={() => setActionError(null)}
						aria-label="Dismiss"
					>
						×
					</button>
				</div>
			)}

			{overview && (
				<UserOverview
					overview={overview}
					canBan={canBan}
					onBan={setBanTarget}
					onFocusUser={focusUser}
					lookup={lookupUser}
				/>
			)}

			{banTarget && (
				<BanDialog user={banTarget} onCancel={() => setBanTarget(null)} onConfirm={(r) => banUser(banTarget, r)} />
			)}

			{/* Invite link generator */}
			<div className={styles['invite-section']}>
				<div className={styles['invite-row']}>
					<button
						className={`${styles['btn-ghost']} mono`}
						onClick={generateInvite}
						disabled={inviteGenerating}
					>
						{inviteGenerating ? 'Generating...' : '+ Generate Invite Link'}
					</button>
					{inviteUrl && (
						<div className={`${styles['invite-result']} mono`}>
							<input type="text" readOnly value={inviteUrl} className={styles['invite-input']} />
							<button
								className={`${styles['btn-copy']} mono`}
								onClick={() => navigator.clipboard.writeText(inviteUrl)}
							>
								COPY
							</button>
						</div>
					)}
					{inviteError && <span className={`${styles['invite-error']} mono`}>{inviteError}</span>}
				</div>
			</div>

			<div className={styles['status-tabs']} role="tablist" ref={listRef}>
				{STATUS_TABS.map((t) => (
					<button
						key={t.value}
						role="tab"
						aria-selected={status === t.value}
						className={`${styles['status-tab']} mono${status === t.value ? ` ${styles.active}` : ''}`}
						onClick={() => {
							setStatus(t.value);
							onFiltersChanged({ status: t.value });
						}}
					>
						{t.label}
					</button>
				))}
			</div>

			{/* Filter bar */}
			<div className={styles['filter-bar']}>
				<input
					type="text"
					className={`${styles['filter-search']} mono`}
					placeholder="Search name, email, company..."
					value={searchQuery}
					onChange={(e) => onSearchInput(e.target.value)}
				/>
				<label className={`${styles['toggle-label']} mono`}>
					<input
						type="checkbox"
						checked={selectedUsers.size === users.length && users.length > 0}
						onChange={toggleSelectAll}
					/>
					Select page
				</label>
				<span className={`${styles['filter-count']} mono`}>
					{listLoading ? 'loading…' : total === 0 ? '0 users' : `${pageStart}–${pageEnd} of ${total}`}
				</span>
			</div>

			{hasSelection && (
				<>
					<div className={styles['bulk-bar']}>
						<span className={`${styles['bulk-count']} mono`}>{selectedUsers.size} selected</span>
						<div className={styles['bulk-grant']}>
							<input
								type="number"
								step="0.5"
								className={`${styles['credit-input']} mono`}
								placeholder="hours"
								value={bulkHours}
								onChange={(e) => setBulkHours(e.target.value)}
								onKeyDown={(e) => {
									if (e.key === 'Enter') bulkGrantCredits();
								}}
							/>
							<button
								className={`${styles['btn-grant']} mono`}
								onClick={bulkGrantCredits}
								disabled={bulkInProgress}
							>
								{bulkInProgress ? '...' : 'GRANT TO ALL'}
							</button>
						</div>
						{bulkResult && (
							<span
								className={`${styles['grant-msg']} mono ${bulkResult.ok ? styles['grant-ok'] : styles['grant-err']}`}
							>
								{bulkResult.msg}
							</span>
						)}
						<button className={`${styles['btn-ghost']} mono ${styles['bulk-clear']}`} onClick={clearSelection}>
							Clear
						</button>
					</div>
					{bulkResult?.failures && bulkResult.failures.length > 0 && (
						<details className={styles['bulk-failures']}>
							<summary className="mono">
								Show {bulkResult.failures.length} failure{bulkResult.failures.length !== 1 ? 's' : ''}
							</summary>
							<ul className={`${styles['failure-list']} mono`}>
								{bulkResult.failures.map((f, i) => (
									<li key={i}>
										<span className={styles['failure-org']}>{f.org_id}</span>: {f.error}
									</li>
								))}
							</ul>
						</details>
					)}
				</>
			)}

			{/* User list */}
			<div className={styles['user-list']}>
				{users.map((u) => {
					const rowClass = [
						styles['user-row'],
						expandedUser === u.user_id ? styles.expanded : '',
						selectedUsers.has(u.user_id) ? styles.selected : '',
						u.banned ? styles.banned : u.tier === 'pending' ? styles.pending : '',
					]
						.filter(Boolean)
						.join(' ');
					return (
						<Fragment key={u.user_id}>
							<div
								className={rowClass}
								onClick={() => toggleExpand(u.user_id)}
								role="button"
								tabIndex={0}
								onKeyDown={(e) => {
									if (e.key === 'Enter' || e.key === ' ') {
										e.preventDefault();
										toggleExpand(u.user_id);
									}
								}}
							>
								<input
									type="checkbox"
									className={styles['row-check']}
									checked={selectedUsers.has(u.user_id)}
									onClick={(e) => toggleSelect(u.user_id, e)}
									onChange={() => {}}
								/>
								<span className={styles['tier-dot']} data-tier={u.tier}></span>
								<span className={styles['user-name']}>{displayName(u)}</span>
								<span className={`${styles['user-email']} mono`}>{u.email}</span>
								{u.company && <span className={`${styles['user-company']} mono`}>{u.company}</span>}
								<span className={`${styles['tier-badge']} mono`} data-tier={u.tier}>
									{u.tier === 'pending' ? 'pending confirmation' : u.tier}
								</span>
								{u.banned && (
									<span
										className={`${styles['banned-badge']} mono`}
										title={u.ban_reason ?? undefined}
									>
										BANNED{u.ban_reason ? `: ${u.ban_reason}` : ''}
									</span>
								)}
								<span className={styles['row-actions']}>
									{u.banned ? (
										<button
											className={`${styles['btn-unban-sm']} mono`}
											title="Unban this user"
											onClick={(e) => {
												e.stopPropagation();
												unbanUser(u);
											}}
											disabled={actionInProgress === u.user_id}
										>
											UNBAN
										</button>
									) : (
										canBan(u) && (
											<button
												className={`${styles['btn-ban-sm']} mono`}
												title="Ban this user"
												onClick={(e) => {
													e.stopPropagation();
													setBanTarget(u);
												}}
											>
												BAN
											</button>
										)
									)}
								</span>
								<span className={`${styles['user-date']} mono`}>{timeAgo(u.signed_up_at)}</span>
								<span className={`${styles['expand-icon']} mono`}>
									{expandedUser === u.user_id ? '▲' : '▼'}
								</span>
							</div>

							{expandedUser === u.user_id && (
								<div className={styles['user-detail']}>
									<div className={styles['detail-grid']}>
										<div className={styles['detail-section']}>
											<h4 className={`${styles['detail-title']} mono`}>PROFILE</h4>
											<div className={styles['detail-rows']}>
												<div className={styles['detail-row']}>
													<span className={styles['detail-label']}>Name</span>
													<span>{u.name || '—'}</span>
												</div>
												<div className={styles['detail-row']}>
													<span className={styles['detail-label']}>Email</span>
													<span className="mono">{u.email}</span>
												</div>
												<div className={styles['detail-row']}>
													<span className={styles['detail-label']}>Company</span>
													<span>{u.company || '—'}</span>
												</div>
												<div className={styles['detail-row']}>
													<span className={styles['detail-label']}>Role</span>
													<span>{u.role || '—'}</span>
												</div>
												<div className={styles['detail-row']}>
													<span className={styles['detail-label']}>Use case</span>
													<span>{u.use_case || '—'}</span>
												</div>
												<div className={styles['detail-row']}>
													<span className={styles['detail-label']}>Signed up</span>
													<span className="mono">{formatDate(u.signed_up_at)}</span>
												</div>
												{u.banned ? (
													<div className={styles['detail-row']}>
														<span className={styles['detail-label']}>Banned</span>
														<span className="mono">
															{formatDate(u.banned_at)}
															{u.banned_by ? ` by ${u.banned_by}` : ''}
														</span>
													</div>
												) : null}
											</div>
										</div>
										<div className={styles['detail-section']}>
											<h4 className={`${styles['detail-title']} mono`}>ORGANIZATIONS</h4>
											{u.orgs && u.orgs.length > 0 ? (
												<div className={styles['org-tags']}>
													{u.orgs.map((org) => (
														<span key={org.org_id} className={`${styles['org-tag']} mono`}>
															{org.name}
														</span>
													))}
												</div>
											) : (
												<span className={styles['detail-empty']}>No organizations</span>
											)}

											{activityLoading ? (
												<span className={`${styles['detail-empty']} mono`}>Loading activity...</span>
											) : userActivity ? (
												<>
													<h4
														className={`${styles['detail-title']} mono`}
														style={{ marginTop: 'var(--sp-3)' }}
													>
														ACTIVITY
													</h4>
													<div className={styles['detail-rows']}>
														<div className={styles['detail-row']}>
															<span className={styles['detail-label']}>Jobs submitted</span>
															<span className="mono">{userActivity.job_count ?? 0}</span>
														</div>
														<div className={styles['detail-row']}>
															<span className={styles['detail-label']}>Frames processed</span>
															<span className="mono">{userActivity.total_frames ?? 0}</span>
														</div>
														<div className={styles['detail-row']}>
															<span className={styles['detail-label']}>GPU time</span>
															<span className="mono">
																{((userActivity.total_gpu_seconds ?? 0) / 3600).toFixed(1)}h
															</span>
														</div>
													</div>
												</>
											) : null}
										</div>
									</div>
									<div className={styles['detail-actions']}>
										<label className={styles['tier-change']}>
											<span className={styles['detail-label']}>Set tier:</span>
											<select
												className={`${styles['filter-select']} mono`}
												value={u.tier}
												onChange={(e) => setTier(u.user_id, e.target.value)}
											>
												{TIERS.map((t) => (
													<option key={t} value={t}>
														{t}
													</option>
												))}
											</select>
										</label>
										{u.orgs && u.orgs.length > 0 && (
											<div className={styles['credit-grant']}>
												<span className={styles['detail-label']}>Credits:</span>
												<input
													type="number"
													step="0.5"
													className={`${styles['credit-input']} mono`}
													placeholder="hours"
													value={grantHours}
													onChange={(e) => setGrantHours(e.target.value)}
													onKeyDown={(e) => {
														if (e.key === 'Enter' && u.orgs?.[0]) grantCredits(u.orgs[0].org_id);
													}}
												/>
												<button
													className={`${styles['btn-grant']} mono`}
													onClick={() => grantCredits(u.orgs![0].org_id)}
													disabled={grantInProgress}
												>
													{grantInProgress ? '...' : 'GRANT'}
												</button>
												{grantResult && (
													<span
														className={`${styles['grant-msg']} mono ${grantResult.ok ? styles['grant-ok'] : styles['grant-err']}`}
													>
														{grantResult.msg}
													</span>
												)}
											</div>
										)}
									</div>
								</div>
							)}
						</Fragment>
					);
				})}
				{!listLoading && users.length === 0 && (
					<div className={`${styles['empty-row']} mono`}>No users match the current filters.</div>
				)}
			</div>

			{/* Pagination controls */}
			<div className={styles['pagination-bar']}>
				<label className={`${styles['toggle-label']} mono`}>
					Rows
					<select
						className={`${styles['filter-select']} mono`}
						value={pageSize}
						onChange={(e) => {
							const n = Number(e.target.value);
							setPageSize(n);
							onFiltersChanged({ pageSize: n });
						}}
					>
						{PAGE_SIZES.map((n) => (
							<option key={n} value={n}>
								{n}
							</option>
						))}
					</select>
				</label>
				<div className={styles['pagination-controls']}>
					<button
						className={`${styles['btn-ghost']} mono`}
						onClick={() => goToPage(1)}
						disabled={page <= 1 || listLoading}
					>
						« First
					</button>
					<button
						className={`${styles['btn-ghost']} mono`}
						onClick={() => goToPage(page - 1)}
						disabled={page <= 1 || listLoading}
					>
						‹ Prev
					</button>
					<span className={`${styles['pagination-status']} mono`}>
						Page {page} / {totalPages}
					</span>
					<button
						className={`${styles['btn-ghost']} mono`}
						onClick={() => goToPage(page + 1)}
						disabled={page >= totalPages || listLoading}
					>
						Next ›
					</button>
					<button
						className={`${styles['btn-ghost']} mono`}
						onClick={() => goToPage(totalPages)}
						disabled={page >= totalPages || listLoading}
					>
						Last »
					</button>
				</div>
			</div>
		</>
	);
}
