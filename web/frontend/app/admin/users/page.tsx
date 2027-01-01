'use client';

import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { adminFetch } from '../adminFetch';
import { getStoredUser } from '@/lib/auth';
import { formatCreditsLeft, formatGrantResult } from '@/lib/credits';
import ConfirmDialog from '@/components/ConfirmDialog';
import ContextMenu, { type MenuItem } from '@/components/ContextMenu';
import { EmptyState, LoadError, LoadingState } from '@/components/AsyncState';
import UserOverview from './UserOverview';
import BanDialog from './BanDialog';
import FlagReasons from './FlagReasons';
import { displayName, timeAgo, type Overview, type UserRecord } from './types';
import { Tabs, TierBadge, tierLabel } from '@/components/page';
import styles from './page.module.css';

/* eslint-disable @typescript-eslint/no-explicit-any */

interface GrantResult {
	msg: string;
	ok: boolean;
	failures?: { org_id: string; error: string }[];
}

interface UserActivityCredit {
	org_id: string;
	org_name: string;
	personal: boolean;
	available_seconds: number | null;
	contributed_seconds: number;
	consumed_seconds: number;
}

interface UserActivity {
	credits: UserActivityCredit[];
	credit_ratio: number;
	totals: {
		contributed_hours: number;
		consumed_hours: number;
	};
	jobs: {
		total: number;
		completed: number;
		failed: number;
		running: number;
		frames: number;
	};
}

interface RowMenuState {
	user: UserRecord;
	x: number;
	y: number;
	trigger: HTMLElement;
}

const TIERS = ['pending', 'member', 'contributor', 'org_admin', 'platform_admin'];
const PAGE_SIZES = [25, 50, 100, 200];
const STATUS_TABS = [
	{ value: 'all', label: 'All' },
	{ value: 'active', label: 'Active' },
	{ value: 'pending', label: 'Pending confirmation' },
	{ value: 'flagged', label: 'Flagged' },
	{ value: 'banned', label: 'Banned' },
];

function formatDate(ts: number | null | undefined): string {
	if (!ts) return '—';
	return new Date(ts * 1000).toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' });
}

function getStatusMeta(u: UserRecord): { key: 'banned' | 'pending' | 'active'; label: string } {
	if (u.banned) return { key: 'banned', label: 'Banned' };
	if (u.tier === 'pending') return { key: 'pending', label: 'Pending confirmation' };
	return { key: 'active', label: 'Active' };
}

export default function AdminUsersPage() {
	const [users, setUsers] = useState<UserRecord[]>([]);
	const [loading, setLoading] = useState(true);
	const [loadError, setLoadError] = useState<string | null>(null);
	const [listError, setListError] = useState<string | null>(null);
	const [actionInProgress, setActionInProgress] = useState<string | null>(null);
	const [searchQuery, setSearchQuery] = useState('');
	const [status, setStatus] = useState('all');
	const [overview, setOverview] = useState<Overview | null>(null);
	const [banTarget, setBanTarget] = useState<UserRecord | null>(null);
	const [banReturnFocus, setBanReturnFocus] = useState<HTMLElement | null>(null);
	const [unbanTarget, setUnbanTarget] = useState<UserRecord | null>(null);
	const [menu, setMenu] = useState<RowMenuState | null>(null);
	const [statusMessage, setStatusMessage] = useState('');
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
	const listRequestId = useRef(0);

	// Expandable user detail
	const [expandedUser, setExpandedUser] = useState<string | null>(null);
	const expandedUserRef = useRef<string | null>(null);
	const activityRequestId = useRef(0);
	const [userActivity, setUserActivity] = useState<{ userId: string; data: UserActivity } | null>(null);
	const [activityLoading, setActivityLoading] = useState(false);
	const [activityError, setActivityError] = useState<string | null>(null);

	// Credit grant (single user)
	const [grantOrgId, setGrantOrgId] = useState('');
	const [grantHours, setGrantHours] = useState('');
	const [grantInProgressFor, setGrantInProgressFor] = useState<string | null>(null);
	const [grantResult, setGrantResult] = useState<{ msg: string; ok: boolean } | null>(null);

	// Bulk selection
	const [selectedUsers, setSelectedUsers] = useState<Set<string>>(new Set());
	const [bulkHours, setBulkHours] = useState('');
	const [bulkInProgress, setBulkInProgress] = useState(false);
	const [bulkResult, setBulkResult] = useState<GrantResult | null>(null);

	const [actionError, setActionError] = useState<string | null>(null);

	const hasSelection = selectedUsers.size > 0;
	const hasFilters = status !== 'all' || searchQuery.trim() !== '';
	const flagsByUser = useMemo(
		() => new Map(overview?.flagged.map((f) => [f.user.user_id, f.reasons])),
		[overview],
	);
	const totalPages = Math.max(1, Math.ceil(total / pageSize));
	const pageStart = total === 0 ? 0 : (page - 1) * pageSize + 1;
	const pageEnd = Math.min(page * pageSize, total);

	// The list query takes explicit params so callers can load with just-changed
	// values rather than waiting for React state updates to commit.
	const loadUsers = useCallback(
		async (p: { page: number; pageSize: number; status: string; q: string }) => {
			const requestId = ++listRequestId.current;
			setListLoading(true);
			setListError(null);
			try {
				const params = new URLSearchParams();
				params.set('status', p.status);
				params.set('page', String(p.page));
				params.set('page_size', String(p.pageSize));
				if (p.q.trim()) params.set('q', p.q.trim());
				const res = await adminFetch(`/api/admin/users?${params.toString()}`);
				if (requestId === listRequestId.current) {
					setUsers(res.users);
					setTotal(res.total ?? res.users.length);
				}
			} catch (e) {
				if (requestId === listRequestId.current) {
					const msg = e instanceof Error ? e.message : String(e);
					setListError(msg);
				}
				throw e;
			} finally {
				if (requestId === listRequestId.current) setListLoading(false);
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

	const loadInitial = useCallback(async () => {
		setLoading(true);
		setLoadError(null);
		setActionError(null);
		setMyId(getStoredUser()?.id ?? null);
		const [usersRes, overviewRes] = await Promise.allSettled([
			loadUsers({ page: 1, pageSize: 50, status: 'all', q: '' }),
			loadOverview(),
		]);
		if (usersRes.status === 'rejected') {
			const msg = usersRes.reason instanceof Error ? usersRes.reason.message : String(usersRes.reason);
			setLoadError(msg);
		} else if (overviewRes.status === 'rejected') {
			const msg = overviewRes.reason instanceof Error ? overviewRes.reason.message : String(overviewRes.reason);
			setActionError(`Could not load overview: ${msg}`);
		}
		setLoading(false);
	}, [loadUsers, loadOverview]);

	useEffect(() => {
		loadInitial();
	}, [loadInitial]);

	useEffect(() => {
		return () => {
			if (searchDebounce.current) clearTimeout(searchDebounce.current);
		};
	}, []);

	function getTabCount(tabValue: string): number | null {
		if (!overview) return null;
		const { total: totalCount, pending, banned } = overview.counts;
		switch (tabValue) {
			case 'all':
				return totalCount;
			case 'active':
				return Math.max(0, totalCount - pending - banned);
			case 'pending':
				return pending;
			case 'flagged':
				return overview.flagged.length;
			case 'banned':
				return banned;
			default:
				return null;
		}
	}

	function toggleSelect(userId: string) {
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
			const msg = `${sign}${hours}h granted to ${res.granted} org${res.granted !== 1 ? 's' : ''}${res.failed ? `, ${res.failed} failed` : ''}`;
			setBulkResult({
				msg,
				ok: res.failed === 0,
				failures: failures.length > 0 ? failures : undefined,
			});
			setStatusMessage(msg);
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
		setMenu(null);
		loadUsers(p).catch(() => {});
	}

	function resetFilters() {
		if (searchDebounce.current) clearTimeout(searchDebounce.current);
		setSearchQuery('');
		setStatus('all');
		onFiltersChanged({ status: 'all', q: '' });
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
		setMenu(null);
		loadUsers({ ...current(), page: nextPage }).catch(() => {});
	}

	function canBan(u: UserRecord): boolean {
		return !u.banned && u.tier !== 'platform_admin' && u.user_id !== myId;
	}

	function openBanDialog(u: UserRecord, trigger?: HTMLElement | null) {
		setBanReturnFocus(trigger ?? null);
		setBanTarget(u);
	}

	async function banUser(u: UserRecord, reason: string) {
		await adminFetch(`/api/admin/users/${encodeURIComponent(u.user_id)}/ban`, {
			method: 'POST',
			body: JSON.stringify({ reason }),
		});
		setBanTarget(null);
		setActionError(null);
		setStatusMessage(`Banned ${displayName(u)}.`);
		await refreshAll();
	}

	async function unbanUser(u: UserRecord) {
		setActionInProgress(u.user_id);
		setActionError(null);
		try {
			await adminFetch(`/api/admin/users/${encodeURIComponent(u.user_id)}/unban`, { method: 'POST' });
			setUnbanTarget(null);
			setStatusMessage(`Unbanned ${displayName(u)}.`);
			await refreshAll();
		} finally {
			setActionInProgress(null);
		}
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

	async function setTier(u: UserRecord, tier: string) {
		setActionInProgress(u.user_id);
		setActionError(null);
		try {
			await adminFetch(`/api/admin/users/${encodeURIComponent(u.user_id)}/tier`, {
				method: 'POST',
				body: JSON.stringify({ tier }),
			});
			setStatusMessage(`Updated tier for ${displayName(u)} to ${tierLabel(tier)}.`);
			await refreshAll();
		} catch (e) {
			setActionError(e instanceof Error ? e.message : String(e));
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

	const loadActivity = useCallback(async (userId: string, opts?: { silent?: boolean }) => {
		const requestId = ++activityRequestId.current;
		const silent = opts?.silent === true;
		const isCurrent = () =>
			requestId === activityRequestId.current && expandedUserRef.current === userId;
		if (!silent) {
			setActivityLoading(true);
			setActivityError(null);
		}
		try {
			const data = (await adminFetch(`/api/admin/users/${encodeURIComponent(userId)}/activity`)) as UserActivity;
			if (isCurrent()) {
				setUserActivity({ userId, data });
				setActivityError(null);
			}
		} catch (e) {
			if (isCurrent() && !silent) {
				setActivityError(e instanceof Error ? e.message : 'Failed to load activity');
			}
		} finally {
			if (isCurrent() && !silent) {
				setActivityLoading(false);
			}
		}
	}, []);

	async function grantCredits(userId: string, orgId: string) {
		if (!orgId) return;
		const hours = parseFloat(grantHours);
		if (!hours || isNaN(hours)) {
			if (expandedUserRef.current === userId) {
				setGrantResult({ msg: 'Enter a valid number of hours', ok: false });
			}
			return;
		}
		setGrantInProgressFor(userId);
		if (expandedUserRef.current === userId) setGrantResult(null);
		try {
			const res = (await adminFetch('/api/admin/credits/grant', {
				method: 'POST',
				body: JSON.stringify({ org_id: orgId, hours }),
			})) as { available_seconds: number | null };
			const msg = formatGrantResult(hours, res.available_seconds);
			setStatusMessage(msg);
			if (expandedUserRef.current === userId) {
				setGrantResult({ msg, ok: true });
				setGrantHours('');
				setUserActivity((prev) =>
					prev && prev.userId === userId
						? {
								userId: prev.userId,
								data: {
									...prev.data,
									credits: prev.data.credits.map((c) =>
										c.org_id === orgId ? { ...c, available_seconds: res.available_seconds } : c,
									),
								},
							}
						: prev,
				);
				void loadActivity(userId, { silent: true });
			}
		} catch (e) {
			if (expandedUserRef.current === userId) {
				setGrantResult({ msg: e instanceof Error ? e.message : 'Failed', ok: false });
			}
		} finally {
			setGrantInProgressFor((cur) => (cur === userId ? null : cur));
		}
	}

	async function toggleExpand(userId: string) {
		if (expandedUser === userId) {
			activityRequestId.current++;
			expandedUserRef.current = null;
			setExpandedUser(null);
			setUserActivity(null);
			setActivityLoading(false);
			setActivityError(null);
			return;
		}
		expandedUserRef.current = userId;
		setExpandedUser(userId);
		setGrantOrgId('');
		setGrantHours('');
		setGrantResult(null);
		setUserActivity(null);
		setActivityError(null);
		await loadActivity(userId);
	}

	function handleRowClick(e: React.MouseEvent, userId: string) {
		const target = e.target as HTMLElement | null;
		if (target?.closest('button, input, select, textarea, a, label, [role="menuitem"]')) return;
		toggleExpand(userId);
	}

	function openRowMenu(u: UserRecord, trigger: HTMLButtonElement) {
		if (menu?.user.user_id === u.user_id) {
			setMenu(null);
			return;
		}
		const rect = trigger.getBoundingClientRect();
		setMenu({
			user: u,
			x: Math.max(8, rect.right - 180),
			y: rect.bottom + 4,
			trigger,
		});
	}

	const menuItems: MenuItem[] = menu
		? [
				{
					label: expandedUser === menu.user.user_id ? 'Hide details' : 'View details',
					action: () => toggleExpand(menu.user.user_id),
				},
				...(canBan(menu.user)
					? [
							{ label: '---' },
							{
								label: 'Ban user…',
								danger: true,
								action: () => openBanDialog(menu.user, menu.trigger),
							},
						]
					: menu.user.banned
						? [
								{ label: '---' },
								{
									label: 'Unban user…',
									action: () => setUnbanTarget(menu.user),
								},
							]
						: []),
			]
		: [];

	if (loading) {
		return <LoadingState label="Loading users" rows={6} />;
	}

	if (loadError) {
		return (
			<LoadError
				title="Could not load users"
				message={loadError}
				onRetry={loadInitial}
			/>
		);
	}

	return (
		<>
			<div role="status" aria-live="polite" className={styles['sr-only']}>
				{statusMessage}
			</div>

			{actionError && (
				<div className={styles['action-error']} role="alert">
					<span>{actionError}</span>
					<button
						type="button"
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
					onFocusUser={focusUser}
				/>
			)}

			{banTarget && (
				<BanDialog
					user={banTarget}
					returnFocusTo={banReturnFocus}
					onCancel={() => setBanTarget(null)}
					onConfirm={(r) => banUser(banTarget, r)}
				/>
			)}

			{unbanTarget && (
				<ConfirmDialog
					title={`Unban ${displayName(unbanTarget)}?`}
					body={
						<span>
							Restore account access for <strong>{unbanTarget.email}</strong>.
						</span>
					}
					confirmLabel="Unban user"
					cancelLabel="Cancel"
					onCancel={() => setUnbanTarget(null)}
					onConfirm={() => unbanUser(unbanTarget)}
				/>
			)}

			<ContextMenu
				items={menuItems}
				x={menu?.x ?? 0}
				y={menu?.y ?? 0}
				visible={Boolean(menu)}
				onVisibleChange={(v) => {
					if (!v) setMenu(null);
				}}
			/>

			{/* Invite link generator */}
			<div className={styles['invite-section']}>
				<div className={styles['invite-row']}>
					<button
						type="button"
						className={styles['btn-ghost']}
						onClick={generateInvite}
						disabled={inviteGenerating}
					>
						{inviteGenerating ? 'Generating...' : '+ Generate invite link'}
					</button>
					{inviteUrl && (
						<div className={styles['invite-result']}>
							<input
								type="text"
								readOnly
								value={inviteUrl}
								aria-label="Generated invite link"
								className={styles['invite-input']}
							/>
							<button
								type="button"
								className={styles['btn-copy']}
								onClick={() => navigator.clipboard.writeText(inviteUrl)}
							>
								Copy
							</button>
						</div>
					)}
					{inviteError && <span className={styles['invite-error']}>{inviteError}</span>}
				</div>
			</div>

			<div ref={listRef}>
				<Tabs
					label="Filter users"
					tabs={STATUS_TABS.map((t) => ({ ...t, count: getTabCount(t.value) }))}
					value={status}
					onChange={(value) => {
						setStatus(value);
						onFiltersChanged({ status: value });
					}}
				/>
			</div>

			{/* Filter bar */}
			<div className={styles['filter-bar']}>
				<input
					type="text"
					className={styles['filter-search']}
					aria-label="Search users"
					placeholder="Search name, email, company..."
					value={searchQuery}
					onChange={(e) => onSearchInput(e.target.value)}
				/>
				<label className={styles['toggle-label']}>
					<input
						type="checkbox"
						checked={selectedUsers.size === users.length && users.length > 0}
						onChange={toggleSelectAll}
					/>
					Select page
				</label>
				<span className={styles['filter-count']}>
					{listLoading ? 'Loading…' : total === 0 ? '0 users' : `${pageStart}–${pageEnd} of ${total}`}
				</span>
			</div>

			{hasSelection && (
				<>
					<div className={styles['bulk-bar']}>
						<span className={styles['bulk-count']}>{selectedUsers.size} selected</span>
						<div className={styles['bulk-grant']}>
							<input
								type="number"
								step="0.5"
								className={styles['credit-input']}
								aria-label="Hours to grant to selected users"
								placeholder="hours"
								value={bulkHours}
								onChange={(e) => setBulkHours(e.target.value)}
								onKeyDown={(e) => {
									if (e.key === 'Enter') bulkGrantCredits();
								}}
							/>
							<button
								type="button"
								className={styles['btn-grant']}
								onClick={bulkGrantCredits}
								disabled={bulkInProgress}
							>
								{bulkInProgress ? '...' : 'Grant to all'}
							</button>
						</div>
						{bulkResult && (
							<span
								className={`${styles['grant-msg']} ${bulkResult.ok ? styles['grant-ok'] : styles['grant-err']}`}
							>
								{bulkResult.msg}
							</span>
						)}
						<button
							type="button"
							className={`${styles['btn-ghost']} ${styles['bulk-clear']}`}
							onClick={clearSelection}
						>
							Clear
						</button>
					</div>
					{bulkResult?.failures && bulkResult.failures.length > 0 && (
						<details className={styles['bulk-failures']}>
							<summary>
								Show {bulkResult.failures.length} failure{bulkResult.failures.length !== 1 ? 's' : ''}
							</summary>
							<ul className={styles['failure-list']}>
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
			<div
				className={`${styles['user-list']}${listLoading && users.length > 0 ? ` ${styles['list-busy']}` : ''}`}
				role="table"
				aria-label="Users"
				aria-busy={listLoading}
			>
				<div role="rowgroup">
					<div className={styles['list-head']} role="row">
						<span className={styles['cell-check']} role="columnheader">
							<span className={styles['sr-only']}>Select</span>
						</span>
						<span className={styles['cell-user']} role="columnheader">User</span>
						<span className={styles['cell-tier']} role="columnheader">Tier</span>
						<span className={styles['cell-status']} role="columnheader">Status</span>
						<span className={styles['cell-joined']} role="columnheader">Joined</span>
						<span className={styles['cell-actions']} role="columnheader">
							<span className={styles['sr-only']}>Actions</span>
						</span>
						<span className={styles['cell-expand']} role="columnheader">
							<span className={styles['sr-only']}>Details</span>
						</span>
					</div>
				</div>

				<div role="rowgroup" className={styles['row-body']}>
					{listError && (
						<div className={styles['list-state']} role="row">
							<div role="cell" aria-colspan={7}>
								<LoadError
									title="Could not load users"
									message={listError}
									onRetry={() => reload()}
								/>
							</div>
						</div>
					)}

					{!listError && listLoading && users.length === 0 && (
						<div className={styles['list-state']} role="row">
							<div role="cell" aria-colspan={7}>
								<LoadingState label="Loading users" rows={5} />
							</div>
						</div>
					)}

					{!listError && !listLoading && users.length === 0 && (
						<div role="row">
							<div role="cell" aria-colspan={7}>
								<EmptyState
									title={
										status === 'flagged' && !searchQuery.trim()
											? 'No suspicious accounts'
											: hasFilters
												? 'No users match the current filters'
												: 'No users yet'
									}
									hint={
										status === 'flagged' && !searchQuery.trim()
											? 'Accounts that look automated or duplicated show up here.'
											: hasFilters
											? 'Try a different status tab or clear your search.'
											: 'Generate an invite link above to add users.'
									}
									action={
										hasFilters ? (
											<button
												type="button"
												className={styles['btn-ghost']}
												onClick={resetFilters}
											>
												Reset filters
											</button>
										) : undefined
									}
								/>
							</div>
						</div>
					)}

					{!listError &&
						users.map((u) => {
							const name = displayName(u);
							const isExpanded = expandedUser === u.user_id;
							const isSelected = selectedUsers.has(u.user_id);
							const isMenuOpen = menu?.user.user_id === u.user_id;
							const statusMeta = getStatusMeta(u);
							const flags = flagsByUser.get(u.user_id);
							const currentActivity =
								isExpanded && userActivity?.userId === u.user_id ? userActivity.data : null;
							const activityCredits = currentActivity?.credits ?? [];
							const grantOrgs = activityCredits.map((c) => ({
								org_id: c.org_id,
								name: c.org_name,
								personal: c.personal,
								available_seconds: c.available_seconds,
							}));
							const defaultGrantOrgId =
								grantOrgs.find((o) => o.personal)?.org_id ?? grantOrgs[0]?.org_id ?? '';
							const selectedGrantOrgId =
								isExpanded && grantOrgId && grantOrgs.some((o) => o.org_id === grantOrgId)
									? grantOrgId
									: defaultGrantOrgId;
							const selectedGrantOrg =
								grantOrgs.find((o) => o.org_id === selectedGrantOrgId) ?? null;
							const selectedBalance = selectedGrantOrg
								? (formatCreditsLeft(selectedGrantOrg.available_seconds) ?? 'No limit')
								: null;
							const grantReady =
								currentActivity !== null && grantOrgs.length > 0 && Boolean(selectedGrantOrgId);
							const showGrantControls =
								currentActivity !== null ? grantOrgs.length > 0 : Boolean(u.orgs && u.orgs.length > 0);
							const isGranting = grantInProgressFor === u.user_id;
							const parsedGrantHours = parseFloat(grantHours);
							const creditRatio = currentActivity?.credit_ratio;
							const grantHint =
								grantReady &&
								grantHours.trim() !== '' &&
								Number.isFinite(parsedGrantHours) &&
								parsedGrantHours !== 0 &&
								creditRatio != null &&
								creditRatio !== 0 &&
								creditRatio !== 1
									? `${parsedGrantHours > 0 ? 'Adds' : 'Removes'} ${Number(Math.abs(parsedGrantHours * creditRatio).toFixed(2))}h of use`
									: null;
							const rowClass = [
								styles['user-row'],
								isExpanded ? styles.expanded : '',
								isSelected ? styles.selected : '',
								u.banned ? styles.banned : u.tier === 'pending' ? styles.pending : '',
							]
								.filter(Boolean)
								.join(' ');
							return (
								<Fragment key={u.user_id}>
									<div
										className={rowClass}
										role="row"
										onClick={(e) => handleRowClick(e, u.user_id)}
									>
										<label
											className={styles['cell-check']}
											role="cell"
											onClick={(e) => e.stopPropagation()}
										>
											<input
												type="checkbox"
												className={styles['row-check']}
												aria-label={`Select ${name}`}
												checked={isSelected}
												onChange={() => toggleSelect(u.user_id)}
											/>
										</label>

										<div className={styles['cell-user']} role="cell">
											<span className={styles['tier-dot']} data-tier={u.tier} aria-hidden="true" />
											<div className={styles['user-identity']}>
												<span className={styles['user-name']}>{name}</span>
												<span className={styles['user-email']}>{u.email}</span>
											</div>
										</div>

										<div className={styles['cell-tier']} role="cell">
											<TierBadge tier={u.tier} />
										</div>

										<div className={styles['cell-status']} role="cell">
											<span className={styles['status-badge']} data-status={statusMeta.key}>
												{statusMeta.label}
											</span>
											{flags && (
												<span className={styles['status-badge']} data-status="flagged">
													Flagged
												</span>
											)}
										</div>

										<div className={styles['cell-joined']} role="cell">
											<span
												className={styles['user-date']}
												title={formatDate(u.signed_up_at)}
											>
												{timeAgo(u.signed_up_at)}
											</span>
										</div>

										<div className={styles['cell-actions']} role="cell">
											<button
												type="button"
												className={styles['btn-actions']}
												aria-label={`Actions for ${name}`}
												aria-haspopup="menu"
												aria-expanded={isMenuOpen}
												disabled={actionInProgress === u.user_id}
												onClick={(e) => {
													e.stopPropagation();
													openRowMenu(u, e.currentTarget);
												}}
											>
												<span aria-hidden="true">⋯</span>
											</button>
										</div>

										<div className={styles['cell-expand']} role="cell">
											<button
												type="button"
												className={styles['btn-expand']}
												aria-expanded={isExpanded}
												aria-controls={`user-detail-${u.user_id}`}
												aria-label={`${isExpanded ? 'Collapse' : 'Expand'} details for ${name}`}
												onClick={(e) => {
													e.stopPropagation();
													toggleExpand(u.user_id);
												}}
											>
												<span aria-hidden="true">{isExpanded ? '▲' : '▼'}</span>
											</button>
										</div>
									</div>

									{flags && status === 'flagged' && (
										<div className={styles['flag-row']} role="row">
											<div role="cell" aria-colspan={7}>
												<FlagReasons reasons={flags} lookup={lookupUser} onFocusUser={focusUser} />
											</div>
										</div>
									)}

									{isExpanded && (
										<div
											id={`user-detail-${u.user_id}`}
											className={styles['user-detail']}
											role="row"
										>
											<div role="cell" aria-colspan={7}>
												{flags && status !== 'flagged' && (
													<div className={styles['detail-flags']}>
														<h4 className={styles['detail-title']}>Why this account is flagged</h4>
														<FlagReasons reasons={flags} lookup={lookupUser} onFocusUser={focusUser} />
													</div>
												)}
												<div className={styles['detail-grid']}>
													<div className={styles['detail-section']}>
														<h4 className={styles['detail-title']}>Profile</h4>
														<div className={styles['detail-rows']}>
															<div className={styles['detail-row']}>
																<span className={styles['detail-label']}>Name</span>
																<span className={styles['detail-value']}>{u.name || '—'}</span>
															</div>
															<div className={styles['detail-row']}>
																<span className={styles['detail-label']}>Email</span>
																<span className={styles['detail-value']}>{u.email}</span>
															</div>
															<div className={styles['detail-row']}>
																<span className={styles['detail-label']}>Company</span>
																<span className={styles['detail-value']}>{u.company || '—'}</span>
															</div>
															<div className={styles['detail-row']}>
																<span className={styles['detail-label']}>Role</span>
																<span className={styles['detail-value']}>{u.role || '—'}</span>
															</div>
															<div className={styles['detail-row']}>
																<span className={styles['detail-label']}>Use case</span>
																<span className={styles['detail-value']}>{u.use_case || '—'}</span>
															</div>
															<div className={styles['detail-row']}>
																<span className={styles['detail-label']}>Signed up</span>
																<span className={styles['detail-value']}>
																	{formatDate(u.signed_up_at)}
																</span>
															</div>
															{u.banned ? (
																<>
																	<div className={styles['detail-row']}>
																		<span className={styles['detail-label']}>Banned</span>
																		<span className={styles['detail-value']}>
																			{formatDate(u.banned_at)}
																			{u.banned_by ? ` by ${u.banned_by}` : ''}
																		</span>
																	</div>
																	<div className={styles['detail-row']}>
																		<span className={styles['detail-label']}>Ban reason</span>
																		<span className={styles['detail-value']}>
																			{u.ban_reason || '—'}
																		</span>
																	</div>
																</>
															) : null}
														</div>
													</div>
													<div className={styles['detail-section']}>
														<h4 className={styles['detail-title']}>Organizations</h4>
														{u.orgs && u.orgs.length > 0 ? (
															<div className={styles['org-tags']}>
																{u.orgs.map((org) => (
																	<span key={org.org_id} className={styles['org-tag']}>
																		{org.name}
																	</span>
																))}
															</div>
														) : (
															<span className={styles['detail-empty']}>No organizations</span>
														)}

														<h4
															className={styles['detail-title']}
															style={{ marginTop: 'var(--sp-3)' }}
														>
															Activity
														</h4>
														{activityLoading ? (
															<LoadingState label="Loading activity" rows={2} />
														) : activityError ? (
															<LoadError
																title="Could not load activity"
																message={activityError}
																onRetry={() => loadActivity(u.user_id)}
															/>
														) : currentActivity ? (
															<div className={styles['detail-rows']}>
																<div className={styles['detail-row']}>
																	<span className={styles['detail-label']}>Jobs submitted</span>
																	<span className={styles['detail-value']}>
																		{currentActivity.jobs.total}
																	</span>
																</div>
																<div className={styles['detail-row']}>
																	<span className={styles['detail-label']}>Frames processed</span>
																	<span className={styles['detail-value']}>
																		{currentActivity.jobs.frames}
																	</span>
																</div>
																<div className={styles['detail-row']}>
																	<span className={styles['detail-label']}>GPU time used by their organizations</span>
																	<span className={styles['detail-value']}>
																		{currentActivity.totals.consumed_hours.toFixed(1)}h
																	</span>
																</div>
															</div>
														) : null}
													</div>
												</div>
												<div className={styles['detail-actions']}>
													<label className={styles['tier-change']}>
														<span className={styles['detail-label']}>Set tier:</span>
														<select
															className={styles['filter-select']}
															value={u.tier}
															disabled={actionInProgress === u.user_id}
															onChange={(e) => setTier(u, e.target.value)}
														>
															{TIERS.map((t) => (
																<option key={t} value={t}>
																	{t}
																</option>
															))}
														</select>
													</label>
													{showGrantControls && (
														<div className={styles['credit-grant']}>
															<span className={styles['detail-label']}>Credits:</span>
															{grantOrgs.length > 1 && (
																<select
																	className={styles['filter-select']}
																	aria-label={`Organization for ${name}`}
																	value={selectedGrantOrgId}
																	disabled={!grantReady || isGranting}
																	onChange={(e) => {
																		setGrantOrgId(e.target.value);
																		setGrantResult(null);
																	}}
																>
																	{grantOrgs.map((org) => (
																		<option key={org.org_id} value={org.org_id}>
																			{`${org.name} (${formatCreditsLeft(org.available_seconds) ?? 'No limit'})`}
																		</option>
																	))}
																</select>
															)}
															<input
																type="number"
																step="0.5"
																className={styles['credit-input']}
																aria-label={`Hours to grant to ${name}`}
																placeholder="hours"
																value={grantHours}
																disabled={!grantReady || isGranting}
																onChange={(e) => setGrantHours(e.target.value)}
																onKeyDown={(e) => {
																	if (e.key === 'Enter' && grantReady && !isGranting) {
																		grantCredits(u.user_id, selectedGrantOrgId);
																	}
																}}
															/>
															{selectedBalance && (
																<span className={styles['credit-left']}>{selectedBalance}</span>
															)}
															<button
																type="button"
																className={styles['btn-grant']}
																onClick={() => grantCredits(u.user_id, selectedGrantOrgId)}
																disabled={!grantReady || isGranting}
															>
																{isGranting ? '...' : 'Grant'}
															</button>
															{grantHint && (
																<span className={styles['grant-hint']}>{grantHint}</span>
															)}
															{grantResult && (
																<span
																	className={`${styles['grant-msg']} ${grantResult.ok ? styles['grant-ok'] : styles['grant-err']}`}
																>
																	{grantResult.msg}
																</span>
															)}
														</div>
													)}
												</div>
											</div>
										</div>
									)}
								</Fragment>
							);
						})}
				</div>
			</div>

			{/* Pagination controls */}
			<div className={styles['pagination-bar']}>
				<label className={styles['toggle-label']}>
					Rows
					<select
						className={styles['filter-select']}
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
						type="button"
						className={styles['btn-ghost']}
						onClick={() => goToPage(1)}
						disabled={page <= 1 || listLoading}
					>
						« First
					</button>
					<button
						type="button"
						className={styles['btn-ghost']}
						onClick={() => goToPage(page - 1)}
						disabled={page <= 1 || listLoading}
					>
						‹ Prev
					</button>
					<span className={styles['pagination-status']}>
						Page {page} / {totalPages}
					</span>
					<button
						type="button"
						className={styles['btn-ghost']}
						onClick={() => goToPage(page + 1)}
						disabled={page >= totalPages || listLoading}
					>
						Next ›
					</button>
					<button
						type="button"
						className={styles['btn-ghost']}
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
