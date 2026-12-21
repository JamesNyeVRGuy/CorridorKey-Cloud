'use client';

import { useCallback, useEffect, useState } from 'react';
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

const PAGE_SIZE = 50;

function formatTime(ts: string): string {
	if (!ts) return '—';
	const d = new Date(ts);
	return d.toLocaleString('en-US', { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
}

export default function AdminAuditPage() {
	const [entries, setEntries] = useState<AuditEntry[]>([]);
	const [total, setTotal] = useState(0);
	const [currentPage, setCurrentPage] = useState(0);
	const [filter, setFilter] = useState('');
	const [loading, setLoading] = useState(true);
	// User lookup for display names
	const [userLookup, setUserLookup] = useState<Map<string, { name: string; email: string }>>(new Map());

	const loadAudit = useCallback(async (pageNum: number, action: string) => {
		const params = new URLSearchParams({ limit: String(PAGE_SIZE), offset: String(pageNum * PAGE_SIZE) });
		if (action) params.set('action', action);
		const res = await adminFetch(`/api/admin/audit?${params}`);
		setEntries(res.entries);
		setTotal(res.total);
	}, []);

	async function loadUsers() {
		const map = new Map<string, { name: string; email: string }>();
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
		setUserLookup(map);
	}

	function resolveUser(id: string): string {
		if (!id) return '—';
		const u = userLookup.get(id);
		if (u) return u.name?.trim() || u.email;
		return id.substring(0, 12) + '...';
	}

	useEffect(() => {
		(async () => {
			try {
				await Promise.all([loadAudit(0, ''), loadUsers()]);
			} catch {
				/* ignore */
			} finally {
				setLoading(false);
			}
		})();
	}, [loadAudit]);

	function goToPage(p: number) {
		setCurrentPage(p);
		loadAudit(p, filter).catch(() => {});
	}

	if (loading) {
		return (
			<>
				<div className={`${styles.loading} mono`}>Loading audit log...</div>
			</>
		);
	}

	return (
		<>
			<div className={styles['audit-controls']}>
				<select
					className={`${styles['filter-select']} mono`}
					value={filter}
					onChange={(e) => {
						setFilter(e.target.value);
						setCurrentPage(0);
						loadAudit(0, e.target.value).catch(() => {});
					}}
				>
					<option value="">All actions</option>
					<option value="user.approve">User approved</option>
					<option value="user.reject">User rejected</option>
					<option value="user.tier_change">Tier change</option>
					<option value="credit.grant">Credit grant</option>
					<option value="credit.revoke">Credit revoke</option>
				</select>
				<span className={`${styles['audit-total']} mono`}>{total} entries</span>
			</div>

			<div className={styles['audit-list']}>
				<div className={styles['audit-header']}>
					<span className={`${styles['col-time']} mono`}>TIME</span>
					<span className={`${styles['col-actor']} mono`}>ACTOR</span>
					<span className={`${styles['col-action']} mono`}>ACTION</span>
					<span className={`${styles['col-target']} mono`}>TARGET</span>
					<span className={`${styles['col-detail']} mono`}>DETAILS</span>
				</div>
				{entries.map((entry) => (
					<div className={styles['audit-row']} key={entry.id}>
						<span className={`${styles['col-time']} mono`}>{formatTime(entry.timestamp)}</span>
						<span className={styles['col-actor']}>{resolveUser(entry.actor_user_id)}</span>
						<span className={`${styles['col-action']} mono`}>{entry.action}</span>
						<span className={`${styles['col-target']} mono`}>
							{entry.target_type ? `${entry.target_type}:${entry.target_id?.substring(0, 8) ?? ''}` : '—'}
						</span>
						<span className={`${styles['col-detail']} mono`}>
							{entry.details ? JSON.stringify(entry.details) : '—'}
						</span>
					</div>
				))}
			</div>

			{total > PAGE_SIZE && (
				<div className={styles.pagination}>
					<button
						className={`${styles['btn-page']} mono`}
						disabled={currentPage === 0}
						onClick={() => goToPage(currentPage - 1)}
					>
						PREV
					</button>
					<span className={`mono ${styles['page-info']}`}>
						{currentPage * PAGE_SIZE + 1}–{Math.min((currentPage + 1) * PAGE_SIZE, total)} of {total}
					</span>
					<button
						className={`${styles['btn-page']} mono`}
						disabled={(currentPage + 1) * PAGE_SIZE >= total}
						onClick={() => goToPage(currentPage + 1)}
					>
						NEXT
					</button>
				</div>
			)}
		</>
	);
}
