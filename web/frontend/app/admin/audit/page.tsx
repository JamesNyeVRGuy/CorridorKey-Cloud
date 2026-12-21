'use client';

import { Suspense, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useSearchParams } from 'next/navigation';
import { adminFetch } from '../adminFetch';
import styles from './page.module.css';

interface AuditEntry {
	id: number;
	timestamp: string;
	actor_user_id: string;
	action: string;
	target_type: string;
	target_id: string;
	details: unknown;
	ip_address: string;
}

interface Filters {
	action: string;
	actor: string;
	q: string;
	from: string;
	to: string;
}

const PAGE_SIZE = 50;
const MAX_ACTORS = 50;
const DETAIL_INLINE_LIMIT = 120;
const EMPTY_FILTERS: Filters = { action: '', actor: '', q: '', from: '', to: '' };

function formatTime(ts: string): string {
	if (!ts) return '—';
	return new Date(ts).toLocaleString('en-US', {
		year: 'numeric',
		month: 'short',
		day: 'numeric',
		hour: '2-digit',
		minute: '2-digit',
	});
}

function formatFullTime(ts: string): string {
	if (!ts) return '';
	return new Date(ts).toLocaleString(undefined, { dateStyle: 'full', timeStyle: 'long' });
}

function actionLabel(action: string): string {
	const text = action.replace(/[._]+/g, ' ').trim();
	return text ? text.charAt(0).toUpperCase() + text.slice(1) : action;
}

function localDayStart(date: string, addDays = 0): string | null {
	const d = new Date(`${date}T00:00`);
	if (Number.isNaN(d.getTime())) return null;
	d.setDate(d.getDate() + addDays);
	return d.toISOString();
}

function formatValue(v: unknown): string {
	if (v === null || v === undefined) return '—';
	if (typeof v === 'object') return JSON.stringify(v);
	return String(v);
}

function Details({ details, ip }: { details: unknown; ip: string }) {
	const hasDetails = details !== null && details !== undefined && details !== '';
	let summary = '';
	if (hasDetails) {
		if (typeof details === 'object' && !Array.isArray(details)) {
			summary = Object.entries(details as Record<string, unknown>)
				.map(([k, v]) => `${k}: ${formatValue(v)}`)
				.join(', ');
		} else {
			summary = formatValue(details);
		}
	}
	const ipText = ip ? `ip: ${ip}` : '';
	if (!summary && !ipText) return <>—</>;
	const full = [summary, ipText].filter(Boolean).join(', ');
	if (full.length <= DETAIL_INLINE_LIMIT) return <>{full}</>;
	const pretty = JSON.stringify({ ...(hasDetails ? { details } : {}), ...(ip ? { ip_address: ip } : {}) }, null, 2);
	return (
		<details className={styles['detail-disclosure']}>
			<summary>{full.slice(0, DETAIL_INLINE_LIMIT)}…</summary>
			<pre className={styles['detail-pre']}>{pretty}</pre>
		</details>
	);
}

function AdminAuditContent() {
	const searchParams = useSearchParams();
	const [filters, setFilters] = useState<Filters>(() => ({
		action: searchParams.get('action') ?? '',
		actor: searchParams.get('actor') ?? '',
		q: searchParams.get('q') ?? '',
		from: searchParams.get('from') ?? '',
		to: searchParams.get('to') ?? '',
	}));
	const [debouncedQ, setDebouncedQ] = useState(filters.q);
	const [currentPage, setCurrentPage] = useState(() => {
		const p = parseInt(searchParams.get('page') ?? '0', 10);
		return Number.isFinite(p) && p > 0 ? p : 0;
	});
	const [entries, setEntries] = useState<AuditEntry[]>([]);
	const [total, setTotal] = useState(0);
	const [loading, setLoading] = useState(true);
	const [error, setError] = useState<string | null>(null);
	const [actions, setActions] = useState<string[]>([]);
	const [usersReady, setUsersReady] = useState(false);
	const [retryTick, setRetryTick] = useState(0);
	const [userLookup, setUserLookup] = useState<Map<string, { name: string; email: string }>>(new Map());
	const requestId = useRef(0);

	// Debounce the free-text search.
	useEffect(() => {
		const t = setTimeout(() => setDebouncedQ(filters.q), 300);
		return () => clearTimeout(t);
	}, [filters.q]);

	// Load known actions and the actor lookup once.
	useEffect(() => {
		adminFetch('/api/admin/audit/actions')
			.then((res) => setActions(res.actions ?? []))
			.catch(() => {});
		(async () => {
			const map = new Map<string, { name: string; email: string }>();
			try {
				for (const tier of ['', 'pending']) {
					let offset = 0;
					for (let page = 0; page < 100; page++) {
						const endpoint = tier ? '/api/admin/users/pending' : '/api/admin/users';
						const res = await adminFetch(`${endpoint}?limit=200&offset=${offset}`);
						for (const u of res.users) map.set(u.user_id, { name: u.name, email: u.email });
						if (res.users.length < 200 || offset + res.users.length >= res.total) break;
						offset += 200;
					}
				}
			} catch {
				/* names fall back to shortened ids */
			}
			setUserLookup(map);
			setUsersReady(true);
		})();
	}, []);

	function resolveUser(id: string): string {
		if (!id) return '—';
		const u = userLookup.get(id);
		if (u) return u.name?.trim() || u.email;
		return id.substring(0, 12) + '...';
	}

	const actorIds = useMemo<string[] | null>(() => {
		const needle = filters.actor.trim().toLowerCase();
		if (!needle) return null;
		const ids: string[] = [];
		for (const [id, u] of userLookup) {
			const label = `${u.name ?? ''} <${u.email ?? ''}>`.toLowerCase();
			if (id.toLowerCase() === needle || label.includes(needle)) ids.push(id);
		}
		return ids.slice(0, MAX_ACTORS);
	}, [filters.actor, userLookup]);

	const hasFilters = Boolean(
		filters.action || filters.actor.trim() || filters.q.trim() || filters.from || filters.to,
	);

	// Keep filters in the URL query string.
	useEffect(() => {
		const params = new URLSearchParams();
		if (filters.action) params.set('action', filters.action);
		if (filters.actor) params.set('actor', filters.actor);
		if (debouncedQ) params.set('q', debouncedQ);
		if (filters.from) params.set('from', filters.from);
		if (filters.to) params.set('to', filters.to);
		if (currentPage > 0) params.set('page', String(currentPage));
		const qs = params.toString();
		window.history.replaceState(null, '', `${window.location.pathname}${qs ? `?${qs}` : ''}`);
	}, [filters.action, filters.actor, debouncedQ, filters.from, filters.to, currentPage]);

	// Fetch the page for the effective filters; ignore out-of-order responses.
	useEffect(() => {
		const actorFilterSet = filters.actor.trim() !== '';
		if (actorFilterSet && !usersReady) return;
		const id = ++requestId.current;
		if (actorFilterSet && actorIds && actorIds.length === 0) {
			setEntries([]);
			setTotal(0);
			setError(null);
			setLoading(false);
			return;
		}
		const params = new URLSearchParams({ limit: String(PAGE_SIZE), offset: String(currentPage * PAGE_SIZE) });
		if (filters.action) params.set('action', filters.action);
		for (const a of actorIds ?? []) params.append('actor', a);
		if (debouncedQ.trim()) params.set('q', debouncedQ.trim());
		const since = filters.from ? localDayStart(filters.from) : null;
		const until = filters.to ? localDayStart(filters.to, 1) : null;
		if (since) params.set('since', since);
		if (until) params.set('until', until);
		setLoading(true);
		adminFetch(`/api/admin/audit?${params}`)
			.then((res) => {
				if (id !== requestId.current) return;
				setEntries(res.entries);
				setTotal(res.total);
				setError(null);
			})
			.catch((e: unknown) => {
				if (id !== requestId.current) return;
				setError(e instanceof Error ? e.message : 'Failed to load audit log');
			})
			.finally(() => {
				if (id === requestId.current) setLoading(false);
			});
	}, [filters.action, filters.actor, filters.from, filters.to, debouncedQ, currentPage, actorIds, usersReady, retryTick]);

	const updateFilter = useCallback((patch: Partial<Filters>) => {
		setFilters((f) => ({ ...f, ...patch }));
		setCurrentPage(0);
	}, []);

	function resetFilters() {
		setFilters(EMPTY_FILTERS);
		setDebouncedQ('');
		setCurrentPage(0);
	}

	const actionOptions = useMemo(() => {
		const set = new Set(actions);
		if (filters.action) set.add(filters.action);
		return [...set].sort();
	}, [actions, filters.action]);

	const datalistUsers = useMemo(
		() => [...userLookup.values()].map((u) => `${u.name?.trim() || u.email} <${u.email}>`),
		[userLookup],
	);

	return (
		<>
			<div className={styles['audit-controls']}>
				<select
					className={`${styles['filter-select']} mono`}
					aria-label="Action"
					value={filters.action}
					onChange={(e) => updateFilter({ action: e.target.value })}
				>
					<option value="">All actions</option>
					{actionOptions.map((a) => (
						<option key={a} value={a}>
							{actionLabel(a)}
						</option>
					))}
				</select>
				<input
					className={`${styles['filter-input']} mono`}
					type="text"
					list="audit-actor-options"
					aria-label="Actor"
					placeholder="Actor name or email"
					value={filters.actor}
					onChange={(e) => updateFilter({ actor: e.target.value })}
				/>
				<datalist id="audit-actor-options">
					{datalistUsers.map((label) => (
						<option key={label} value={label} />
					))}
				</datalist>
				<input
					className={`${styles['filter-input']} mono`}
					type="search"
					aria-label="Search"
					placeholder="Search target, details, IP"
					value={filters.q}
					onChange={(e) => updateFilter({ q: e.target.value })}
				/>
				<label className={`${styles['date-label']} mono`}>
					From
					<input
						className={`${styles['filter-input']} mono`}
						type="date"
						value={filters.from}
						max={filters.to || undefined}
						onChange={(e) => updateFilter({ from: e.target.value })}
					/>
				</label>
				<label className={`${styles['date-label']} mono`}>
					To
					<input
						className={`${styles['filter-input']} mono`}
						type="date"
						value={filters.to}
						min={filters.from || undefined}
						onChange={(e) => updateFilter({ to: e.target.value })}
					/>
				</label>
				{hasFilters && (
					<button type="button" className={`${styles['btn-reset']} mono`} onClick={resetFilters}>
						Reset filters
					</button>
				)}
				<span className={`${styles['audit-total']} mono`}>{total} entries</span>
			</div>

			{error && (
				<div className={styles['audit-error']} role="alert">
					<span>{error}</span>
					<button type="button" className={`${styles['btn-reset']} mono`} onClick={() => setRetryTick((t) => t + 1)}>
						Retry
					</button>
				</div>
			)}

			{loading && entries.length === 0 && !error ? (
				<div className={`${styles.loading} mono`}>Loading audit log...</div>
			) : (
				<div className={styles['audit-list']}>
					<div className={styles['audit-header']}>
						<span className="mono">TIME</span>
						<span className="mono">ACTOR</span>
						<span className="mono">ACTION</span>
						<span className="mono">TARGET</span>
						<span className="mono">DETAILS</span>
					</div>
					{entries.length === 0 && !error && !loading && (
						<div className={styles['audit-empty']}>
							{hasFilters ? (
								<>
									<p>No audit entries match these filters</p>
									<button type="button" className={`${styles['btn-reset']} mono`} onClick={resetFilters}>
										Reset filters
									</button>
								</>
							) : (
								<p>No audit entries yet</p>
							)}
						</div>
					)}
					{entries.map((entry) => (
						<div className={styles['audit-row']} key={entry.id}>
							<span className={`${styles['col-time']} mono`}>
								<time dateTime={entry.timestamp} title={formatFullTime(entry.timestamp)}>
									{formatTime(entry.timestamp)}
								</time>
							</span>
							<span className={styles['col-actor']}>{resolveUser(entry.actor_user_id)}</span>
							<span className={`${styles['col-action']} mono`}>{entry.action}</span>
							<span className={`${styles['col-target']} mono`}>
								{entry.target_type ? `${entry.target_type}:${entry.target_id ?? ''}` : '—'}
							</span>
							<span className={`${styles['col-detail']} mono`}>
								<Details details={entry.details} ip={entry.ip_address} />
							</span>
						</div>
					))}
				</div>
			)}

			{total > PAGE_SIZE && (
				<div className={styles.pagination}>
					<button
						className={`${styles['btn-page']} mono`}
						disabled={currentPage === 0}
						onClick={() => setCurrentPage(currentPage - 1)}
					>
						PREV
					</button>
					<span className={`mono ${styles['page-info']}`}>
						{currentPage * PAGE_SIZE + 1}–{Math.min((currentPage + 1) * PAGE_SIZE, total)} of {total}
					</span>
					<button
						className={`${styles['btn-page']} mono`}
						disabled={(currentPage + 1) * PAGE_SIZE >= total}
						onClick={() => setCurrentPage(currentPage + 1)}
					>
						NEXT
					</button>
				</div>
			)}
		</>
	);
}

export default function AdminAuditPage() {
	return (
		<Suspense fallback={<div className={`${styles.loading} mono`}>Loading audit log...</div>}>
			<AdminAuditContent />
		</Suspense>
	);
}
