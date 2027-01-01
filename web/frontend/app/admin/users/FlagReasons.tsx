import { displayName, type FlagReason, type UserRecord } from './types';
import styles from './overview.module.css';

const REASON_LABELS: Record<string, string> = {
	disposable_domain: 'Disposable email',
	similar_email: 'Similar email',
	random_local_part: 'Random-looking email',
	signup_burst: 'Signup burst',
};

export const reasonLabel = (code: string) => REASON_LABELS[code] ?? code;

interface Props {
	reasons: FlagReason[];
	lookup: (id: string) => UserRecord | undefined;
	onFocusUser: (u: UserRecord) => void;
}

/** Why an account was flagged, with links to the accounts it resembles. */
export default function FlagReasons({ reasons, lookup, onFocusUser }: Props) {
	const related = Array.from(new Set(reasons.flatMap((r) => r.related_user_ids)));
	return (
		<div className={styles.flags}>
			<ul className={styles['flag-list']}>
				{reasons.map((r, i) => (
					<li key={`${r.code}-${i}`}>
						<strong>{reasonLabel(r.code)}</strong>
						<span>{r.detail}</span>
					</li>
				))}
			</ul>
			{related.length > 0 && (
				<div className={styles.related}>
					<span className={styles.muted}>Related:</span>
					{related.map((id) => {
						const user = lookup(id);
						return user ? (
							<button
								key={id}
								type="button"
								className={styles.link}
								onClick={() => onFocusUser(user)}
								title={user.email}
							>
								{displayName(user)}
							</button>
						) : (
							<span key={id} className={styles.muted}>{id.slice(0, 8)}</span>
						);
					})}
				</div>
			)}
		</div>
	);
}
