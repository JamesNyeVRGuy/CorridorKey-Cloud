import { useState } from 'react';
import { displayName, timeAgo, type Overview, type UserRecord } from './types';
import styles from './overview.module.css';

const FLAGGED_PAGE_SIZE = 5;

interface Props {
	overview: Overview;
	canBan: (u: UserRecord) => boolean;
	onBan: (u: UserRecord, trigger?: HTMLElement | null) => void;
	onFocusUser: (u: UserRecord | { user_id: string }) => void;
	lookup: (id: string) => UserRecord | undefined;
}

export default function UserOverview({ overview, canBan, onBan, onFocusUser, lookup }: Props) {
	const { counts, top_users, new_accounts, flagged } = overview;
	const [flaggedPage, setFlaggedPage] = useState(1);
	const flaggedPages = Math.max(1, Math.ceil(flagged.length / FLAGGED_PAGE_SIZE));
	// The list can shrink after a ban or refresh, so clamp instead of showing an empty page.
	const page = Math.min(flaggedPage, flaggedPages);
	const visibleFlagged = flagged.slice((page - 1) * FLAGGED_PAGE_SIZE, page * FLAGGED_PAGE_SIZE);
	const tiles: { label: string; value: number; warn?: boolean }[] = [
		{ label: 'TOTAL USERS', value: counts.total },
		{ label: 'PENDING EMAIL CONFIRMATION', value: counts.pending },
		{ label: 'BANNED', value: counts.banned, warn: counts.banned > 0 },
		{ label: 'NEW IN 7 DAYS', value: counts.new_7d },
	];

	return (
		<section className={styles.overview}>
			<div className={styles.tiles}>
				{tiles.map((t) => (
					<div key={t.label} className={styles.tile}>
						<span className={`${styles['tile-value']}${t.warn ? ` ${styles.warn}` : ''}`}>{t.value}</span>
						<span className={`${styles['tile-label']} mono`}>{t.label}</span>
					</div>
				))}
			</div>

			<div className={styles.panel}>
				<h3 className={`${styles['panel-title']} mono`}>FLAGGED ACCOUNTS ({flagged.length})</h3>
				{flagged.length === 0 ? (
					<div className={`${styles.empty} mono`}>No suspicious accounts.</div>
				) : (
					<ul className={styles['flag-list']}>
						{visibleFlagged.map(({ user, reasons }) => {
							const related = Array.from(new Set(reasons.flatMap((r) => r.related_user_ids)));
							return (
								<li key={user.user_id} className={styles['flag-item']}>
									<div className={styles['flag-head']}>
										<button type="button" className={styles.link} onClick={() => onFocusUser(user)}>
											{displayName(user)}
										</button>
										<span className={`${styles.muted} mono`}>{user.email}</span>
										<span className={`${styles.muted} mono`}>{timeAgo(user.signed_up_at)}</span>
										{canBan(user) && (
											<button
												type="button"
												className={`${styles['btn-ban']} mono`}
												aria-label={`Ban ${displayName(user)}`}
												onClick={(e) => onBan(user, e.currentTarget)}
											>
												Ban user…
											</button>
										)}
									</div>
									<div className={styles.chips}>
										{reasons.map((r, i) => (
											<span key={`${r.code}-${i}`} className={`${styles.chip} mono`} title={r.detail}>
												<strong>{r.code}</strong>
												<span>{r.detail}</span>
											</span>
										))}
									</div>
									{related.length > 0 && (
										<div className={`${styles.related} mono`}>
											<span className={styles.muted}>Related:</span>
											{related.map((id) => {
												const ru = lookup(id);
												return (
													<button
														key={id}
														type="button"
														className={styles.link}
														onClick={() => onFocusUser(ru ?? { user_id: id })}
														title={ru?.email ?? id}
													>
														{ru ? displayName(ru) : id.slice(0, 8)}
													</button>
												);
											})}
										</div>
									)}
								</li>
							);
						})}
					</ul>
				)}
				{flaggedPages > 1 && (
					<nav className={`${styles.pager} mono`} aria-label="Flagged accounts pages">
						<button
							type="button"
							className={styles['btn-page']}
							disabled={page <= 1}
							onClick={() => setFlaggedPage(page - 1)}
						>
							‹ Prev
						</button>
						<span className={styles.muted} aria-live="polite">
							Page {page} / {flaggedPages}
						</span>
						<button
							type="button"
							className={styles['btn-page']}
							disabled={page >= flaggedPages}
							onClick={() => setFlaggedPage(page + 1)}
						>
							Next ›
						</button>
					</nav>
				)}
			</div>

			<div className={styles.columns}>
				<div className={styles.panel}>
					<h3 className={`${styles['panel-title']} mono`}>TOP USERS</h3>
					{top_users.length === 0 ? (
						<div className={`${styles.empty} mono`}>No usage yet.</div>
					) : (
						<div className={styles['table-wrap']}>
							<table className={`${styles.table} mono`}>
								<thead>
									<tr>
										<th>User</th>
										<th>Jobs</th>
										<th>Frames</th>
										<th>Credits used</th>
									</tr>
								</thead>
								<tbody>
									{top_users.map((t) => (
										<tr key={t.user.user_id}>
											<td>
												<button type="button" className={styles.link} onClick={() => onFocusUser(t.user)}>
													{displayName(t.user)}
												</button>
											</td>
											<td>{t.jobs}</td>
											<td>{t.frames}</td>
											<td>{t.credits_used.toFixed(1)}</td>
										</tr>
									))}
								</tbody>
							</table>
						</div>
					)}
				</div>

				<div className={styles.panel}>
					<h3 className={`${styles['panel-title']} mono`}>NEW ACCOUNTS</h3>
					{new_accounts.length === 0 ? (
						<div className={`${styles.empty} mono`}>No signups in the last 7 days.</div>
					) : (
						<ul className={styles['new-list']}>
							{new_accounts.map((u) => (
								<li key={u.user_id} className={styles['new-item']}>
									<button type="button" className={styles.link} onClick={() => onFocusUser(u)}>
										{displayName(u)}
									</button>
									<span className={`${styles.muted} mono`}>{u.email}</span>
									{u.banned && <span className={`${styles.badge} mono`}>BANNED</span>}
									<span className={`${styles.muted} mono ${styles.right}`}>{timeAgo(u.signed_up_at)}</span>
								</li>
							))}
						</ul>
					)}
				</div>
			</div>
		</section>
	);
}
