import { displayName, timeAgo, type Overview, type UserRecord } from './types';
import styles from './overview.module.css';

interface Props {
	overview: Overview;
	onFocusUser: (u: UserRecord | { user_id: string }) => void;
}

export default function UserOverview({ overview, onFocusUser }: Props) {
	const { counts, top_users, new_accounts } = overview;
	const tiles: { label: string; value: number; warn?: boolean }[] = [
		{ label: 'Total users', value: counts.total },
		{ label: 'Pending email confirmation', value: counts.pending },
		{ label: 'Banned', value: counts.banned, warn: counts.banned > 0 },
		{ label: 'New in 7 days', value: counts.new_7d },
	];

	return (
		<section className={styles.overview}>
			<div className={styles.tiles}>
				{tiles.map((t) => (
					<div key={t.label} className={styles.tile}>
						<span className={`${styles['tile-value']}${t.warn ? ` ${styles.warn}` : ''}`}>{t.value}</span>
						<span className={styles['tile-label']}>{t.label}</span>
					</div>
				))}
			</div>

			<div className={styles.columns}>
				<div className={styles.panel}>
					<h3 className={styles['panel-title']}>Top users</h3>
					{top_users.length === 0 ? (
						<div className={styles.empty}>No usage yet.</div>
					) : (
						<div className={styles['table-wrap']}>
							<table className={styles.table}>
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
					<h3 className={styles['panel-title']}>New accounts</h3>
					{new_accounts.length === 0 ? (
						<div className={styles.empty}>No signups in the last 7 days.</div>
					) : (
						<ul className={styles['new-list']}>
							{new_accounts.map((u) => (
								<li key={u.user_id} className={styles['new-item']}>
									<button type="button" className={styles.link} onClick={() => onFocusUser(u)}>
										{displayName(u)}
									</button>
									<span className={styles.muted}>{u.email}</span>
									{u.banned && <span className={styles.badge}>Banned</span>}
									<span className={`${styles.muted} ${styles.right}`}>{timeAgo(u.signed_up_at)}</span>
								</li>
							))}
						</ul>
					)}
				</div>
			</div>
		</section>
	);
}
