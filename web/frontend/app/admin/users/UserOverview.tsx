import { Badge, Card, CardGrid, Hint, Row, Rows, Stat, Stats } from '@/components/page';
import { displayName, timeAgo, type Overview, type UserRecord } from './types';
import styles from './overview.module.css';

interface Props {
	overview: Overview;
	onFocusUser: (u: UserRecord | { user_id: string }) => void;
}

export default function UserOverview({ overview, onFocusUser }: Props) {
	const { counts, top_users, new_accounts } = overview;

	return (
		<>
			<Stats>
				<Stat label="Total users" value={counts.total} />
				<Stat label="Pending confirmation" value={counts.pending} tone={counts.pending > 0 ? 'attention' : undefined} />
				<Stat label="Banned" value={counts.banned} tone={counts.banned > 0 ? 'bad' : undefined} />
				<Stat label="New in 7 days" value={counts.new_7d} />
			</Stats>

			<CardGrid>
				<Card title="Top users">
					{top_users.length === 0 ? (
						<Hint>No usage yet.</Hint>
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
										<td>{(t.credits_used / 3600).toFixed(1)}h</td>
									</tr>
								))}
							</tbody>
						</table>
					</div>
					)}
				</Card>

				<Card title="New accounts">
					{new_accounts.length === 0 ? (
						<Hint>No signups in the last 7 days.</Hint>
					) : (
						<Rows>
							{new_accounts.map((u) => (
								<Row
									key={u.user_id}
									label={
										<button type="button" className={styles.link} onClick={() => onFocusUser(u)}>
											{displayName(u)}
										</button>
									}
									hint={u.email}
								>
									{u.banned && <Badge tone="red">Banned</Badge>}
									<span className={styles.muted}>{timeAgo(u.signed_up_at)}</span>
								</Row>
							))}
						</Rows>
					)}
				</Card>
			</CardGrid>
		</>
	);
}
