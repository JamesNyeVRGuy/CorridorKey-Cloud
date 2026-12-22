import { useEffect, useRef, useState } from 'react';
import { displayName, type UserRecord } from './types';
import styles from './overview.module.css';

interface Props {
	user: UserRecord;
	onCancel: () => void;
	/** Resolves on success; throws with the API error message on failure. */
	onConfirm: (reason: string) => Promise<void>;
}

export default function BanDialog({ user, onCancel, onConfirm }: Props) {
	const [reason, setReason] = useState('');
	const [busy, setBusy] = useState(false);
	const [error, setError] = useState<string | null>(null);
	const inputRef = useRef<HTMLTextAreaElement>(null);

	useEffect(() => {
		inputRef.current?.focus();
	}, []);

	async function submit() {
		if (!reason.trim()) {
			setError('A reason is required.');
			return;
		}
		setBusy(true);
		setError(null);
		try {
			await onConfirm(reason.trim());
		} catch (e) {
			setError(e instanceof Error ? e.message : String(e));
			setBusy(false);
		}
	}

	return (
		<div
			className={styles.backdrop}
			onClick={onCancel}
			onKeyDown={(e) => {
				if (e.key === 'Escape') onCancel();
			}}
		>
			<div
				className={styles.dialog}
				role="dialog"
				aria-modal="true"
				aria-label="Ban user"
				onClick={(e) => e.stopPropagation()}
			>
				<h3 className={`${styles['panel-title']} mono`}>BAN {displayName(user)}</h3>
				<p className={`${styles.muted} mono`}>{user.email}</p>
				<textarea
					ref={inputRef}
					className={`${styles.textarea} mono`}
					placeholder="Reason (shown to admins)"
					value={reason}
					rows={3}
					onChange={(e) => setReason(e.target.value)}
				/>
				{error && (
					<div className={`${styles['dialog-error']} mono`} role="alert">
						{error}
					</div>
				)}
				<div className={styles['dialog-actions']}>
					<button className={`${styles['btn-cancel']} mono`} onClick={onCancel} disabled={busy}>
						Cancel
					</button>
					<button className={`${styles['btn-ban']} mono`} onClick={submit} disabled={busy}>
						{busy ? 'Banning...' : 'BAN USER'}
					</button>
				</div>
			</div>
		</div>
	);
}
