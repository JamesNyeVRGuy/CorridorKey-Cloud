import { useId, useRef, useState } from 'react';
import { useDialogFocus } from '@/lib/useDialogFocus';
import { displayName, type UserRecord } from './types';
import styles from './overview.module.css';

interface Props {
	user: UserRecord;
	onCancel: () => void;
	/** Resolves on success; throws with the API error message on failure. */
	onConfirm: (reason: string) => Promise<void>;
	/** Element to focus when the dialog closes; defaults to whatever had focus when it opened. */
	returnFocusTo?: HTMLElement | null;
}

export default function BanDialog({ user, onCancel, onConfirm, returnFocusTo }: Props) {
	const [reason, setReason] = useState('');
	const [busy, setBusy] = useState(false);
	const [error, setError] = useState<string | null>(null);
	const [invalid, setInvalid] = useState(false);
	const dialogRef = useRef<HTMLDivElement | null>(null);
	const inputRef = useRef<HTMLTextAreaElement>(null);
	const titleId = useId();
	const emailId = useId();
	const reasonLabelId = useId();
	const reasonInputId = useId();

	useDialogFocus(dialogRef, {
		open: true,
		onEscape: () => {
			if (!busy) onCancel();
		},
		initialFocus: inputRef,
		returnFocusTo,
	});

	async function submit() {
		if (!reason.trim()) {
			setError('A reason is required.');
			setInvalid(true);
			inputRef.current?.focus();
			return;
		}
		setBusy(true);
		setError(null);
		setInvalid(false);
		try {
			await onConfirm(reason.trim());
		} catch (e) {
			setError(e instanceof Error ? e.message : String(e));
			setBusy(false);
		}
	}

	function handleBackdropClick() {
		if (!busy) onCancel();
	}

	return (
		<div className={styles.backdrop} onClick={handleBackdropClick}>
			<div
				ref={dialogRef}
				className={styles.dialog}
				role="dialog"
				aria-modal="true"
				aria-labelledby={titleId}
				aria-describedby={emailId}
				onClick={(e) => e.stopPropagation()}
			>
				<h3 id={titleId} className={`${styles['panel-title']} mono`}>
					BAN {displayName(user)}
				</h3>
				<p id={emailId} className={`${styles.muted} mono`}>
					{user.email}
				</p>
				<label id={reasonLabelId} className={styles['dialog-label']} htmlFor={reasonInputId}>
					Reason
				</label>
				<textarea
					ref={inputRef}
					id={reasonInputId}
					className={`${styles.textarea} mono`}
					placeholder="Reason (shown to admins)"
					aria-invalid={invalid}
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
					<button
						type="button"
						className={`${styles['btn-cancel']} mono`}
						onClick={onCancel}
						disabled={busy}
					>
						Cancel
					</button>
					<button
						type="button"
						className={`${styles['btn-ban']} mono`}
						onClick={submit}
						disabled={busy}
					>
						{busy ? 'Banning...' : 'BAN USER'}
					</button>
				</div>
			</div>
		</div>
	);
}
